"""Updates from Telegram: stored first, confirmed second, handled third.

aiogram's own polling confirms an update as soon as it has started a task for it. A crash at
that moment would lose a payment, so the bot keeps its own small loop.
"""

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

import asyncpg
from aiogram import Bot, Dispatcher
from aiogram.exceptions import AiogramError, TelegramConflictError, TelegramRetryAfter
from aiogram.methods import TelegramMethod
from aiogram.types import Update

from gatepass.access import raise_attention
from gatepass.db import Pool
from gatepass.worker import Tools

log = logging.getLogger(__name__)

ALLOWED_UPDATES = [
    "message",
    "callback_query",
    "pre_checkout_query",
    "my_chat_member",
    "chat_member",
    "chat_join_request",
    "subscription",
]
MAX_ATTEMPTS = 6
PAGE = 100  # Telegram's own limit


type RawUpdate = dict[str, Any]


class GetRawUpdates(TelegramMethod[list[RawUpdate]]):
    """`getUpdates` without reading the content.

    aiogram checks a whole page of updates at once. One update it does not understand, say
    after a change on Telegram's side, would block all the others, payments included. Here
    each update is stored as it came and is read later, one by one.
    """

    __returning__ = list[dict[str, Any]]
    __api_method__ = "getUpdates"

    offset: int | None = None
    timeout: int | None = None
    allowed_updates: list[str] | None = None


def concerns_us(update: RawUpdate) -> bool:
    """What people write to each other in a group is not read and not kept.

    A message about money is kept wherever it comes from.
    """
    message = update.get("message")
    chat = message.get("chat") if isinstance(message, dict) else None
    return (
        not isinstance(message, dict)
        or not isinstance(chat, dict)
        or chat.get("type") == "private"
        or "successful_payment" in message
        or "refunded_payment" in message
    )


def storable(value: Any) -> Any:
    """PostgreSQL has no place for a zero character."""
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [storable(item) for item in value]
    if isinstance(value, dict):
        return {key: storable(item) for key, item in value.items()}
    return value


async def store(pool: Pool, now: datetime, updates: list[RawUpdate]) -> int:
    """Keep the updates. One that is here already is not stored again."""
    stored = 0
    async with pool.acquire() as conn, conn.transaction():
        for update in filter(concerns_us, updates):
            kind = next((key for key in update if key != "update_id"), "unknown")
            insert = (
                "insert into inbox (update_id, kind, body, next_try_at, received_at, state, error)"
                " values ($1, $2, $3, $4, $4, $5, $6) on conflict (update_id) do nothing"
                " returning seq"
            )
            try:
                async with conn.transaction():
                    seq = await conn.fetchval(
                        insert, update["update_id"], kind, storable(update), now, "new", None
                    )
            except asyncpg.DataError as error:
                # One update that cannot be kept must not stop all the others behind it.
                log.error("update %s could not be stored: %s", update["update_id"], error)
                body = {"update_id": update["update_id"]}
                seq = await conn.fetchval(
                    insert, update["update_id"], kind, body, now, "failed", str(error)
                )
                if seq is not None:
                    await raise_attention(
                        conn, now, f"update:{seq}", "update_failed", seq=seq, error=str(error)
                    )
            stored += seq is not None
    return stored


class Inbox:
    def __init__(self, tools: Tools, dispatcher: Dispatcher) -> None:
        self.tools = tools
        self.dispatcher = dispatcher
        self.arrived = asyncio.Event()
        self.caught_up = asyncio.Event()
        self._offset: int | None = None
        self._last_seen: datetime | None = None

    async def poll_once(self, wait: int = 25) -> int:
        """Ask Telegram for news. The next question confirms what is stored by then."""
        now = self.tools.clock.now()
        if self._last_seen and now - self._last_seen > timedelta(days=6):
            self._offset = None  # after a quiet week Telegram may number from a new place
        bot: Bot = self.tools.bot
        updates = await bot(
            GetRawUpdates(offset=self._offset, timeout=wait, allowed_updates=ALLOWED_UPDATES),
            request_timeout=wait + 10,
        )
        if updates:
            await store(self.tools.pool, self.tools.clock.now(), updates)
            self._offset = max(update["update_id"] for update in updates) + 1
            self._last_seen = now
            self.arrived.set()
        if len(updates) < PAGE:
            # Nothing older is waiting. An empty answer may never come: in a busy chat
            # something happens all the time.
            self.caught_up.set()
        return len(updates)

    async def wait_for_backlog(self) -> None:
        """Return when everything that happened while the bot was off has been looked at."""
        await self.caught_up.wait()
        newest = await self.tools.pool.fetchval("select max(seq) from inbox")
        while await self.tools.pool.fetchval(  # noqa: ASYNC110 - the news is in the database
            "select exists (select from inbox where state = 'new' and attempts = 0 and seq <= $1)",
            newest,
        ):
            await asyncio.sleep(0.2)

    async def handle_one(self) -> bool:
        """Handle the oldest update. Its effects and its "done" mark are one transaction."""
        now = self.tools.clock.now()
        row_seq: int | None = None
        try:
            async with self.tools.pool.acquire() as conn, conn.transaction():
                row = await conn.fetchrow(
                    "select seq, body, received_at from inbox where state = 'new'"
                    " and next_try_at <= $1 order by seq limit 1 for update",
                    now,
                )
                if row is None:
                    return False
                row_seq = row["seq"]
                update = Update.model_validate(row["body"], context={"bot": self.tools.bot})
                await self.dispatcher.feed_update(
                    self.tools.bot, update, conn=conn, now=now, voice=self.tools.voice,
                    received_at=row["received_at"],
                )  # fmt: skip
                await conn.execute(
                    "update inbox set state = 'done', done_at = $2, attempts = attempts + 1"
                    " where seq = $1",
                    row_seq, now,
                )  # fmt: skip
        except Exception as error:
            if row_seq is None:
                raise
            log.exception("update %s was not handled", row_seq)
            await self._failed(row_seq, now, self.tools.redact(error))
        return True

    async def _failed(self, seq: int, now: datetime, error: str) -> None:
        """Try again later, and never throw an update away: it may be a payment."""
        async with self.tools.pool.acquire() as conn, conn.transaction():
            attempts = await conn.fetchval(
                "update inbox set attempts = attempts + 1, error = $2,"
                " next_try_at = $3::timestamptz + interval '1 second' * power(3, attempts),"
                " state = case when attempts + 1 >= $4 then 'failed' else 'new' end"
                " where seq = $1 returning attempts",
                seq, error, now, MAX_ATTEMPTS,
            )  # fmt: skip
            if attempts >= MAX_ATTEMPTS:
                await raise_attention(
                    conn, now, f"update:{seq}", "update_failed", seq=seq, error=error
                )

    async def run_polling(self, stop: asyncio.Event) -> None:
        pause = 1.0
        while not stop.is_set():
            try:
                # The first question must not wait for news: the timers wait for its answer.
                await self.poll_once(25 if self.caught_up.is_set() else 0)
                pause = 1.0
            except TelegramRetryAfter as error:
                await _sleep(stop, error.retry_after)
            except TelegramConflictError:
                log.error("another program is reading the updates of this bot")
                await _sleep(stop, 10)
            except (AiogramError, TimeoutError, OSError) as error:
                log.warning("no answer from Telegram: %s", self.tools.redact(error))
                await _sleep(stop, pause)
                pause = min(pause * 2, 30)
            except Exception as error:
                log.error("updates could not be stored: %s", self.tools.redact(error))
                await _sleep(stop, pause)
                pause = min(pause * 2, 30)

    async def run_handling(self, stop: asyncio.Event, wake_worker: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                busy = await self.handle_one()
            except Exception:
                log.exception("the inbox could not be read")
                await _sleep(stop, 2)
                continue
            if busy:
                wake_worker.set()
                continue
            self.arrived.clear()
            try:
                async with asyncio.timeout(1):
                    await self.arrived.wait()
            except TimeoutError:
                pass


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    try:
        async with asyncio.timeout(seconds):
            await stop.wait()
    except TimeoutError:
        pass
