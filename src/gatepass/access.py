"""Reading and writing the ledger, and the questions the rest of the bot asks about access."""

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from gatepass.db import Conn, Row
from gatepass.ledger import Access, Entry, Kind, work_out

REMINDERS = {"soon": timedelta(days=3), "last_call": timedelta(days=1)}

# Everybody who may be in a chat right now. $1: chat, $2: the time.
ENTITLED = (
    "select a.person_id from access a join plan_chats pc using (plan_id)"
    " where pc.chat_id = $1 and (a.forever or a.leave_at > $2)"
)


async def lock_person(conn: Conn, person_id: int) -> Row:
    """All changes to one person's money and access happen one after another."""
    # "No key": jobs and journal entries that only point at this person need not wait.
    row = await conn.fetchrow("select * from people where id = $1 for no key update", person_id)
    if row is None:
        raise LookupError(f"unknown person {person_id}")
    return row


async def record(
    conn: Conn,
    now: datetime,
    kind: Kind,
    *,
    person_id: int,
    plan_id: int,
    source: str,
    actor: str,
    happened_at: datetime | None = None,
    order_id: UUID | None = None,
    charge_id: str | None = None,
    stars: int = 0,
    days: int | None = None,
    forever: bool = False,
    paid_until: datetime | None = None,
    cuts_through: int | None = None,
    note: str = "",
) -> int | None:
    """Add one entry. Returns None when this payment, refund or trial is already there."""
    entry_id: int | None = await conn.fetchval(
        "insert into ledger (kind, person_id, plan_id, order_id, charge_id, stars, days,"
        " forever, paid_until, cuts_through, happened_at, recorded_at, source, actor, note)"
        " values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)"
        " on conflict do nothing returning id",
        kind, person_id, plan_id, order_id, charge_id, stars, days,
        forever, paid_until, cuts_through, happened_at or now, now, source, actor, note,
    )  # fmt: skip
    return entry_id


async def entries_of(conn: Conn, person_id: int, plan_id: int) -> list[Entry]:
    rows = await conn.fetch(
        "select id, kind, happened_at, days, forever, charge_id, paid_until, cuts_through"
        " from ledger where person_id = $1 and plan_id = $2 order by id",
        person_id, plan_id,
    )  # fmt: skip
    return [Entry(**dict(row)) for row in rows]


async def recompute(
    conn: Conn, now: datetime, person_id: int, plan_id: int, *, new_timers: bool = False
) -> Access:
    """Work the access out again and move the timers with it."""
    grace_days = await conn.fetchval("select grace_days from plans where id = $1", plan_id)
    access = work_out(await entries_of(conn, person_id, plan_id), timedelta(days=grace_days))
    before = await conn.fetchrow(
        "select until, forever, leave_at from access where person_id = $1 and plan_id = $2",
        person_id, plan_id,
    )  # fmt: skip
    await conn.execute(
        "insert into access (person_id, plan_id, until, forever, leave_at, basis, updated_at)"
        " values ($1, $2, $3, $4, $5, $6, $7)"
        " on conflict (person_id, plan_id) do update set until = excluded.until,"
        " forever = excluded.forever, leave_at = excluded.leave_at, basis = excluded.basis,"
        " updated_at = excluded.updated_at",
        person_id, plan_id, access.until, access.forever, access.leave_at, access.basis, now,
    )  # fmt: skip
    after = (access.until, access.forever, access.leave_at)
    if new_timers or before is None or tuple(before) != after:
        await _set_timers(conn, now, person_id, plan_id, access)
    return access


async def _set_timers(
    conn: Conn, now: datetime, person_id: int, plan_id: int, access: Access
) -> None:
    await conn.execute(
        "update timers set state = 'dropped', done_at = $3"
        " where person_id = $1 and plan_id = $2 and state = 'waiting'"
        # A message that is due and still true is on its way out. It must not get lost.
        " and not (kind <> 'leave' and due_at <= $3 and until is not distinct from $4)",
        person_id, plan_id, now, access.until,
    )  # fmt: skip
    if access.until is None or access.leave_at is None:
        return
    due: list[tuple[str, datetime]] = [
        (kind, access.until - lead) for kind, lead in REMINDERS.items() if access.until - lead > now
    ]
    if access.until > now:
        due.append(("ended", access.until))
    due.append(("leave", access.leave_at))
    await conn.executemany(
        "insert into timers (person_id, plan_id, kind, due_at, until) values ($1,$2,$3,$4,$5)",
        [(person_id, plan_id, kind, at, access.until) for kind, at in due],
    )


async def may_be_in(conn: Conn, person_id: int, chat_id: int, now: datetime) -> bool:
    found = await conn.fetchval(
        "select true from access a join plan_chats pc using (plan_id)"
        " where a.person_id = $1 and pc.chat_id = $2 and (a.forever or a.leave_at > $3) limit 1",
        person_id, chat_id, now,
    )  # fmt: skip
    return bool(found)


async def may_enter(conn: Conn, person_id: int, chat_id: int, now: datetime) -> bool:
    """Stricter than staying: a plan whose money is on its way back opens no door."""
    found = await conn.fetchval(
        "select true from access a join plan_chats pc using (plan_id)"
        " where a.person_id = $1 and pc.chat_id = $2 and (a.forever or a.leave_at > $3)"
        " and not exists (select from refunds r where r.person_id = a.person_id"
        "                 and r.plan_id = a.plan_id and r.state = 'asked') limit 1",
        person_id, chat_id, now,
    )  # fmt: skip
    return bool(found)


async def raise_attention(conn: Conn, now: datetime, key: str, kind: str, **details: Any) -> bool:
    """Ask a human. Returns False when the same question is already open."""
    created = await conn.fetchval(
        "insert into attention (key, kind, details, created_at) values ($1, $2, $3, $4)"
        " on conflict (key) where resolved_at is null do nothing returning true",
        key, kind, details, now,
    )  # fmt: skip
    return bool(created)


async def resolve_attention(conn: Conn, now: datetime, key: str, actor: str) -> None:
    await conn.execute(
        "update attention set resolved_at = $2, resolved_by = $3"
        " where key = $1 and resolved_at is null",
        key, now, actor,
    )  # fmt: skip
