"""Accounts, passwords and sessions of the panel."""

import asyncio
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from typing import Literal, get_args

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

from gatepass.db import Conn, Pool, Row, journal
from gatepass.i18n import Locale, as_locale

type Role = Literal["owner", "manager"]
ROLES: tuple[Role, ...] = get_args(Role.__value__)

SESSION_LIFE = timedelta(days=3)
SHORTEST_PASSWORD = 12
LONGEST_PASSWORD = 200
LOGIN_FORM = re.compile(r"[a-z0-9._-]{2,40}")

WINDOW = timedelta(minutes=15)
TRIES_PER_LOGIN = 8  # from one address
TRIES_PER_ADDRESS = 40

_hasher = PasswordHasher()
# One check takes 64 MB of memory, so only a few run at the same time.
_checks = asyncio.Semaphore(3)


@dataclass(frozen=True, slots=True)
class Account:
    id: int
    login: str
    role: Role
    locale: Locale
    csrf: str


class TooManyTriesError(Exception):
    pass


async def hash_password(password: str) -> str:
    async with _checks:
        return await asyncio.to_thread(_hasher.hash, password)


@cache
def _nobody() -> str:
    """Checked when the login is unknown, so the answer takes the same time."""
    return _hasher.hash(secrets.token_hex(16))


def _matches(password_hash: str | None, password: str) -> bool:
    try:
        _hasher.verify(password_hash or _nobody(), password)
    except (VerificationError, InvalidHashError):
        return False
    return password_hash is not None


async def verify(password_hash: str | None, password: str) -> bool:
    async with _checks:
        return await asyncio.to_thread(_matches, password_hash, password)


def same_text(one: str, other: str) -> bool:
    return hmac.compare_digest(one.encode(), other.encode())


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


async def count_try(pool: Pool, now: datetime, login: str, address: str) -> list[int]:
    """Every try is counted before the password is looked at, so parallel tries do not slip by."""
    ids = []
    limits = ((f"{address} {login}", TRIES_PER_LOGIN), (address, TRIES_PER_ADDRESS))
    async with pool.acquire() as conn, conn.transaction():
        for key, limit in sorted(limits):
            await conn.execute("select pg_advisory_xact_lock(hashtextextended($1, 7))", key)
            tries = await conn.fetchval(
                "select count(*) from login_attempts where key = $1 and at > $2", key, now - WINDOW
            )
            if tries >= limit:
                raise TooManyTriesError
            ids.append(
                await conn.fetchval(
                    "insert into login_attempts (key, at) values ($1, $2) returning id", key, now
                )
            )
    return ids


async def forget_tries(conn: Conn, tries: list[int]) -> None:
    """The password was right, so this try was not a guess."""
    await conn.execute("delete from login_attempts where id = any($1::bigint[])", tries)


async def log_in(pool: Pool, now: datetime, login: str, password: str, address: str) -> str | None:
    """Returns the token for the cookie, or None when the login or the password is wrong."""
    login = login.strip().lower()[:80]
    tries = await count_try(pool, now, login, address)
    account = await pool.fetchrow(
        "select id, password_hash, auth_version from accounts"
        " where login = $1 and disabled_at is null",
        login,
    )
    good = await verify(account["password_hash"] if account else None, password[:1000])
    if account is None or not good:
        return None
    token = secrets.token_urlsafe(32)
    async with pool.acquire() as conn, conn.transaction():
        # Checking the password takes time. If the password, the role or the state of the
        # account has changed since it was read, what was checked proves nothing any more.
        current = await conn.fetchval(
            "select true from accounts where id = $1 and auth_version = $2"
            " and disabled_at is null for share",
            account["id"], account["auth_version"],
        )  # fmt: skip
        if not current:
            return None
        await conn.execute(
            "insert into sessions (token_hash, account_id, auth_version, csrf, created_at,"
            " expires_at) values ($1, $2, $3, $4, $5, $6)",
            _digest(token), account["id"], account["auth_version"], secrets.token_urlsafe(24),
            now, now + SESSION_LIFE,
        )  # fmt: skip
        await forget_tries(conn, tries)
    return token


async def find_account(
    conn: Conn | Pool, now: datetime, token: str | None, *, lock: bool = False
) -> Account | None:
    """Who a cookie belongs to. With `lock`, nobody can change the account until we are done."""
    if not token:
        return None
    query = (
        "select a.id, a.login, a.role, a.locale, s.csrf from sessions s join accounts a"
        " on a.id = s.account_id and a.auth_version = s.auth_version"
        " where s.token_hash = $1 and s.expires_at > $2 and a.disabled_at is null"
    )
    if lock:
        query += " for share of a"
    row: Row | None = await conn.fetchrow(query, _digest(token), now)
    if row is None:
        return None
    return Account(row["id"], row["login"], row["role"], as_locale(row["locale"]), row["csrf"])


async def log_out(pool: Pool, token: str | None) -> None:
    if token:
        await pool.execute("delete from sessions where token_hash = $1", _digest(token))


async def create_account(
    conn: Conn, now: datetime, login: str, password_hash: str, role: Role, *,
    locale: Locale, actor: str,
) -> bool:  # fmt: skip
    created = await conn.fetchval(
        "insert into accounts (login, password_hash, role, locale, created_at)"
        " values ($1, $2, $3, $4, $5) on conflict (login) do nothing returning true",
        login, password_hash, role, locale, now,
    )  # fmt: skip
    if created:
        await journal(conn, now, actor, "account.created", login=login, role=role)
    return bool(created)


class LastOwnerError(Exception):
    """Somebody has to be able to manage the panel."""


async def change_account(
    conn: Conn, now: datetime, account_id: int, *, actor: str, role: Role | None = None,
    disabled: bool | None = None, password_hash: str | None = None,
) -> int | None:  # fmt: skip
    """Change who somebody is. All their sessions end. Returns the new version."""
    # One change at a time: two owners must not take the role from each other at once.
    await conn.execute("select pg_advisory_xact_lock(hashtextextended('accounts', 7))")
    row = await conn.fetchrow("select * from accounts where id = $1 for update", account_id)
    if row is None:
        return None
    new_role = role or row["role"]
    off = row["disabled_at"] is not None if disabled is None else disabled
    if new_role != "owner" or off:
        another = await conn.fetchval(
            "select true from accounts where role = 'owner' and disabled_at is null"
            " and id <> $1 limit 1",
            account_id,
        )
        if not another:
            raise LastOwnerError
    version: int = await conn.fetchval(
        "update accounts set role = $2, disabled_at = $3, password_hash = coalesce($4,"
        " password_hash), auth_version = auth_version + 1 where id = $1 returning auth_version",
        account_id, new_role, (row["disabled_at"] or now) if off else None, password_hash,
    )  # fmt: skip
    await conn.execute("delete from sessions where account_id = $1", account_id)
    changes = {
        "login": row["login"],
        "role": new_role if new_role != row["role"] else None,
        "disabled": off if off != (row["disabled_at"] is not None) else None,
        "password": True if password_hash else None,
    }
    await journal(
        conn, now, actor, "account.changed",
        **{key: value for key, value in changes.items() if value is not None},
    )  # fmt: skip
    return version
