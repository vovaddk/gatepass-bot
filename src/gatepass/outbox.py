"""Work that has to reach Telegram, written in the same transaction as its reason.

A job is claimed, tried and closed in separate short transactions. No transaction is open
while Telegram is being called. A crashed worker leaves a lease that runs out, and the job is
tried again, so every job must be safe to repeat.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from gatepass.db import Conn, Pool

LEASE = timedelta(seconds=90)


@dataclass(frozen=True, slots=True)
class Job:
    id: int
    kind: str
    lane: str
    person_id: int | None
    chat_id: int | None
    link_no: int | None
    data: dict[str, Any]
    attempts: int
    claim: UUID
    deadline: datetime | None
    created_at: datetime


async def enqueue(
    conn: Conn,
    now: datetime,
    kind: str,
    *,
    lane: str,
    person_id: int | None = None,
    chat_id: int | None = None,
    link_no: int | None = None,
    data: dict[str, Any] | None = None,
    urgent: bool = False,
    key: str | None = None,
    delay: timedelta = timedelta(0),
    deadline: datetime | None = None,
) -> int | None:
    """Add a job. With a `key`, the same job is added only once."""
    job_id: int | None = await conn.fetchval(
        "insert into outbox (kind, lane, person_id, chat_id, link_no, data, urgent, dedupe_key,"
        " run_at, deadline, created_at)"
        " values ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)"
        " on conflict (dedupe_key) do nothing returning id",
        kind, lane, person_id, chat_id, link_no, data or {}, urgent, key,
        now + delay, deadline, now,
    )  # fmt: skip
    return job_id


async def claim(pool: Pool, now: datetime) -> Job | None:
    """Take the next job. Only the oldest live job of a lane can be taken."""
    row = await pool.fetchrow(
        "update outbox set state = 'running', claim = $2, lease_until = $3,"
        " attempts = attempts + 1"
        " where id = ("
        "   select id from outbox job"
        "   where state in ('waiting', 'running')"
        "     and case state when 'waiting' then run_at <= $1 else lease_until <= $1 end"
        "     and not exists (select from outbox older where older.lane = job.lane"
        "                     and older.id < job.id and older.state in ('waiting', 'running'))"
        "   order by urgent desc, id limit 1 for update skip locked)"
        " returning id, kind, lane, person_id, chat_id, link_no, data, attempts, claim,"
        " deadline, created_at",
        now, uuid4(), now + LEASE,
    )  # fmt: skip
    return Job(**dict(row)) if row else None


async def still_ours(conn: Conn, job: Job) -> bool:
    found = await conn.fetchval(
        "select true from outbox where id = $1 and claim = $2 and state = 'running' for update",
        job.id, job.claim,
    )  # fmt: skip
    return bool(found)


async def close(conn: Conn, job: Job, now: datetime, state: str, error: str | None = None) -> None:
    await conn.execute(
        "update outbox set state = $3, error = $4, closed_at = $5, claim = null,"
        " lease_until = null where id = $1 and claim = $2",
        job.id, job.claim, state, error, now,
    )  # fmt: skip


async def put_back(
    pool: Pool, job: Job, run_at: datetime, error: str, *, count_attempt: bool = True
) -> None:
    await pool.execute(
        "update outbox set state = 'waiting', claim = null, lease_until = null, run_at = $3,"
        " error = $4, attempts = attempts - $5 where id = $1 and claim = $2",
        job.id, job.claim, run_at, error, 0 if count_attempt else 1,
    )  # fmt: skip
