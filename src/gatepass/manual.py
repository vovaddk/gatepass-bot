"""What the owner decides by hand. Every decision is an entry in the ledger and the journal."""

from datetime import datetime
from typing import Any

from gatepass.access import lock_person, recompute, record
from gatepass.db import Conn, Row, journal
from gatepass.i18n import as_locale
from gatepass.ledger import Access
from gatepass.outbox import enqueue
from gatepass.payments import stop_subscriptions
from gatepass.say import Voice, plan_title
from gatepass.settle import settle
from gatepass.worker import Work, handles

PAGE = 100


async def grant(
    conn: Conn, now: datetime, voice: Voice, person: Row, plan: Row, *,
    days: int | None, actor: str, note: str,
) -> Access:  # fmt: skip
    """Give days for free. `days` is None for access for good. The caller holds the person."""
    await record(
        conn, now, "grant", person_id=person["id"], plan_id=plan["id"], source="panel",
        actor=actor, days=days, forever=days is None, note=note,
    )  # fmt: skip
    if days is None:
        await stop_subscriptions(conn, now, person["id"], plan["id"])
    access = await recompute(conn, now, person["id"], plan["id"])
    title = plan_title(plan, as_locale(person["locale"]))
    if access.forever:
        await voice.tell(conn, now, person, "granted.forever", title=title)
    else:
        await voice.tell(conn, now, person, "granted", title=title, until=access.until)
    await journal(
        conn, now, actor, "access.granted", person_id=person["id"], plan_id=plan["id"],
        days=days, note=note,
    )  # fmt: skip
    await settle(conn, now, person["id"], reason="granted", invite=True)
    return access


async def revoke(
    conn: Conn, now: datetime, voice: Voice, person: Row, plan: Row, *, actor: str, note: str
) -> bool:
    """End everything this person has in a plan up to now. Money is not returned by this."""
    newest = await conn.fetchval(
        "select max(l.id) from ledger l join access a using (person_id, plan_id)"
        " where l.person_id = $1 and l.plan_id = $2 and (a.forever or a.leave_at > $3)",
        person["id"], plan["id"], now,
    )  # fmt: skip
    if newest is None:
        return False
    await record(
        conn, now, "revoke", person_id=person["id"], plan_id=plan["id"], source="panel",
        actor=actor, cuts_through=newest, note=note,
    )  # fmt: skip
    await stop_subscriptions(conn, now, person["id"], plan["id"])
    await recompute(conn, now, person["id"], plan["id"])
    await voice.tell(
        conn, now, person, "revoked", title=plan_title(plan, as_locale(person["locale"]))
    )
    await journal(
        conn, now, actor, "access.revoked", person_id=person["id"], plan_id=plan["id"], note=note
    )
    await settle(conn, now, person["id"], reason="revoked")
    return True


async def trust_bot_with(
    conn: Conn, now: datetime, person_id: int, chat_id: int, *, managed: bool, actor: str
) -> bool:
    """Say whether the bot may remove this person from a chat. By default it may not touch
    anybody it did not let in."""
    await conn.execute("select from chats where id = $1 for share", chat_id)
    changed = await conn.fetchval(
        "update memberships set managed = $3,"
        " let_in_link = (select link_no from chats where id = $2)"
        " where person_id = $1 and chat_id = $2 and managed <> $3 and presence = 'in'"
        " returning true",
        person_id, chat_id, managed,
    )  # fmt: skip
    if not changed:
        return False
    if not managed:
        await conn.execute(
            "update removals set state = 'dropped', closed_at = $3, note = 'kept by the owner'"
            " where person_id = $1 and chat_id = $2 and state in ('held', 'queued')",
            person_id, chat_id, now,
        )  # fmt: skip
    await journal(
        conn, now, actor, "member.managed" if managed else "member.kept",
        person_id=person_id, chat_id=chat_id,
    )  # fmt: skip
    await settle(conn, now, person_id, reason="access ended")
    return True


async def save_plan(
    conn: Conn, now: datetime, plan_id: int | None, fields: dict[str, Any], chats: set[int], *,
    actor: str,
) -> int | None:  # fmt: skip
    """Create or change a plan. Orders keep the price and the days they were made with."""
    if plan_id is None:
        names = ", ".join(fields)
        marks = ", ".join(f"${n}" for n in range(2, len(fields) + 2))
        plan_id = await conn.fetchval(
            f"insert into plans (created_at, {names}) values ($1, {marks}) returning id",  # noqa: S608 - names from the code
            now, *fields.values(),
        )  # fmt: skip
        assert plan_id is not None  # noqa: S101 - an insert without a conflict returns a row
        before: set[int] = set()
        action, changes = "plan.created", {name: fields[name] for name in ("stars", "days")}
        people_affected = False
    else:
        old = await conn.fetchrow("select * from plans where id = $1 for no key update", plan_id)
        if old is None:
            return None
        marks = ", ".join(f"{name} = ${n}" for n, name in enumerate(fields, 2))
        await conn.execute(
            f"update plans set {marks} where id = $1",  # noqa: S608 - names from the code
            plan_id, *fields.values(),
        )  # fmt: skip
        before = {
            row["chat_id"]
            for row in await conn.fetch(
                "select chat_id from plan_chats where plan_id = $1", plan_id
            )
        }
        action = "plan.changed"
        changes = {name: [old[name], value] for name, value in fields.items() if old[name] != value}
        people_affected = before != chats or old["grace_days"] != fields["grace_days"]
        if before != chats:
            changes["chats"] = [sorted(before), sorted(chats)]
    await conn.execute(
        "delete from plan_chats where plan_id = $1 and chat_id <> all($2::bigint[])",
        plan_id, list(chats),
    )  # fmt: skip
    await conn.executemany(
        "insert into plan_chats (plan_id, chat_id) values ($1, $2)",
        [(plan_id, chat_id) for chat_id in sorted(chats - before)],
    )
    if changes:
        await journal(conn, now, actor, action, plan_id=plan_id, changes=changes)
    if people_affected:
        # All at once, so that the limit on removals sees the whole crowd and not one by one.
        await conn.execute(
            "update access set leave_at = until + make_interval(hours => 24 * $2)"
            " where plan_id = $1 and basis = 'payment' and not forever",
            plan_id, fields["grace_days"],
        )  # fmt: skip
        await enqueue(
            conn, now, "resettle", lane=f"plan:{plan_id}",
            data={"plan": plan_id, "after": 0, "invite": bool(chats - before)},
        )  # fmt: skip
    return plan_id


@handles("resettle")
async def resettle(work: Work) -> None:
    """A plan has changed: go through everyone who has ever had it, a page at a time."""
    plan_id = work.data["plan"]
    async with work.tools.pool.acquire() as conn:
        rows = await conn.fetch(
            "select person_id from access where plan_id = $1 and person_id > $2"
            " order by person_id limit $3",
            plan_id, work.data["after"], PAGE,
        )  # fmt: skip
    for row in rows:
        async with work.tools.pool.acquire() as conn, conn.transaction():
            now = work.clock.now()
            await lock_person(conn, row["person_id"])
            await recompute(conn, now, row["person_id"], plan_id, new_timers=True)
            await settle(
                conn, now, row["person_id"], reason="plan changed", invite=work.data["invite"]
            )
    async with work.step() as own:
        if len(rows) == PAGE:
            await enqueue(
                own, work.clock.now(), "resettle", lane=f"plan:{plan_id}",
                data=work.data | {"after": rows[-1]["person_id"]},
            )  # fmt: skip
        await work.done(own)
