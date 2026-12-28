from datetime import timedelta

import asyncpg
import pytest

from gatepass.access import lock_person
from gatepass.payments import Payment, ask_for_refund, record_payment
from tests.world import CHANNEL, GROUP, START, World


async def test_the_same_payment_never_counts_twice(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    await world.buy(ann, plan)
    until = (await world.access(ann))["until"]

    world.telegram.repeat_updates(3)  # the same update numbers
    await world.quiet()
    body = await world.value("select body from inbox where body->'message' ? 'successful_payment'")
    message = body["message"]
    world.telegram.push("message", message)  # the same payment under a new number
    await world.quiet()
    await world.later(minutes=31)  # and once more from the book of payments

    assert await world.value("select count(*) from ledger") == 1
    assert (await world.access(ann))["until"] == until
    assert sum("Payment received" in text for text in world.telegram.texts(ann)) == 1


@pytest.mark.parametrize("change", ["update ledger set days = 999", "delete from ledger",
                                    "truncate ledger cascade", "update journal set actor = 'x'",
                                    "delete from journal", "truncate journal"])  # fmt: skip
async def test_history_cannot_be_rewritten(world: World, change: str) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.buy(ann, await world.plan(await world.link()))
    with pytest.raises(asyncpg.RestrictViolationError):
        await world.pool.execute(change)


async def test_a_renewal_lost_during_a_long_outage_is_found_before_the_removal(
    world: World,
) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link(), recurring=True)
    first = await world.member(ann, plan)
    world.clock.move(days=30)
    world.telegram.renew(first)
    world.telegram.forget_updates()  # nobody was there for more than 24 hours
    world.restart()

    await world.later(days=5)

    assert world.telegram.is_in(CHANNEL, ann)
    assert (await world.access(ann))["until"] == START + timedelta(days=60)
    sources = await world.pool.fetch("select source from ledger order by id")
    assert [row["source"] for row in sources] == ["update", "star_book"]


async def test_telegram_is_silent_so_nobody_is_removed(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    await world.later(days=30, minutes=1)
    world.telegram.fail("getStarTransactions", "broken", times=50)
    await world.later(days=4)
    await world.later(hours=2)
    assert world.telegram.is_in(CHANNEL, ann)
    world.telegram.faults.clear()
    await world.later(hours=1)
    assert not world.telegram.is_in(CHANNEL, ann)


async def test_a_subscription_renews_fails_and_is_canceled(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link(), recurring=True)
    first = await world.member(ann, plan)
    assert world.telegram.count("createInvoiceLink") == 1

    await world.later(days=29, hours=23)
    assert not any("ends on" in text for text in world.telegram.texts(ann)), "it renews itself"
    world.clock.move(hours=1)
    world.telegram.renew(first)
    await world.quiet()
    assert "Renewed" in world.telegram.texts(ann)[-1]
    assert (await world.access(ann))["until"] == START + timedelta(days=60)

    world.clock.move(days=30)
    world.telegram.renew(first, enough_stars=False)
    await world.quiet()
    assert "could not renew" in world.telegram.texts(ann)[-1]
    assert world.telegram.is_in(CHANNEL, ann)
    await world.later(days=3, minutes=1)
    assert not world.telegram.is_in(CHANNEL, ann)


async def test_a_canceled_subscription_lasts_until_its_end(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link(), recurring=True)
    first = await world.member(ann, plan)
    world.telegram.change_subscription(first, "canceled")
    await world.quiet()
    assert "switched off" in world.telegram.texts(ann)[-1]
    await world.later(days=27, minutes=1)
    assert "Renew now" in world.telegram.texts(ann)[-1], "now a reminder makes sense"
    assert world.telegram.is_in(CHANNEL, ann)


async def test_buying_for_life_stops_the_monthly_payments(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    chat = await world.link()
    plan = await world.plan(chat, recurring=True)
    first = await world.member(ann, plan)
    # The owner turns the plan into a one-time purchase, and Ann buys it again.
    await world.pool.execute("update plans set recurring = false, days = null where id = $1", plan)
    await world.buy(ann, plan)
    assert world.telegram.subscriptions[first]["stopped_by_bot"]
    assert "for good" in world.telegram.texts(ann)[-1]


async def refund(world: World, person: int, charge: str) -> bool:
    async with world.pool.acquire() as conn, conn.transaction():
        await lock_person(conn, person)
        return await ask_for_refund(
            conn, world.clock.now(), person, charge, actor="owner", reason="asked"
        )


@pytest.mark.parametrize("trouble", [None, "lose_reply", "never_arrives", "flood", "broken"])
async def test_a_refund_closes_access_and_stops_renewal(world: World, trouble: str | None) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link(), recurring=True)
    charge = await world.member(ann, plan)
    if trouble:
        world.telegram.fail("refundStarPayment", trouble)

    assert await refund(world, ann, charge)
    await world.quiet()
    await world.retry()

    assert not world.telegram.is_in(CHANNEL, ann)
    assert await world.value("select sum(stars) from ledger") == 0
    assert await world.value("select state from refunds") == "done"
    assert world.telegram.subscriptions[charge]["stopped_by_bot"]
    assert sum("returned to you" in text for text in world.telegram.texts(ann)) == 1
    assert not await refund(world, ann, charge), "a payment goes back once"


async def test_a_refund_made_outside_the_bot(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    charge = await world.member(ann, await world.plan(await world.link()))
    world.telegram.give_back(charge, tell=False)
    await world.later(minutes=31)
    assert not world.telegram.is_in(CHANNEL, ann)


async def test_a_refund_that_telegram_refuses(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    charge = await world.member(ann, await world.plan(await world.link()))
    world.telegram.transactions.clear()
    assert await refund(world, ann, charge)
    await world.quiet()
    assert await world.value("select state from refunds") == "failed"
    assert await world.attention() == ["job_failed"]
    assert world.telegram.is_in(CHANNEL, ann), "the money stayed, so the access stays"


async def test_a_payment_that_matches_no_order(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.plan(await world.link())
    world.telegram.take_money(ann, {"payload": "something else", "stars": 50, "period": 0})
    await world.quiet()
    await world.later(minutes=31)
    assert await world.attention() == ["unmatched_payment"]
    assert await world.value("select count(*) from ledger") == 0
    assert sum("does not match" in t for t in world.telegram.texts(1000)) == 1


async def test_one_plan_opens_several_chats(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    first = await world.link()
    second = await world.link(GROUP, "The Table", "supergroup")
    plan = await world.plan(first, second)
    await world.buy(ann, plan)
    assert sum("personal way in" in text for text in world.telegram.texts(ann)) == 1
    await world.enter(ann)
    await world.enter(ann, "The Table")
    assert world.telegram.is_in(CHANNEL, ann)
    assert world.telegram.is_in(GROUP, ann)
    await world.later(days=30, minutes=1)
    await world.later(days=3)
    assert not world.telegram.is_in(CHANNEL, ann)
    assert not world.telegram.is_in(GROUP, ann)


async def test_another_plan_keeps_the_door_open(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    chat = await world.link()
    month = await world.plan(chat)
    year = await world.plan(chat, name_en="Year", days=365, stars=3000)
    await world.member(ann, month)
    await world.buy(ann, year)
    await world.later(days=40)
    assert world.telegram.is_in(CHANNEL, ann)


async def test_concurrent_copies_of_one_payment(world: World) -> None:
    import asyncio

    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    await world.order(ann, plan)
    payload = "gp1:" + (await world.value("select id from orders")).hex
    now = world.clock.now()

    async def once() -> bool:
        async with world.pool.acquire() as conn, conn.transaction():
            person = await lock_person(conn, ann)
            return await record_payment(
                conn, now, world.tools.voice, person,
                Payment("charge", payload, 300, now, "update"),
            )  # fmt: skip

    assert sorted(await asyncio.gather(*(once() for _ in range(8)))) == [False] * 7 + [True]
