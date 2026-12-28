import asyncio
import os
from collections.abc import AsyncIterator, Iterator
from uuid import uuid4

import asyncpg
import pytest

from gatepass import db
from tests.world import World

_NO_DATABASE = (
    "GATEPASS_TEST_DATABASE_URL is not set. These tests need a real PostgreSQL server and a "
    "superuser role on it. They fail without one on purpose: a skipped test about "
    "money looks like a passed one."
)


@pytest.fixture(scope="session")
def server_url() -> str:
    url = os.environ.get("GATEPASS_TEST_DATABASE_URL")
    if not url:
        pytest.fail(_NO_DATABASE, pytrace=False)
    return url.rsplit("/", 1)[0]


@pytest.fixture(scope="session")
def database_url(server_url: str) -> Iterator[str]:
    """One new database for this run, made by the real migrations."""
    name = f"gatepass_test_{uuid4().hex[:12]}"
    url = f"{server_url}/{name}"

    async def make() -> None:
        await _admin(server_url, f"create database {name}")
        pool = await db.connect(url, size=2)
        await db.migrate(pool)
        await pool.close()

    asyncio.run(make())
    yield url
    asyncio.run(_admin(server_url, f"drop database if exists {name} with (force)"))


async def _admin(server_url: str, command: str) -> None:
    connection = await asyncpg.connect(f"{server_url}/postgres")
    try:
        await connection.execute(command)
    finally:
        await connection.close()


async def _empty(pool: db.Pool) -> None:
    """Clear every table. A superuser may switch the guards of the ledger off for this."""
    async with pool.acquire() as conn, conn.transaction():
        tables = await conn.fetch(
            "select tablename from pg_tables where schemaname = 'public'"
            " and tablename <> 'schema_versions'"
        )
        await conn.execute("set local session_replication_role = replica")
        await conn.execute(";".join(f"delete from {row['tablename']}" for row in tables))


@pytest.fixture
async def pool(database_url: str) -> AsyncIterator[db.Pool]:
    pool = await db.connect(database_url, size=12)
    await _empty(pool)
    yield pool
    await pool.close()


@pytest.fixture
async def world(pool: db.Pool) -> AsyncIterator[World]:
    async with World.open(pool) as opened:
        yield opened
