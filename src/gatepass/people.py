from datetime import datetime

from aiogram.types import User

from gatepass.db import Conn, Row
from gatepass.i18n import as_locale


async def remember(
    conn: Conn, now: datetime, user: User, *, default_locale: str, talking: bool = True
) -> Row:
    """Write down who is talking to the bot. A language they chose themselves is kept."""
    row = await conn.fetchrow(
        "insert into people (id, name, username, locale, created_at) values ($1, $2, $3, $4, $5)"
        " on conflict (id) do update set name = excluded.name, username = excluded.username,"
        " blocked_at = case when $6 then null else people.blocked_at end"
        " returning *",
        user.id, user.full_name[:128], user.username,
        as_locale(user.language_code, as_locale(default_locale)), now, talking,
    )  # fmt: skip
    assert row is not None  # noqa: S101 - an upsert always returns a row
    return row
