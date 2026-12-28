"""A made-up business to look at. Every person, channel and payment here is invented.

The history is written through the same functions the bot uses, so the ledger, the access and
the timers agree with each other. Telegram is replaced by the stand-in.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from random import Random
from uuid import UUID

from aiohttp import web

from gatepass import manual
from gatepass.access import lock_person, recompute, record
from gatepass.app import App, make_tools
from gatepass.clock import Clock
from gatepass.config import Settings
from gatepass.db import Conn, Pool, connect, journal, migrate, set_fact
from gatepass.i18n import LOCALES, Locale
from gatepass.panel import auth
from gatepass.payments import payload_for
from gatepass.say import Voice
from gatepass.settle import settle
from gatepass.standin.telegram import Telegram, build_app

log = logging.getLogger(__name__)

TOKEN = "7000000001:made-up-token-for-the-demo"  # noqa: S105 - it opens nothing
OWNER = 1000
CHANNEL = -1001000000001
GROUP = -1001000000002
WORKSHOP = -1001000000003

NAMES = {
    "en": (
        ("Alice", "Tom", "Freya", "Jonas", "Marta", "Felix", "Nora", "Hugo", "Clara", "Oscar",
         "Iris", "Leo", "Ada", "Simon", "Wanda"),
        ("Wren", "Marsh", "Holt", "Field", "Stone", "Lind", "Moss", "Barley", "Finch", "Rowe"),
    ),
    "uk": (
        ("Зоряна", "Остап", "Мирослава", "Іван", "Соломія", "Роман", "Дарина", "Гліб", "Ярина",
         "Лука", "Тарас", "Надія", "Юрій", "Катерина", "Богдан"),
        ("Коваль", "Лис", "Гай", "Вишня", "Бондар", "Мельник", "Сірко", "Дуб", "Клен", "Мак"),
    ),
}  # fmt: skip


@dataclass(frozen=True, slots=True)
class Plans:
    month: int
    year: int
    life: int
    week: int


class Seed:
    def __init__(self, conn: Conn, telegram: Telegram, voice: Voice, now: datetime) -> None:
        self.conn = conn
        self.telegram = telegram
        self.voice = voice
        self.now = now
        self.random = Random(20)  # the same people every time
        self.next_person = 5000
        self.chats: dict[int, int] = {}
        self.plans: Plans

    async def everything(self) -> None:
        await self._chats()
        await self._offer()
        await self._regulars()
        await self._others()
        await self._matters()

    async def _chats(self) -> None:
        self.telegram.person(OWNER, "Olena", "uk")
        for telegram_id, title, kind, strangers in (
            (CHANNEL, "Slow Kitchen", "channel", 9),
            (GROUP, "Slow Kitchen: table talk", "supergroup", 4),
            (WORKSHOP, "Sourdough week", "supergroup", 2),
        ):
            room = self.telegram.room(telegram_id, title, kind)
            room.members[OWNER] = "creator"
            room.members[self.telegram.bot["id"]] = "administrator"
            for n in range(strangers):  # people who were there before the bot
                stranger = self.telegram.person(900000 + abs(telegram_id) % 10 * 100 + n, "?")
                room.members[stranger] = "member"
            chat = await self.conn.fetchval(
                "insert into chats (telegram_id, title, kind, state, can_invite, can_restrict,"
                " linked_at) values ($1, $2, $3, 'linked', true, true, $4) returning id",
                telegram_id, title, kind, self.now - timedelta(days=260),
            )  # fmt: skip
            self.chats[telegram_id] = chat
            await journal(
                self.conn, self.now - timedelta(days=260), f"tg:{OWNER}", "chat.linked",
                chat_id=chat,
            )  # fmt: skip

    async def _offer(self) -> None:
        then = self.now - timedelta(days=255)
        await self.conn.execute(
            "insert into terms (body_en, body_uk, created_at) values ($1, $2, $3)",
            "You buy access to private channels about cooking. It is a digital service and starts"
            " at once.\n\nIf something is wrong, write to /paysupport within 14 days.",
            "Ви купуєте доступ до закритих каналів про кухню. Це цифрова послуга, вона починається"
            " одразу.\n\nЯкщо щось не так, напишіть на /paysupport протягом 14 днів.",
            then,
        )  # fmt: skip

        async def plan(
            en: str, uk: str, about_en: str, about_uk: str, stars: int, days: int | None,
            chats: tuple[int, ...], **more: int | bool,
        ) -> int:  # fmt: skip
            fields = {
                "name_en": en, "name_uk": uk, "about_en": about_en, "about_uk": about_uk,
                "stars": stars, "days": days, "recurring": False, "trial_days": 0,
                "grace_days": 3, "active": True, "position": 0,
            } | more  # fmt: skip
            made = await manual.save_plan(
                self.conn, then, None, fields, {self.chats[c] for c in chats}, actor="panel:olena"
            )
            assert made is not None  # noqa: S101 - a new plan is always made
            return made

        both = (CHANNEL, GROUP)
        self.plans = Plans(
            month=await plan(
                "Month", "Місяць", "New recipes every week and the table talk group",
                "Нові рецепти щотижня й група для розмов", 350, 30, both, recurring=True,
                trial_days=5, position=1,
            ),
            year=await plan(
                "Year", "Рік", "Twelve months for the price of nine",
                "Дванадцять місяців за ціною дев’яти", 3150, 365, both, grace_days=7, position=2,
            ),
            life=await plan(
                "For good", "Назавжди", "Everything, for as long as the kitchen is open",
                "Усе, доки кухня працює", 9000, None, both, position=3,
            ),
            week=await plan(
                "Sourdough week", "Тиждень закваски", "Seven days, one loaf, daily answers",
                "Сім днів, одна хлібина, щоденні відповіді", 600, 7, (WORKSHOP,), grace_days=0,
                position=4,
            ),
        )  # fmt: skip
        await self.conn.execute(
            "insert into promos (code, effect, amount, plan_id, max_uses, created_at) values"
            " ('AUTUMN-15', 'percent', 15, $1, 50, $3), ('FRIENDS', 'days', 7, null, null, $3),"
            " ('OPENING', 'percent', 30, $2, 20, $3)",
            self.plans.year, self.plans.week, then,
        )  # fmt: skip
        await self.conn.execute("update promos set active = false where code = 'OPENING'")

    async def person(self, since: datetime) -> int:
        self.next_person += self.random.randint(3, 60)
        locale: Locale = self.random.choice(LOCALES)
        first, last = (self.random.choice(names) for names in NAMES[locale])
        user = self.telegram.person(self.next_person, first, locale)
        self.telegram.users[user]["last_name"] = last
        await self.conn.execute(
            "insert into people (id, name, username, locale, terms_version, terms_at, created_at)"
            " values ($1, $2, $3, $4, 1, $5, $5)",
            user, f"{first} {last}", f"user{user}", locale, since,
        )  # fmt: skip
        return user

    async def order(self, person: int, plan: int, at: datetime) -> tuple[UUID, int, int | None]:
        row = await self.conn.fetchrow("select * from plans where id = $1", plan)
        assert row is not None  # noqa: S101 - made a moment ago
        order_id = UUID(int=self.random.getrandbits(128), version=4)
        await self.conn.execute(
            "insert into orders (id, person_id, plan_id, stars, days, recurring, state, created_at,"
            " expires_at, paid_at) values ($1, $2, $3, $4, $5, $6, 'paid', $7, $7, $7)",
            order_id, person, plan, row["stars"], row["days"], row["recurring"], at,
        )  # fmt: skip
        return order_id, row["stars"], row["days"]

    async def pay(
        self, person: int, plan: int, order: tuple[UUID, int, int | None], at: datetime
    ) -> str:
        at = at.replace(microsecond=0)
        order_id, stars, days = order
        charge = f"stx{self.random.getrandbits(96):024x}"
        await record(
            self.conn, at, "payment", person_id=person, plan_id=plan, order_id=order_id,
            charge_id=charge, stars=stars, days=days, forever=days is None, source="update",
            actor="telegram",
        )  # fmt: skip
        self._book(charge, stars, at, person, order_id, "source")
        return charge

    def _book(
        self, charge: str, stars: int, at: datetime, person: int, order: UUID, side: str
    ) -> None:
        self.telegram.transactions.append(
            {
                "id": charge, "amount": stars, "date": int(at.timestamp()),
                side: {
                    "type": "user", "transaction_type": "invoice_payment",
                    "user": self.telegram.users[person], "invoice_payload": payload_for(order),
                },
            }
        )  # fmt: skip

    async def place(self, person: int, chats: tuple[int, ...], since: datetime) -> None:
        """Put a person where their access says they should be."""
        until = await self.conn.fetchrow(
            "select bool_or(forever) as forever, max(leave_at) as leave_at from access"
            " where person_id = $1",
            person,
        )
        assert until is not None  # noqa: S101 - an aggregate always returns a row
        inside = until["forever"] or (until["leave_at"] and until["leave_at"] > self.now)
        for chat in chats:
            at = since if inside else until["leave_at"] or self.now
            await self.conn.execute(
                "insert into memberships (person_id, chat_id, presence, presence_at, managed)"
                " values ($1, $2, $3, $4, $5)",
                person, self.chats[chat], "in" if inside else "out", at, bool(inside),
            )  # fmt: skip
            if inside:
                self.telegram.chats[chat].members[person] = "member"
            else:
                await self.conn.execute(
                    "insert into removals (person_id, chat_id, state, reason, created_at,"
                    " closed_at) values ($1, $2, 'done', 'access ended', $3, $3)",
                    person, self.chats[chat], at,
                )  # fmt: skip

    async def _regulars(self) -> None:
        """Eight months of people who pay by the month. Fewer leave as time goes on."""
        for days_ago in range(240, 0, -2):
            newcomers = 1 if days_ago > 150 else self.random.choice((1, 1, 2, 2, 3))
            for _ in range(newcomers):
                start = self.now - timedelta(days=days_ago, minutes=self.random.randint(0, 1400))
                person = await self.person(start)
                trial = self.random.random() < 0.35
                if trial:
                    await record(
                        self.conn, start, "trial", person_id=person, plan_id=self.plans.month,
                        days=5, source="bot", actor="bot",
                    )  # fmt: skip
                    start += timedelta(days=self.random.uniform(2, 4.9))
                if not (trial and self.random.random() < 0.3):
                    await self._months(person, start)
                await recompute(self.conn, self.now, person, self.plans.month)
                await self.place(person, (CHANNEL, GROUP), start)

    async def _months(self, person: int, start: datetime) -> None:
        plan = self.plans.month
        if start >= self.now:
            return
        order = await self.order(person, plan, start)
        at, first, state = start, "", "active"
        for month in range(20):
            charge = await self.pay(person, plan, order, at)
            first = first or charge
            at += timedelta(days=30)
            leaves = self.random.random() < (0.24 if month == 0 else 0.11)
            if leaves:
                state = self.random.choice(("canceled", "canceled", "canceled", "failed"))
            if leaves or at >= self.now:
                break
        await self.conn.execute(
            "insert into subscriptions (order_id, person_id, plan_id, first_charge_id, state,"
            " updated_at) values ($1, $2, $3, $4, $5, $6)",
            order[0], person, plan, first, state, min(at, self.now),
        )  # fmt: skip

    async def _others(self) -> None:
        both = (CHANNEL, GROUP)
        for plan, count, oldest in ((self.plans.year, 23, 235), (self.plans.life, 6, 200)):
            for _ in range(count):
                start = self.now - timedelta(days=self.random.uniform(1, oldest))
                person = await self.person(start)
                await self.pay(person, plan, await self.order(person, plan, start), start)
                await recompute(self.conn, self.now, person, plan)
                await self.place(person, both, start)
        for days_ago, note in (
            (31, "Won the photo contest"), (12, "Helps to answer in the group"), (4, "Guest cook")
        ):  # fmt: skip
            start = self.now - timedelta(days=days_ago, minutes=100)
            person = await self.person(start)
            await record(
                self.conn, start, "grant", person_id=person, plan_id=self.plans.year, days=90,
                source="panel", actor="panel:olena", note=note,
            )  # fmt: skip
            await recompute(self.conn, self.now, person, self.plans.year)
            await journal(
                self.conn, start, "panel:olena", "access.granted", person_id=person,
                plan_id=self.plans.year, days=90, note=note,
            )  # fmt: skip
            await self.place(person, both, start)
        # Two people who got their money back.
        for days_ago in (6, 19):
            start = self.now - timedelta(days=days_ago + 2)
            person = await self.person(start)
            order = await self.order(person, self.plans.year, start)
            charge = await self.pay(person, self.plans.year, order, start)
            back = (self.now - timedelta(days=days_ago)).replace(microsecond=0)
            await record(
                self.conn, back, "refund", person_id=person, plan_id=self.plans.year,
                order_id=order[0], charge_id=charge, stars=-order[1], source="bot",
                actor="panel:olena",
            )  # fmt: skip
            self._book(charge, order[1], back, person, order[0], "receiver")
            await recompute(self.conn, self.now, person, self.plans.year)
            await self.place(person, both, start)

    async def _matters(self) -> None:
        """Things that wait for the owner."""
        await set_fact(self.conn, "stars_checked_at", self.now.isoformat())
        await set_fact(self.conn, "stars_offset", len(self.telegram.transactions))
        # The sourdough week ended for everybody at once, and there are too many of them.
        start = self.now - timedelta(days=7, hours=3)
        crowd = []
        for _ in range(27):
            person = await self.person(start - timedelta(hours=self.random.uniform(1, 90)))
            await self.pay(
                person, self.plans.week, await self.order(person, self.plans.week, start), start
            )
            await recompute(self.conn, self.now, person, self.plans.week)
            await self.conn.execute(
                "insert into memberships (person_id, chat_id, presence, presence_at, managed)"
                " values ($1, $2, 'in', $3, true)",
                person, self.chats[WORKSHOP], start,
            )  # fmt: skip
            self.telegram.chats[WORKSHOP].members[person] = "member"
            crowd.append(person)
        for person in crowd:
            await lock_person(self.conn, person)
            await settle(self.conn, self.now, person, reason="access ended")
        await self.conn.execute(
            "update timers set state = 'done', done_at = $1 where state = 'waiting'"
            " and due_at <= $1",
            self.now,
        )
        for person, body in (
            (crowd[0], "Hello! I paid for the sourdough week but my flour arrived late. Can I have"
             " two more days?"),
            (crowd[5], "Добрий день. Чи можна перейти з тижня на річний план і не платити двічі?"),
        ):  # fmt: skip
            question = await self.conn.fetchval(
                "insert into support (person_id, body, created_at) values ($1, $2, $3)"
                " returning id",
                person, body, self.now - timedelta(hours=self.random.uniform(1, 9)),
            )  # fmt: skip
            await self.conn.execute(
                "insert into attention (key, kind, details, created_at)"
                " values ($1, 'support', $2, $3)",
                f"support:{question}", {"person_id": person, "support_id": question}, self.now,
            )  # fmt: skip
        stranger = await self.person(self.now - timedelta(hours=5))
        charge = f"stx{self.random.getrandbits(96):024x}"
        await self.conn.execute(
            "insert into attention (key, kind, details, created_at)"
            " values ($1, 'unmatched_payment', $2, $3)",
            f"payment:{charge}",
            {"person_id": stranger, "charge_id": charge, "stars": 350, "payload": "old-bot-42",
             "happened_at": self.now.replace(microsecond=0).isoformat()},
            self.now - timedelta(hours=4),
        )  # fmt: skip


async def seed(pool: Pool, telegram: Telegram, voice: Voice, now: datetime) -> None:
    async with pool.acquire() as conn, conn.transaction():
        await Seed(conn, telegram, voice, now).everything()


async def add_accounts(pool: Pool, now: datetime, passwords: dict[str, str]) -> None:
    for login, password in passwords.items():
        hashed = await auth.hash_password(password)
        async with pool.acquire() as conn, conn.transaction():
            await auth.create_account(
                conn, now, login, hashed, "owner" if login == "olena" else "manager",
                locale="en", actor="console",
            )  # fmt: skip


async def run_demo(settings: Settings, passwords: dict[str, str]) -> None:
    """The stand-in Telegram, the bot and the panel in one process."""
    import uvicorn

    from gatepass.panel.app import build_panel

    clock = Clock()
    pool = await connect(settings.database_url.get_secret_value())
    try:
        await migrate(pool)
        if await pool.fetchval("select exists (select from people union all select from accounts)"):
            raise SystemExit("The demo needs an empty database: this one already has people in it.")
        telegram = Telegram(TOKEN, clock)
        runner = web.AppRunner(build_app(telegram), access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        fake = settings.model_copy(
            update={
                "telegram_api": f"http://127.0.0.1:{runner.addresses[0][1]}",
                "bot_token": type(settings.bot_token)(TOKEN),
                "owner_ids": (OWNER,),
            }
        )
        tools = make_tools(fake, pool, clock)
        await seed(pool, telegram, tools.voice, clock.now())
        await add_accounts(pool, clock.now(), passwords)
        stop = asyncio.Event()
        bot = asyncio.create_task(App(fake, tools).run(stop))
        server = uvicorn.Server(
            uvicorn.Config(
                build_panel(fake, pool, clock),
                host=settings.panel_host,
                port=settings.panel_port,
                server_header=False,
                proxy_headers=False,
                log_level="warning",
            )
        )
        try:
            await server.serve()
        finally:
            stop.set()
            await bot
            await tools.bot.session.close()
            await runner.cleanup()
    finally:
        await pool.close()
