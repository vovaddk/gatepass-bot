"""Runs the jobs of the outbox against Telegram."""

import asyncio
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import GetChatMember, TelegramMethod

from gatepass.access import lock_person, raise_attention
from gatepass.clock import Clock
from gatepass.db import Conn, Pool, Row
from gatepass.members import presence_of
from gatepass.outbox import Job, claim, close, put_back, still_ours
from gatepass.say import Voice

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 10
_ABOUT_MONEY = ("refund", "stop_subscription")
_NEVER_THERE = ("member not found", "user not found", "PARTICIPANT_ID_INVALID")


class ClaimLostError(Exception):
    """Another worker has this job now. Whatever we learned must not be written."""


class NotYetError(Exception):
    """Something has to be found out first. The job waits a little and is tried again."""


class ChatGoneError(Exception):
    """The chat was unlinked, or linked anew, after this job was created."""


@dataclass(slots=True)
class Tools:
    pool: Pool
    bot: Bot
    clock: Clock
    voice: Voice
    invite_days: int = 7
    request_timeout: float = 20
    token: str = ""

    def redact(self, error: object) -> str:
        """The bot token is part of every Telegram URL, and errors like to quote URLs."""
        text = f"{type(error).__name__}: {error}"
        return (text.replace(self.token, "***") if self.token else text)[:500]


class Work:
    """One attempt at one job."""

    def __init__(self, tools: Tools, job: Job) -> None:
        self.tools = tools
        self.job = job
        self.voice = tools.voice
        self.clock = tools.clock
        self.closed = False
        self.person: Row
        self.chat: Row

    @property
    def data(self) -> dict[str, Any]:
        return self.job.data

    async def call[T](self, method: TelegramMethod[T]) -> T:
        return await self.tools.bot(method, request_timeout=int(self.tools.request_timeout))

    async def presence(self, chat: int, person: int) -> str:
        """Where a person is right now, as Telegram sees it."""
        try:
            return presence_of(await self.call(GetChatMember(chat_id=chat, user_id=person)))
        except TelegramBadRequest as error:
            # Telegram answers like this about somebody who has never been in the chat.
            if any(text in error.message for text in _NEVER_THERE):
                return "out"
            raise

    @asynccontextmanager
    async def step(self) -> AsyncIterator[Conn]:
        """A transaction that first makes sure the job still stands.

        Locks go person, chat, job, the same order as everywhere else.
        """
        async with self.tools.pool.acquire() as conn, conn.transaction():
            if self.job.person_id is not None:
                self.person = await lock_person(conn, self.job.person_id)
            if self.job.chat_id is not None:
                chat = await conn.fetchrow(
                    "select * from chats where id = $1 for share", self.job.chat_id
                )
                if chat is None or chat["state"] != "linked" or chat["link_no"] != self.job.link_no:
                    raise ChatGoneError
                self.chat = chat
            if not await still_ours(conn, self.job):
                raise ClaimLostError
            yield conn

    async def done(self, conn: Conn, state: str = "done", note: str | None = None) -> None:
        await close(conn, self.job, self.clock.now(), state, note)
        self.closed = True


type Handler = Callable[[Work], Awaitable[None]]

HANDLERS: dict[str, Handler] = {}


def handles(kind: str) -> Callable[[Handler], Handler]:
    def add(handler: Handler) -> Handler:
        HANDLERS[kind] = handler
        return handler

    return add


class Worker:
    def __init__(self, tools: Tools) -> None:
        self.tools = tools
        self.wake = asyncio.Event()
        self._quiet_until = 0.0

    async def run_one(self) -> bool:
        """Take one job through one attempt. Returns False when there is nothing to do."""
        now = self.tools.clock.now()
        job = await claim(self.tools.pool, now)
        if job is None:
            return False
        if job.deadline is not None and now > job.deadline:
            await self._close(job, "dropped", "too late")
            return True
        work = Work(self.tools, job)
        try:
            await HANDLERS[job.kind](work)
            if not work.closed:
                await self._close(job, "done")
        except ClaimLostError:
            log.info("job %s was taken over", job.id)
        except ChatGoneError:
            await self._close(job, "dropped", "the chat is no longer linked")
        except NotYetError as error:
            later = self.tools.clock.now() + timedelta(seconds=10)
            await put_back(self.tools.pool, job, later, str(error), count_attempt=False)
        except TelegramRetryAfter as error:
            # Telegram names the wait for the whole bot, so every worker keeps quiet.
            wait = error.retry_after + 1
            self._quiet_until = asyncio.get_running_loop().time() + wait
            await put_back(
                self.tools.pool, job, now + timedelta(seconds=wait), "429", count_attempt=False
            )
        except (TelegramNetworkError, TelegramServerError, TimeoutError) as error:
            await self._try_later(job, self.tools.redact(error))
        except TelegramForbiddenError as error:
            await self._forbidden(job, self.tools.redact(error))
        except (TelegramBadRequest, TelegramNotFound) as error:
            await self._give_up(job, self.tools.redact(error))
        except TelegramAPIError as error:
            await self._try_later(job, self.tools.redact(error))
        except Exception as error:
            log.exception("job %s (%s) failed", job.id, job.kind)
            await self._try_later(job, self.tools.redact(error))
        return True

    async def _close(self, job: Job, state: str, error: str | None = None) -> None:
        async with self.tools.pool.acquire() as conn:
            await close(conn, job, self.tools.clock.now(), state, error)

    async def _try_later(self, job: Job, error: str) -> None:
        if job.attempts >= MAX_ATTEMPTS:
            await self._give_up(job, error)
            return
        pause = min(2**job.attempts, 300) * random.uniform(0.8, 1.2)
        await put_back(
            self.tools.pool, job, self.tools.clock.now() + timedelta(seconds=pause), error
        )

    async def _forbidden(self, job: Job, error: str) -> None:
        """In a private chat this means that the person has blocked the bot."""
        now = self.tools.clock.now()
        if job.chat_id is not None or job.person_id is None or job.kind in _ABOUT_MONEY:
            await self._give_up(job, error)
            return
        async with self.tools.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "update people set blocked_at = coalesce(blocked_at, $2) where id = $1",
                job.person_id, now,
            )  # fmt: skip
            await close(conn, job, now, "dropped", error)

    async def _give_up(self, job: Job, error: str) -> None:
        now = self.tools.clock.now()
        async with self.tools.pool.acquire() as conn, conn.transaction():
            if not await still_ours(conn, job):
                return
            await close(conn, job, now, "failed", error)
            if job.kind in ("message", "pass", "revoke_link", "answer_callback", "edit"):
                return  # nobody can do anything about these
            if job.kind == "remove":
                # Free the place, so the sweep can plan the removal again later.
                await conn.execute(
                    "update removals set state = 'dropped', closed_at = $2, note = $3"
                    " where id = $1 and state = 'queued'",
                    job.data["removal"], now, error,
                )  # fmt: skip
            if job.kind == "refund":
                # It can be asked for again. If the money did go back, Telegram says so then.
                await conn.execute(
                    "update refunds set state = 'failed', error = $2, settled_at = $3"
                    " where charge_id = $1 and state = 'asked'",
                    job.data["charge_id"], error, now,
                )  # fmt: skip
            if job.kind == "finish_check":
                await conn.execute(
                    "update chat_checks set state = 'dropped', finished_at = $2"
                    " where id = $1 and state = 'running'",
                    job.data["check"], now,
                )  # fmt: skip
            await raise_attention(
                conn, now, f"job:{job.kind}:{job.person_id}:{job.chat_id}", "job_failed",
                job=job.kind, person_id=job.person_id, chat_id=job.chat_id, error=error,
            )  # fmt: skip

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            quiet = self._quiet_until - asyncio.get_running_loop().time()
            if quiet > 0:
                await _wait(stop, quiet)
                continue
            try:
                busy = await self.run_one()
            except Exception:
                log.exception("the worker could not reach the database")
                await _wait(stop, 2)
                continue
            if not busy:
                self.wake.clear()
                await _wait(self.wake, 0.5)


async def _wait(event: asyncio.Event, seconds: float) -> None:
    try:
        async with asyncio.timeout(seconds):
            await event.wait()
    except TimeoutError:
        pass
