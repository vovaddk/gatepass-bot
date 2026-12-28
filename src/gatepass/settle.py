"""Bring the chats in line with the ledger.

`settle` is the only place that decides who gets an invitation and who has to leave. It runs
after everything that can change the answer: a payment, a refund, a timer, news about a
member, a finished job. It only writes down what to do. The jobs check again before they act.
"""

from datetime import datetime, timedelta

from gatepass.access import raise_attention, resolve_attention
from gatepass.db import Conn, Row, get_fact, journal
from gatepass.outbox import enqueue

SNOOZE = timedelta(days=7)
WINDOW = timedelta(hours=24)
_GUARD_LOCK = 0x6761_7465

# People this bot let in, who are inside and have no right to be. $1: chat, $2: the time.
LAPSED = (
    "select m.person_id from memberships m"
    " where m.chat_id = $1 and m.presence = 'in' and m.managed"
    " and not exists (select from access a join plan_chats pc using (plan_id)"
    "                 where a.person_id = m.person_id and pc.chat_id = m.chat_id"
    "                 and (a.forever or a.leave_at > $2))"
)


async def settle(
    conn: Conn,
    now: datetime,
    person_id: int,
    *,
    reason: str,
    invite: bool = False,
    greeting: str = "pass",
) -> bool:
    """The caller holds the lock on the person. Returns True when an invitation is on its way."""
    chats = await conn.fetch(
        "select c.id, c.telegram_id, c.link_no, c.title, c.can_restrict, c.removal_limit,"
        " m.presence, m.managed, m.link, m.link_expires_at,"
        " coalesce(m.let_in_link, c.link_no) <> c.link_no as from_before,"
        " exists (select from access a join plan_chats pc using (plan_id)"
        "   where a.person_id = $1 and pc.chat_id = c.id and (a.forever or a.leave_at > $2))"
        " as entitled,"
        " (select max(a.leave_at) from access a join plan_chats pc using (plan_id)"
        "   where a.person_id = $1 and pc.chat_id = c.id) as ended_at"
        " from chats c left join memberships m on m.chat_id = c.id and m.person_id = $1"
        " where c.state = 'linked' and (m.person_id is not null or exists ("
        "   select from access a join plan_chats pc using (plan_id)"
        "   where a.person_id = $1 and pc.chat_id = c.id))"
        " order by c.id for share of c",
        person_id, now,
    )  # fmt: skip
    checked_at = await stars_checked_at(conn)
    waiting_outside = False
    for chat in chats:
        if chat["entitled"]:
            await _drop_removal(conn, now, person_id, chat["id"], "has access again")
            if chat["presence"] == "banned":
                await raise_attention(
                    conn, now, f"banned:{person_id}:{chat['id']}", "banned_but_paid",
                    person_id=person_id, chat_id=chat["id"],
                )  # fmt: skip
            elif chat["presence"] not in ("in", "admin"):
                waiting_outside = True
                if invite and not _link_is_good(chat, now):
                    await enqueue(
                        conn, now, "make_link", lane=f"person:{person_id}",
                        person_id=person_id, chat_id=chat["id"], link_no=chat["link_no"],
                    )  # fmt: skip
        else:
            if chat["link"]:
                await revoke_link(conn, now, person_id, chat)
            # Nobody is taken out because time has passed before Telegram's own book of
            # payments was read: the news about a renewal may be lost or still on its way.
            # The timer of this access is still waiting and comes back here after the reading.
            proven = chat["ended_at"] is None or (
                checked_at is not None and checked_at >= chat["ended_at"]
            )
            if chat["presence"] != "in" or not chat["managed"]:
                # They left by themselves. A removal that is on its way finds out on its own.
                await conn.execute(
                    "update removals set state = 'dropped', closed_at = $3, note = 'not inside'"
                    " where person_id = $1 and chat_id = $2 and state = 'held'",
                    person_id, chat["id"], now,
                )  # fmt: skip
            elif proven:
                await _plan_removal(conn, now, person_id, chat, reason)
    if invite and waiting_outside:
        await _send_pass(conn, now, person_id, greeting)
    return invite and waiting_outside


async def ask_for_stars(conn: Conn, now: datetime) -> None:
    """Read Telegram's book of payments, unless that is already under way."""
    busy = await conn.fetchval(
        "select true from outbox where lane = 'stars' and state in ('waiting', 'running') limit 1"
    )
    if not busy:
        await enqueue(conn, now, "read_stars", lane="stars")


async def stars_checked_at(conn: Conn) -> datetime | None:
    value = await get_fact(conn, "stars_checked_at")
    return datetime.fromisoformat(value) if value else None


def _link_is_good(chat: Row, now: datetime) -> bool:
    return chat["link"] is not None and chat["link_expires_at"] > now + timedelta(hours=1)


async def _send_pass(conn: Conn, now: datetime, person_id: int, greeting: str) -> None:
    """One message with all links. The lane keeps it behind the jobs that make them."""
    await conn.execute(
        "update outbox set state = 'dropped', closed_at = $2 where lane = $1"
        " and kind = 'pass' and state = 'waiting'",
        f"person:{person_id}", now,
    )  # fmt: skip
    await enqueue(
        conn, now, "pass", lane=f"person:{person_id}", person_id=person_id,
        data={"greeting": greeting},
    )  # fmt: skip


async def revoke_link(conn: Conn, now: datetime, person_id: int, chat: Row) -> None:
    await conn.execute(
        "update memberships set link = null, link_expires_at = null"
        " where person_id = $1 and chat_id = $2",
        person_id, chat["id"],
    )  # fmt: skip
    if chat["link_expires_at"] > now:
        await enqueue(
            conn, now, "revoke_link", lane="cleanup",
            data={"chat": chat["telegram_id"], "link": chat["link"]},
        )  # fmt: skip


async def _drop_removal(conn: Conn, now: datetime, person_id: int, chat_id: int, note: str) -> None:
    await conn.execute(
        "update removals set state = 'dropped', closed_at = $3, note = $4"
        " where person_id = $1 and chat_id = $2 and state in ('held', 'queued')",
        person_id, chat_id, now, note,
    )  # fmt: skip
    await conn.execute(
        "update removals set snooze_until = null"
        " where person_id = $1 and chat_id = $2 and snooze_until is not null",
        person_id, chat_id,
    )  # fmt: skip


async def _plan_removal(conn: Conn, now: datetime, person_id: int, chat: Row, reason: str) -> None:
    """Queue one removal, or hold it when too many people would leave at once.

    The limit looks at everyone who has lost the right to be in the chat, not only at the
    removals made so far. After a mistake with a plan nobody is removed at all, instead of
    the first twenty.
    """
    chat_id = chat["id"]
    if not chat["can_restrict"]:
        await raise_attention(conn, now, f"rights:{chat_id}", "chat_rights", chat_id=chat_id)
        return
    await conn.execute("select pg_advisory_xact_lock($1, $2)", _GUARD_LOCK, chat_id)
    settled = await conn.fetchval(
        "select true from removals where person_id = $1 and chat_id = $2"
        " and (state in ('held', 'queued') or snooze_until > $3) limit 1",
        person_id, chat_id, now,
    )  # fmt: skip
    if settled:
        return
    batch = await conn.fetchrow(
        "select id, reason from batches where chat_id = $1 and state = 'open'", chat_id
    )
    crowd = await pressure(conn, chat_id, now) > chat["removal_limit"]
    # While the chat was unlinked the bot saw nothing. Somebody it had let in may have left
    # and may have been added by hand since, and Telegram does not tell who did it.
    hold = crowd or chat["from_before"] or (batch is not None and batch["reason"] == "crowd")
    batch_id = batch["id"] if batch is not None and hold else None
    if batch is not None and crowd and batch["reason"] != "crowd":
        await conn.execute("update batches set reason = 'crowd' where id = $1", batch_id)
    if hold and batch_id is None:
        batch_id = await conn.fetchval(
            "insert into batches (chat_id, reason, state, created_at)"
            " values ($1, $2, 'open', $3) returning id",
            chat_id, "crowd" if crowd else "relinked", now,
        )  # fmt: skip
        await raise_attention(
            conn, now, f"batch:{batch_id}", "removals_held", batch_id=batch_id, chat_id=chat_id
        )
        # A short wait lets the rest of the crowd arrive, so the question shows a true number.
        await enqueue(
            conn, now, "ask_owner", lane="owners", data={"batch": batch_id},
            delay=timedelta(seconds=30),
        )  # fmt: skip
        await journal(
            conn, now, "bot", "removals.held", chat_id=chat_id, batch_id=batch_id,
            limit=chat["removal_limit"],
        )  # fmt: skip
    removal_id = await conn.fetchval(
        "insert into removals (person_id, chat_id, batch_id, state, reason, created_at)"
        " values ($1, $2, $3, $4, $5, $6) returning id",
        person_id, chat_id, batch_id, "held" if batch_id else "queued", reason, now,
    )  # fmt: skip
    if batch_id is None:
        await queue_removal(conn, now, removal_id, person_id, chat_id, chat["link_no"])


async def pressure(conn: Conn, chat_id: int, now: datetime) -> int:
    """How many people leave this chat within a day if nobody stops the bot."""
    count: int = await conn.fetchval(
        f"select count(*) from ("  # noqa: S608 - a constant from this file
        f" {LAPSED}"
        "  and not exists (select from removals r where r.person_id = m.person_id"
        "    and r.chat_id = m.chat_id and (r.snooze_until > $2 or (r.state = 'queued'"
        "    and r.batch_id is not null)))"
        "  union all"
        "  select person_id from removals where chat_id = $1 and state = 'done'"
        "    and batch_id is null and closed_at > $3) leaving",
        chat_id, now, now - WINDOW,
    )  # fmt: skip
    return count


async def queue_removal(
    conn: Conn, now: datetime, removal_id: int, person_id: int, chat_id: int, link_no: int
) -> None:
    await enqueue(
        conn, now, "remove", lane=f"person:{person_id}", person_id=person_id, chat_id=chat_id,
        link_no=link_no, data={"removal": removal_id},
    )  # fmt: skip


async def _hold_batch(conn: Conn, batch_id: int) -> Row | None:
    """An open batch, with the guard of its chat: nobody can be added to it meanwhile."""
    chat_id = await conn.fetchval("select chat_id from batches where id = $1", batch_id)
    if chat_id is None:
        return None
    await conn.execute("select pg_advisory_xact_lock($1, $2)", _GUARD_LOCK, chat_id)
    return await conn.fetchrow(
        "select * from batches where id = $1 and state = 'open' for update", batch_id
    )


async def close_if_empty(conn: Conn, now: datetime, batch_id: int) -> None:
    """Everyone in it has paid, or the plan was put right: there is nothing left to ask."""
    if await _hold_batch(conn, batch_id) is None:
        return
    closed = await conn.fetchval(
        "update batches b set state = 'dismissed', decided_at = $2, decided_by = 'bot'"
        " where id = $1 and not exists (select from removals r where r.batch_id = b.id"
        " and r.state = 'held') returning true",
        batch_id, now,
    )  # fmt: skip
    if closed:
        await resolve_attention(conn, now, f"batch:{batch_id}", "bot")


async def decide_batch(
    conn: Conn, now: datetime, batch_id: int, *, approve: bool, seen_up_to: int, actor: str
) -> int | None:
    """The owner's answer covers the people they were shown (`seen_up_to`) and nobody else.

    Returns the number of people, or None when the question was answered before.
    """
    # People, then the chat, then the guard, here as everywhere else. In any other order a
    # payment of one of them, or unlinking the chat, and this answer would block each other.
    await conn.execute(
        "select from people where id in (select person_id from removals where batch_id = $1"
        " and state = 'held') order by id for no key update",
        batch_id,
    )
    await conn.execute(
        "select from chats where id = (select chat_id from batches where id = $1) for share",
        batch_id,
    )
    batch = await _hold_batch(conn, batch_id)
    if batch is None:
        return None
    chat_id = batch["chat_id"]
    link_no = await conn.fetchval("select link_no from chats where id = $1", chat_id)
    await conn.execute(
        "update batches set state = $2, decided_at = $3, decided_by = $4 where id = $1",
        batch_id, "approved" if approve else "dismissed", now, actor,
    )  # fmt: skip
    if approve:
        rows = await conn.fetch(
            "update removals set state = 'queued' where batch_id = $1 and state = 'held'"
            " and id <= $2 returning id, person_id",
            batch_id, seen_up_to,
        )  # fmt: skip
        for row in sorted(rows, key=lambda r: r["id"]):
            await queue_removal(conn, now, row["id"], row["person_id"], chat_id, link_no)
    else:
        rows = await conn.fetch(
            "update removals set state = 'dismissed', closed_at = $3, snooze_until = $4"
            " where batch_id = $1 and state = 'held' and id <= $2 returning id, person_id",
            batch_id, seen_up_to, now, now + SNOOZE,
        )  # fmt: skip
    # Whoever joined the crowd after the question was shown is looked at again by the sweep.
    await conn.execute(
        "update removals set state = 'dropped', closed_at = $2, note = 'came after the question'"
        " where batch_id = $1 and state = 'held'",
        batch_id, now,
    )  # fmt: skip
    await conn.execute(
        "update attention set resolved_at = $2, resolved_by = $3"
        " where key = $1 and resolved_at is null",
        f"batch:{batch_id}", now, actor,
    )  # fmt: skip
    await journal(
        conn, now, actor, "removals.approved" if approve else "removals.dismissed",
        chat_id=chat_id, batch_id=batch_id, people=len(rows),
    )  # fmt: skip
    return len(rows)
