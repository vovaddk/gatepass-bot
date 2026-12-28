"""The numbers on the overview, checked against a business small enough to count by hand."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from gatepass import stats
from gatepass.access import recompute, record
from tests.world import World

KYIV = ZoneInfo("Europe/Kyiv")


class Shop:
    """Writes entries straight into the ledger, at any time in the past."""

    def __init__(self, world: World, plan: int) -> None:
        self.world = world
        self.plan = plan
        self.now = world.clock.now()

    async def person(self, person: int) -> None:
        await self.world.pool.execute(
            "insert into people (id, name, created_at) values ($1, $2, $3) on conflict do nothing",
            person, f"P{person}", self.now,
        )  # fmt: skip

    async def add(self, person: int, kind: str, days_ago: float, **more: Any) -> None:
        await self.person(person)
        plan = more.pop("plan", self.plan)
        at = more.pop("at", None) or self.now - timedelta(days=days_ago)
        async with self.world.pool.acquire() as conn, conn.transaction():
            await record(
                conn, at, kind, person_id=person, plan_id=plan, source="update",  # type: ignore[arg-type]
                actor="telegram", **more,
            )  # fmt: skip
            await recompute(conn, self.now, person, plan)

    async def pay(self, person: int, days_ago: float, charge: str = "", **more: Any) -> None:
        await self.add(
            person, "payment", days_ago, stars=more.pop("stars", 100), days=more.pop("days", 30),
            charge_id=charge or f"{person}-{days_ago}", **more,
        )  # fmt: skip

    async def refund(self, person: int, days_ago: float, charge: str) -> None:
        await self.add(person, "refund", days_ago, stars=-100, charge_id=charge)

    async def subscription(self, person: int, state: str) -> None:
        order = await self.world.value(
            "insert into orders (id, person_id, plan_id, stars, days, recurring, state, created_at,"
            " expires_at) values (gen_random_uuid(), $1, $2, 100, 30, true, 'paid', $3, $3)"
            " returning id",
            person, self.plan, self.now,
        )  # fmt: skip
        await self.world.pool.execute(
            "insert into subscriptions (order_id, person_id, plan_id, first_charge_id, state,"
            " updated_at) values ($1, $2, $3, $4, $5, $6)",
            order, person, self.plan, f"s{person}", state, self.now,
        )  # fmt: skip


@pytest.fixture
async def shop(world: World) -> Shop:
    return Shop(world, await world.plan())


async def test_a_month_begins_at_midnight_in_the_owners_city(shop: Shop) -> None:
    """31 December, 22:30 UTC is already January in Kyiv."""
    await shop.pay(1, 0, "late", at=datetime(2026, 12, 31, 22, 30, tzinfo=UTC))
    await shop.pay(2, 0, "early", at=datetime(2026, 12, 31, 21, 30, tzinfo=UTC), stars=70)
    await shop.pay(3, 0, "old", at=datetime(2026, 1, 31, 21, 30, tzinfo=UTC), stars=5000)
    await shop.refund(1, 0, "late")
    async with shop.world.pool.acquire() as conn:
        months = await stats.money_by_month(conn, shop.now, KYIV)
    assert [m.first_day for m in months][:: len(months) - 1] == [date(2026, 2, 1), date(2027, 1, 1)]
    assert (months[-1].received, months[-1].returned, months[-1].payments) == (100, 100, 1)
    assert (months[-2].received, months[-2].returned) == (70, 0)
    assert sum(m.received for m in months) == 170, "January of last year is out of the picture"


async def test_everyone_is_counted_once(shop: Shop) -> None:
    other = await shop.world.plan(name_en="Other")
    await shop.pay(1, 5)
    await shop.add(1, "grant", 5, days=30, plan=other)
    await shop.add(2, "grant", 5, days=30)
    await shop.add(3, "trial", 1, days=5)
    await shop.pay(4, 31)  # one day into the three days of grace
    await shop.pay(5, 40)
    await shop.subscription(1, "active")
    async with shop.world.pool.acquire() as conn:
        row = await stats.right_now(conn, shop.now)
    assert dict(row) == {
        "everyone": 4, "paid": 1, "granted": 1, "trial": 1, "grace": 1, "renewing": 1,
    }  # fmt: skip


async def test_who_stays(shop: Shop) -> None:
    # Two people started 100 days ago, on 2 October. One paid three times, the other once.
    for days_ago in (100, 70, 40):
        await shop.pay(1, days_ago)
    await shop.pay(2, 100)
    # Somebody who got the money back never was a customer.
    await shop.pay(3, 100, "gone")
    await shop.refund(3, 90, "gone")
    # Days that were given are not paid days.
    await shop.pay(4, 40)
    await shop.add(4, "grant", 10, days=300)
    async with shop.world.pool.acquire() as conn:
        cohorts = {c.first_day: c for c in await stats.retention(conn, shop.now, KYIV)}
    october, december = cohorts[date(2026, 10, 1)], cohorts[date(2026, 12, 1)]
    assert october.size == 2
    assert october.kept == ((1, 2), (1, 2), (0, 2), (0, 0), (0, 0), (0, 0))
    assert december.size == 1
    assert december.kept[0] == (0, 1)


async def test_what_ends_soon(shop: Shop) -> None:
    await shop.pay(1, 28)
    await shop.pay(2, 28)
    await shop.subscription(2, "active")
    await shop.pay(3, 29, days=None, forever=True)
    await shop.pay(4, 31)
    async with shop.world.pool.acquire() as conn:
        ahead = await stats.ending_by_day(conn, shop.now, KYIV)
        soon = await stats.leaving_soon(conn, shop.now)
    assert [(d.day, d.renewing, d.ending) for d in ahead if d.renewing or d.ending] == [
        (date(2027, 1, 12), 1, 1)
    ]
    assert [row["person_id"] for row in soon] == [1]


async def test_why_they_left(shop: Shop) -> None:
    await shop.pay(1, 40)
    await shop.pay(2, 40)
    await shop.subscription(2, "canceled")
    await shop.pay(3, 40)
    await shop.subscription(3, "failed")
    await shop.pay(4, 10, "back")
    await shop.refund(4, 5, "back")
    await shop.add(5, "trial", 10, days=5)
    await shop.add(6, "grant", 20, days=5)
    await shop.pay(7, 5)
    newest = await shop.world.value("select max(id) from ledger")
    await shop.add(7, "revoke", 1, cuts_through=newest)
    await shop.pay(8, 200)  # long ago
    await shop.pay(9, 40)  # left one plan, stays in another
    await shop.pay(9, 5, plan=await shop.world.plan(name_en="Other"))
    async with shop.world.pool.acquire() as conn:
        why = await stats.why_people_left(conn, shop.now)
    assert why == dict.fromkeys(
        ("not_renewed", "renewal_canceled", "renewal_failed", "refunded", "trial_over",
         "grant_over", "revoked"), 1,
    )  # fmt: skip
