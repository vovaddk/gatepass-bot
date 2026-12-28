"""The bot process: reads updates, handles them, keeps time and talks to Telegram."""

import asyncio
import logging
from contextlib import suppress
from datetime import timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.methods import DeleteWebhook, SetMyCommands
from aiogram.types import BotCommand

from gatepass import jobs, manual, reconcile  # noqa: F401 - they register the kinds of work
from gatepass.clock import Clock
from gatepass.config import Settings
from gatepass.db import Pool, connect, migrate
from gatepass.handlers import build_dispatcher
from gatepass.i18n import LOCALES
from gatepass.inbox import Inbox
from gatepass.say import Voice, plain
from gatepass.timers import Scheduler
from gatepass.worker import Tools, Worker

log = logging.getLogger(__name__)

WORKERS = 4
_ONE_BOT = 0x6761_7465_626F_74


def make_tools(settings: Settings, pool: Pool, clock: Clock | None = None) -> Tools:
    token = settings.bot_token.get_secret_value()
    session = AiohttpSession(
        api=TelegramAPIServer.from_base(settings.telegram_api), timeout=settings.request_timeout
    )
    return Tools(
        pool=pool,
        bot=Bot(token, session=session),
        clock=clock or Clock(),
        voice=make_voice(settings),
        invite_days=settings.invite_days,
        request_timeout=settings.request_timeout,
        token=token,
    )


def make_voice(settings: Settings) -> Voice:
    return Voice(settings.owner_ids, ZoneInfo(settings.timezone), settings.default_locale)


async def introduce(tools: Tools) -> None:
    """Tell Telegram the list of commands. Not important enough to stop the start."""
    names = ("plans", "access", "promo", "terms", "paysupport", "language")
    await tools.bot(DeleteWebhook(drop_pending_updates=False))
    for locale in LOCALES:
        commands = [
            BotCommand(command=name, description=plain(locale, f"command.{name}")) for name in names
        ]
        await tools.bot(
            SetMyCommands(commands=commands, language_code=locale if locale != "en" else None)
        )


class App:
    def __init__(self, settings: Settings, tools: Tools) -> None:
        self.tools = tools
        self.inbox = Inbox(tools, build_dispatcher())
        self.worker = Worker(tools)
        self.scheduler = Scheduler(tools.pool, tools.voice, timedelta(hours=settings.check_hours))

    async def _backlog(self) -> None:
        while True:
            try:
                return await self.inbox.wait_for_backlog()
            except Exception:
                log.exception("the inbox could not be read, trying again")
                await asyncio.sleep(2)

    async def _keep_time(self, stop: asyncio.Event) -> None:
        # What people did while the bot was off comes first, and only then the clock.
        waiting = asyncio.create_task(self._backlog())
        stopping = asyncio.create_task(stop.wait())
        await asyncio.wait({waiting, stopping}, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        while not stop.is_set():
            try:
                if await self.scheduler.tick(self.tools.clock.now()):
                    self.worker.wake.set()
            except Exception:
                log.exception("the timers could not run, trying again")
            with suppress(TimeoutError):
                async with asyncio.timeout(5):
                    await stop.wait()
        stopping.cancel()

    async def run(self, stop: asyncio.Event) -> None:
        async with self.tools.pool.acquire() as alone:
            if not await alone.fetchval("select pg_try_advisory_lock($1)", _ONE_BOT):
                raise SystemExit("Another gatepass bot is already working with this database.")
            try:
                await introduce(self.tools)
            except Exception as error:
                log.warning("commands were not set: %s", self.tools.redact(error))
            log.info("the bot is working")
            polling = asyncio.create_task(self.inbox.run_polling(stop))
            others = [
                asyncio.create_task(self.inbox.run_handling(stop, self.worker.wake)),
                asyncio.create_task(self._keep_time(stop)),
                *(asyncio.create_task(self.worker.run(stop)) for _ in range(WORKERS)),
            ]
            await stop.wait()
            polling.cancel()  # a long poll would hold the exit for half a minute
            await asyncio.gather(polling, *others, return_exceptions=True)
            await alone.execute("select pg_advisory_unlock($1)", _ONE_BOT)


async def run_bot(settings: Settings, stop: asyncio.Event) -> None:
    pool = await connect(settings.database_url.get_secret_value())
    try:
        await migrate(pool)
        tools = make_tools(settings, pool)
        try:
            await App(settings, tools).run(stop)
        finally:
            await tools.bot.session.close()
    finally:
        await pool.close()
