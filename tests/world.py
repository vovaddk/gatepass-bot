"""A small world for the tests: the real bot, a real database and a stand-in for Telegram."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiohttp import web

from gatepass import jobs, manual, reconcile  # noqa: F401 - they register the kinds of work
from gatepass.clock import ManualClock
from gatepass.db import Pool, Row
from gatepass.handlers import build_dispatcher
from gatepass.inbox import Inbox
from gatepass.say import Voice
from gatepass.standin.telegram import Checkout, Telegram, build_app
from gatepass.timers import Scheduler
from gatepass.worker import Tools, Worker

TOKEN = "123456:stand-in-token"
OWNER = 1000
START = datetime(2027, 1, 10, 9, 0, tzinfo=UTC)
CHANNEL = -1001000000001
GROUP = -1001000000002


class World:
    def __init__(self, pool: Pool, telegram: Telegram, tools: Tools, clock: ManualClock) -> None:
        self.pool = pool
        self.telegram = telegram
        self.tools = tools
        self.clock = clock
        self.restart()

    @classmethod
    @asynccontextmanager
    async def open(cls, pool: Pool) -> AsyncIterator["World"]:
        clock = ManualClock(START)
        telegram = Telegram(TOKEN, clock)
        runner = web.AppRunner(build_app(telegram), access_log=None, shutdown_timeout=0.1)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        session = AiohttpSession(api=TelegramAPIServer.from_base(f"http://127.0.0.1:{port}"))
        tools = Tools(
            pool=pool,
            bot=Bot(TOKEN, session=session),
            clock=clock,
            voice=Voice((OWNER,), ZoneInfo("Europe/Kyiv")),
            request_timeout=10,
            token=TOKEN,
        )
        telegram.person(OWNER, "Olena")
        try:
            yield cls(pool, telegram, tools, clock)
        finally:
            for gate in telegram.gates:
                gate.opened.set()
            client = await session.create_session()
            await client.close()  # aiogram's own close() sleeps for a quarter of a second
            await runner.cleanup()

    def restart(self) -> None:
        """A new process: everything the old one kept in memory is gone."""
        self.inbox = Inbox(self.tools, build_dispatcher())
        self.worker = Worker(self.tools)
        self.scheduler = Scheduler(self.pool, self.tools.voice, timedelta(hours=12))

    # --- moving things along -----------------------------------------------------------------

    async def read(self) -> None:
        """Take the updates from Telegram and handle them. Send nothing yet."""
        while await self.inbox.poll_once(0):
            pass
        while await self.inbox.handle_one():
            pass

    async def work(self) -> None:
        for _ in range(1000):
            if not await self.worker.run_one():
                return
        raise AssertionError("the bot never runs out of work")

    async def quiet(self) -> None:
        """Go on until neither side has anything left to do at this moment."""
        for _ in range(50):
            await self.read()
            if not await self.worker.run_one():
                await self.read()
                if not await self.worker.run_one():
                    return
            await self.work()
        raise AssertionError("the bot and Telegram never came to rest")

    async def later(self, **step: float) -> None:
        """Move the clock, then let the timers and everything they start run."""
        self.clock.move(**step)
        for _ in range(3):
            await self.scheduler.tick(self.clock.now())
            await self.quiet()

    async def retry(self) -> None:
        """Wait long enough for every job that was put off."""
        self.clock.move(minutes=6)
        await self.quiet()

    # --- people and money --------------------------------------------------------------------

    async def link(self, chat_id: int = CHANNEL, title: str = "Inner Circle",
                   kind: str = "channel", **rights: bool) -> int:  # fmt: skip
        self.telegram.room(chat_id, title, kind)
        self.telegram.add_bot(chat_id, OWNER, **rights)
        await self.quiet()
        return await self.value("select id from chats where telegram_id = $1", chat_id)

    async def plan(self, *chats: int, **fields: Any) -> int:
        values: dict[str, Any] = {
            "name_en": "Month", "name_uk": "Місяць", "about_en": "Everything inside",
            "about_uk": "Усе всередині", "stars": 300, "days": 30, "recurring": False,
            "trial_days": 0, "grace_days": 3, "created_at": self.clock.now(),
        } | fields  # fmt: skip
        names = ", ".join(values)
        marks = ", ".join(f"${n}" for n in range(1, len(values) + 1))
        plan_id = await self.value(
            f"insert into plans ({names}) values ({marks}) returning id", *values.values()
        )
        for chat in chats:
            await self.pool.execute("insert into plan_chats values ($1, $2)", plan_id, chat)
        return int(plan_id)

    async def order(self, person: int, plan_id: int) -> dict[str, Any]:
        """Walk through the bot up to the invoice."""
        self.telegram.say(person, "/plans")
        await self.quiet()
        name = await self.value("select name_en from plans where id = $1", plan_id)
        self.telegram.press(person, name)
        await self.quiet()
        plan = await self.row("select * from plans where id = $1", plan_id)
        self.telegram.press(person, "Subscribe" if plan["recurring"] else "Pay")
        await self.quiet()
        if self.telegram.texts(person)[-1].startswith("<b>Terms"):
            self.telegram.press(person, "agree")
            await self.quiet()
        return self.telegram.last_invoice(person)

    async def check_out(self, person: int, plan_id: int) -> Checkout:
        checkout = self.telegram.check_out(person, await self.order(person, plan_id))
        await self.quiet()
        return checkout

    async def buy(self, person: int, plan_id: int) -> str:
        """Pay and let everything settle, but do not enter the chat yet."""
        charge = self.telegram.charge(await self.check_out(person, plan_id))
        await self.quiet()
        return charge

    async def enter(self, person: int, title: str = "Inner Circle") -> bool:
        url = self.telegram.press(person, f"Join {title}")
        assert url is not None
        opened = self.telegram.open_link(person, url)
        await self.quiet()
        return opened

    async def member(self, person: int, plan_id: int) -> str:
        charge = await self.buy(person, plan_id)
        await self.enter(person)
        assert self.telegram.is_in(CHANNEL, person)
        return charge

    # --- looking inside ----------------------------------------------------------------------

    async def value(self, query: str, *args: Any) -> Any:
        return await self.pool.fetchval(query, *args)

    async def row(self, query: str, *args: Any) -> Row:
        found = await self.pool.fetchrow(query, *args)
        assert found is not None, f"nothing found: {query}"
        return found

    async def access(self, person: int) -> Row:
        return await self.row("select * from access where person_id = $1", person)

    async def jobs(self) -> list[tuple[Any, ...]]:
        """For a look at what went wrong."""
        rows = await self.pool.fetch("select kind, state, attempts, error from outbox order by id")
        return [tuple(row) for row in rows]

    async def attention(self) -> list[str]:
        rows = await self.pool.fetch(
            "select kind from attention where resolved_at is null order by id"
        )
        return [row["kind"] for row in rows]


async def reached(gate: Any) -> None:
    async with asyncio.timeout(5):
        await gate.reached.wait()


async def blocked_on_a_lock(pool: Pool) -> None:
    """Wait until some connection of this database really stands in front of a lock."""
    async with asyncio.timeout(5):
        while not await pool.fetchval(
            "select true from pg_stat_activity where datname = current_database()"
            " and wait_event_type = 'Lock' limit 1"
        ):
            await asyncio.sleep(0.01)
