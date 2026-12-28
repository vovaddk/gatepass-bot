"""Connections, migrations and the few helpers every module needs."""

import json
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import asyncpg
from asyncpg.pool import PoolConnectionProxy

from gatepass.config import MIGRATIONS

type Conn = asyncpg.Connection[asyncpg.Record] | PoolConnectionProxy[asyncpg.Record]
type Pool = asyncpg.Pool[asyncpg.Record]
type Row = asyncpg.Record

_MIGRATION_LOCK = 0x6761_7465


async def _prepare(conn: Any) -> None:
    await conn.set_type_codec(
        "jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog", format="text"
    )


async def connect(url: str, *, size: int = 10) -> Pool:
    if urlsplit(url).scheme not in {"postgres", "postgresql"}:
        raise ValueError("GATEPASS_DATABASE_URL must start with postgresql://")
    return await asyncpg.create_pool(
        url,
        min_size=1,
        max_size=size,
        init=_prepare,
        command_timeout=30,
        server_settings={
            "application_name": "gatepass",
            "timezone": "UTC",
            "idle_in_transaction_session_timeout": "30000",
        },
    )


async def migrate(pool: Pool) -> list[str]:
    """Apply the migrations that are missing. Safe to start twice at the same moment."""
    applied: list[str] = []
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("select pg_advisory_xact_lock($1)", _MIGRATION_LOCK)
        await conn.execute(
            "create table if not exists schema_versions ("
            "name text primary key, applied_at timestamptz not null default now())"
        )
        done = {row["name"] for row in await conn.fetch("select name from schema_versions")}
        for path in sorted(MIGRATIONS.glob("*.sql")):
            if path.name in done:
                continue
            await conn.execute(path.read_text("utf-8"))
            await conn.execute("insert into schema_versions (name) values ($1)", path.name)
            applied.append(path.name)
    return applied


async def journal(
    conn: Conn,
    now: datetime,
    actor: str,
    action: str,
    *,
    person_id: int | None = None,
    chat_id: int | None = None,
    plan_id: int | None = None,
    **details: Any,
) -> None:
    await conn.execute(
        "insert into journal (at, actor, action, person_id, chat_id, plan_id, details)"
        " values ($1, $2, $3, $4, $5, $6, $7)",
        now, actor, action, person_id, chat_id, plan_id, details,
    )  # fmt: skip


async def get_fact(conn: Conn, key: str) -> Any:
    return await conn.fetchval("select value from facts where key = $1", key)


async def set_fact(conn: Conn, key: str, value: Any) -> None:
    await conn.execute(
        "insert into facts (key, value) values ($1, $2)"
        " on conflict (key) do update set value = excluded.value",
        key, value,
    )  # fmt: skip
