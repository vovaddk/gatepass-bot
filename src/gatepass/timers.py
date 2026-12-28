"""Everything that happens because time has passed. All of it is kept in the database."""

import logging
from datetime import datetime, timedelta

from gatepass.access import lock_person, recompute
from gatepass.db import Conn, Pool, Row, get_fact, set_fact
from gatepass.i18n import as_locale
from gatepass.reconcile import start_check
from gatepass.say import Voice, plain, plan_title
from gatepass.settle import LAPSED, ask_for_stars, close_if_empty, settle, stars_checked_at

log = logging.getLogger(__name__)

STARS_EVERY = timedelta(minutes=30)
SWEEP_EVERY = timedelta(hours=1)
PRUNE_EVERY = timedelta(hours=24)


async def run_due_timers(pool: Pool, voice: Voice, now: datetime, *, limit: int = 200) -> int:
    """Handle the timers that are due. Returns how many were handled."""
    async with pool.acquire() as conn:
        checked_at = await stars_checked_at(conn)
        rows = await conn.fetch(
            "select id, person_id, kind, due_at from timers"
            " where state = 'waiting' and due_at <= $1 order by due_at, id limit $2",
            now, limit,
        )  # fmt: skip
    handled = 0
    late = False
    for row in rows:
        if row["kind"] == "leave" and (checked_at is None or checked_at < row["due_at"]):
            # `settle` would refuse: the book of payments has to be read first.
            late = True
            continue
        async with pool.acquire() as conn, conn.transaction():
            person = await lock_person(conn, row["person_id"])
            timer = await conn.fetchrow(
                "update timers set state = 'done', done_at = $2 where id = $1"
                " and state = 'waiting' returning *",
                row["id"], now,
            )  # fmt: skip
            if timer is not None:
                await _ring(conn, now, voice, person, timer)
                handled += 1
    if late:
        async with pool.acquire() as conn:
            await ask_for_stars(conn, now)
    return handled


async def _ring(conn: Conn, now: datetime, voice: Voice, person: Row, timer: Row) -> None:
    if timer["kind"] == "leave":
        await recompute(conn, now, person["id"], timer["plan_id"])
        await settle(conn, now, person["id"], reason="access ended")
        return
    row = await conn.fetchrow(
        "select p.*, a.until, a.leave_at, a.basis, exists (select from subscriptions s"
        " where s.person_id = a.person_id and s.plan_id = a.plan_id and s.state = 'active')"
        " as renews from access a join plans p on p.id = a.plan_id"
        " where a.person_id = $1 and a.plan_id = $2",
        person["id"], timer["plan_id"],
    )  # fmt: skip
    # Telegram renews an active subscription by itself, and tells when it could not.
    if row is None or row["renews"] or row["until"] != timer["until"]:
        return
    kind = timer["kind"]
    if kind == "ended":
        if now >= row["leave_at"]:
            kind = "ended.now"
    elif now >= row["until"] or (kind == "soon" and now >= row["until"] - timedelta(days=1)):
        return  # the bot was off, and a later message says it better
    locale = as_locale(person["locale"])
    await voice.tell(
        conn, now, person, f"remind.{kind}",
        title=plan_title(row, locale), until=row["until"], leave=row["leave_at"],
        dedupe=f"timer:{timer['id']}",
        keyboard=[
            [{"text": plain(locale, "button.renew"), "callback_data": f"plan:{timer['plan_id']}"}]
        ],
    )  # fmt: skip


async def housekeeping(pool: Pool, now: datetime, check_every: timedelta) -> None:
    async with pool.acquire() as conn:
        checked = await stars_checked_at(conn)
        if checked is None or now - checked >= STARS_EVERY:
            await ask_for_stars(conn, now)
        if await _is_time(conn, now, "swept_at", SWEEP_EVERY):
            await sweep(conn, now)
        if await _is_time(conn, now, "pruned_at", PRUNE_EVERY):
            await prune(conn, now)
        empty = await conn.fetch(
            "select id from batches b where state = 'open' and not exists"
            " (select from removals r where r.batch_id = b.id and r.state = 'held')"
        )
        for batch in empty:
            async with conn.transaction():
                await close_if_empty(conn, now, batch["id"])
        due = await conn.fetch(
            "select c.id from chats c where c.state = 'linked' and not exists ("
            " select from chat_checks k where k.chat_id = c.id"
            " and k.started_at > $1 and k.started_at >= c.linked_at) order by c.id",
            now - check_every,
        )
        for chat in due:
            async with conn.transaction():
                await start_check(conn, now, chat["id"])


async def _is_time(conn: Conn, now: datetime, key: str, every: timedelta) -> bool:
    last = await get_fact(conn, key)
    if last and now - datetime.fromisoformat(last) < every:
        return False
    await set_fact(conn, key, now.isoformat())
    return True


async def sweep(conn: Conn, now: datetime) -> int:
    """Look for people who should be outside but whose removal got lost or was put off."""
    rows = await conn.fetch(
        "select distinct lapsed.person_id from chats c cross join lateral ("  # noqa: S608
        + LAPSED.replace("$1", "c.id").replace("$2", "$1")
        + " and not exists (select from removals r where r.person_id = m.person_id"
        " and r.chat_id = m.chat_id and (r.state in ('held', 'queued') or r.snooze_until > $1))"
        ") lapsed where c.state = 'linked' order by 1",
        now,
    )
    for row in rows:
        async with conn.transaction():
            await lock_person(conn, row["person_id"])
            await settle(conn, now, row["person_id"], reason="access ended")
    return len(rows)


async def prune(conn: Conn, now: datetime) -> None:
    """Forget what is no longer needed. The ledger and the journal are never touched.

    Telegram keeps an update for 24 hours and may start its numbering over after a quiet
    week, so an old number must not block a new update.
    """
    await conn.execute(
        "delete from inbox where state = 'done' and received_at < $1", now - timedelta(days=3)
    )
    await conn.execute(
        "update inbox set update_id = null where received_at < $1", now - timedelta(days=3)
    )
    await conn.execute(
        "delete from outbox where state in ('done', 'dropped', 'failed') and closed_at < $1",
        now - timedelta(days=30),
    )
    await conn.execute(
        "delete from timers where state <> 'waiting' and done_at < $1", now - timedelta(days=90)
    )
    await conn.execute(
        "delete from orders where state = 'open' and created_at < $1"
        " and not exists (select from ledger l where l.order_id = orders.id)",
        now - timedelta(days=30),
    )
    await conn.execute("delete from sessions where expires_at < $1", now)
    await conn.execute("delete from login_attempts where at < $1", now - timedelta(days=1))
    await conn.execute("delete from used_forms where at < $1", now - timedelta(days=30))


class Scheduler:
    def __init__(self, pool: Pool, voice: Voice, check_every: timedelta) -> None:
        self.pool = pool
        self.voice = voice
        self.check_every = check_every

    async def tick(self, now: datetime) -> int:
        await housekeeping(self.pool, now, self.check_every)
        return await run_due_timers(self.pool, self.voice, now)
