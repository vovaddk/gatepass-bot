"""The bad moments, one by one. Each test stops the clockwork exactly where it hurts."""

import asyncio
from datetime import timedelta

import pytest

from gatepass.access import lock_person
from gatepass.chats import unlink
from gatepass.payments import Payment, ask_for_refund, payload_for, record_payment
from tests.world import CHANNEL, OWNER, World, blocked_on_a_lock, reached


@pytest.fixture(autouse=True)
def only_timers(world: World) -> None:
    """The regular check of a chat would do the same work a moment earlier."""
    world.scheduler.check_every = timedelta(days=10_000)


async def lapsed(world: World) -> tuple[int, int]:
    """Ann was a member, her time and the grace days are over, the removal is queued."""
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    await world.member(ann, plan)
    await world.later(days=30, minutes=1)
    world.clock.move(days=3)
    await world.scheduler.tick(world.clock.now())
    await world.work()  # reads the book of payments, which the removal waits for
    await world.scheduler.tick(world.clock.now())
    assert await world.value("select state from removals") == "queued"
    return ann, plan


async def test_payment_between_the_last_look_and_the_removal(world: World) -> None:
    ann, plan = await lapsed(world)
    invoice = await _invoice(world, ann, plan)
    gate = world.telegram.hold("getChatMember", "after")
    working = asyncio.create_task(world.work())
    await reached(gate)

    world.telegram.take_money(ann, invoice)
    await world.read()
    gate.opened.set()
    await working
    await world.quiet()

    assert world.telegram.is_in(CHANNEL, ann)
    assert world.telegram.count("unbanChatMember") == 0
    assert await world.value("select state from removals") == "dropped"


async def test_payment_while_telegram_is_removing_the_person(world: World) -> None:
    ann, plan = await lapsed(world)
    invoice = await _invoice(world, ann, plan)
    gate = world.telegram.hold("unbanChatMember", "before")
    working = asyncio.create_task(world.work())
    await reached(gate)

    world.telegram.take_money(ann, invoice)
    await world.read()
    gate.opened.set()
    await working
    await world.quiet()

    # Too late to stop the call, so the bot brings the person back instead.
    assert not world.telegram.is_in(CHANNEL, ann)
    assert "welcome back" in world.telegram.texts(ann)[-1]
    assert not any("has removed you" in text for text in world.telegram.texts(ann))
    await world.enter(ann)
    assert world.telegram.is_in(CHANNEL, ann)


async def test_removal_whose_reply_was_lost_and_then_a_payment(world: World) -> None:
    ann, plan = await lapsed(world)
    invoice = await _invoice(world, ann, plan)
    world.telegram.fail("unbanChatMember", "lose_reply")
    await world.work()
    assert not world.telegram.is_in(CHANNEL, ann)
    assert await world.value("select state from outbox where kind = 'remove'") == "waiting"

    world.telegram.take_money(ann, invoice)
    await world.retry()

    assert world.telegram.count("unbanChatMember") == 1, "nobody is removed after paying"
    await world.enter(ann)
    assert world.telegram.is_in(CHANNEL, ann)


async def test_removal_that_reaches_telegram_late(world: World) -> None:
    """The call timed out, the person paid and stayed, and then the old call went through."""
    ann, plan = await lapsed(world)
    invoice = await _invoice(world, ann, plan)
    world.telegram.fail("unbanChatMember", "never_arrives")
    await world.work()
    world.telegram.take_money(ann, invoice)
    await world.retry()
    assert world.telegram.is_in(CHANNEL, ann)

    world.telegram.set_status(CHANNEL, ann, "left", world.telegram.bot["id"])
    await world.quiet()

    assert "welcome back" in world.telegram.texts(ann)[-1]
    await world.enter(ann)
    assert world.telegram.is_in(CHANNEL, ann)


async def test_the_timer_waits_for_a_payment_that_is_being_written(world: World) -> None:
    """Two real transactions: the payment holds the person, the timer has to wait for it."""
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    await world.member(ann, plan)
    await world.later(days=30, minutes=1)
    order = await world.value("select id from orders")
    world.clock.move(days=3)
    now = world.clock.now()
    await world.scheduler.tick(now)
    await world.work()

    async with world.pool.acquire() as conn:
        payment = conn.transaction()
        await payment.start()
        person = await lock_person(conn, ann)
        await record_payment(
            conn, now, world.tools.voice, person,
            Payment("charge-2", payload_for(order), 300, now, "update"),
        )  # fmt: skip
        ticking = asyncio.create_task(world.scheduler.tick(now))
        await blocked_on_a_lock(world.pool)
        await payment.commit()
        await ticking

    await world.quiet()
    assert await world.value("select count(*) from removals") == 0
    assert world.telegram.is_in(CHANNEL, ann)


async def test_the_payment_waits_for_a_timer_that_was_first(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    await world.member(ann, plan)
    await world.later(days=30, minutes=1)
    invoice = await _invoice(world, ann, plan)
    world.clock.move(days=3)
    await world.scheduler.tick(world.clock.now())
    await world.work()

    async with world.pool.acquire() as conn:
        timer = conn.transaction()
        await timer.start()
        await lock_person(conn, ann)
        world.telegram.take_money(ann, invoice)
        reading = asyncio.create_task(world.read())
        await blocked_on_a_lock(world.pool)
        from gatepass.settle import settle

        await settle(conn, world.clock.now(), ann, reason="access ended")
        await timer.commit()
        await reading

    assert await world.value("select state from removals") == "dropped"
    await world.quiet()
    assert world.telegram.is_in(CHANNEL, ann)
    assert world.telegram.count("unbanChatMember") == 0


@pytest.mark.parametrize("when", ["before", "after"])
async def test_refund_while_the_door_is_opening(world: World, when: str) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    charge = await world.buy(ann, plan)
    url = world.telegram.press(ann, "Join")
    assert url
    gate = world.telegram.hold("approveChatJoinRequest", when)  # type: ignore[arg-type]
    world.telegram.open_link(ann, url)
    await world.read()
    working = asyncio.create_task(world.work())
    await reached(gate)

    world.telegram.give_back(charge)
    await world.read()
    gate.opened.set()
    await working
    await world.quiet()

    assert not world.telegram.is_in(CHANNEL, ann)
    assert (await world.access(ann))["until"] is None
    assert await world.value("select count(*) from ledger where kind = 'refund'") == 1


async def test_a_refund_while_joining_when_the_news_of_the_joining_is_lost(world: World) -> None:
    """Usually the update about a new member closes the door again. Here it never comes."""
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    charge = await world.buy(ann, plan)
    url = world.telegram.press(ann, "Join")
    assert url
    gate = world.telegram.hold("approveChatJoinRequest", "after")
    world.telegram.open_link(ann, url)
    await world.read()
    working = asyncio.create_task(world.work())
    await reached(gate)

    world.telegram.forget_updates()
    world.telegram.give_back(charge)
    await world.read()
    gate.opened.set()
    await working
    await world.quiet()
    assert not world.telegram.is_in(CHANNEL, ann)


async def test_made_an_administrator_at_the_last_moment(world: World) -> None:
    """The removal is on its way, and nobody has told the bot about the promotion."""
    ann, _ = await lapsed(world)
    gate = world.telegram.hold("getChatMember", "before")
    working = asyncio.create_task(world.work())
    await reached(gate)
    world.telegram.set_status(CHANNEL, ann, "administrator", OWNER)
    world.telegram.forget_updates()
    gate.opened.set()
    await working
    await world.quiet()
    assert world.telegram.is_in(CHANNEL, ann)
    assert world.telegram.count("unbanChatMember") == 0


async def test_nobody_enters_on_money_that_is_on_its_way_back(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    charge = await world.buy(ann, plan)
    url = world.telegram.press(ann, "Join")
    assert url
    world.telegram.open_link(ann, url)
    async with world.pool.acquire() as conn, conn.transaction():
        await lock_person(conn, ann)
        assert await ask_for_refund(
            conn, world.clock.now(), ann, charge, actor="owner", reason="asked"
        )
    world.telegram.fail("refundStarPayment", "never_arrives")
    await world.quiet()

    assert not world.telegram.is_in(CHANNEL, ann)
    assert world.telegram.count("approveChatJoinRequest") == 0
    await world.retry()
    assert await world.value("select state from refunds") == "done"


async def test_a_link_made_for_a_chat_that_was_unlinked_meanwhile(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    chat = await world.link()
    plan = await world.plan(chat)
    checkout = await world.check_out(ann, plan)
    world.telegram.charge(checkout)
    await world.read()
    gate = world.telegram.hold("createChatInviteLink", "after")
    working = asyncio.create_task(world.work())
    await reached(gate)

    async with world.pool.acquire() as conn, conn.transaction():
        assert await unlink(conn, world.clock.now(), chat, actor="owner")
    gate.opened.set()
    await working
    await world.quiet()

    assert await world.value("select count(*) from memberships where link is not null") == 0
    assert not any("personal way in" in text for text in world.telegram.texts(ann))
    assert [link["is_revoked"] for link in world.telegram.links.values()] == [True]


async def test_a_reply_from_an_earlier_linking_is_ignored(world: World) -> None:
    """Unlinked and linked again while Telegram was thinking: the number tells them apart."""
    ann = world.telegram.person(1, "Ann")
    chat = await world.link()
    plan = await world.plan(chat)
    await world.buy(ann, plan)
    url = world.telegram.press(ann, "Join")
    assert url
    world.telegram.open_link(ann, url)
    await world.read()
    gate = world.telegram.hold("approveChatJoinRequest", "after")
    working = asyncio.create_task(world.work())
    await reached(gate)

    async with world.pool.acquire() as conn, conn.transaction():
        await unlink(conn, world.clock.now(), chat, actor="owner")
    world.telegram.add_bot(CHANNEL, OWNER)
    await world.read()
    gate.opened.set()
    await working

    assert await world.value("select link_no from chats") == 2
    row = await world.row("select state, error from outbox where kind = 'answer_join'")
    assert (row["state"], row["error"]) == ("dropped", "the chat is no longer linked")
    await world.later(hours=1)  # the check after linking finds out who is inside
    assert await world.value("select presence from memberships") == "in"


async def test_two_people_and_the_last_use_of_a_code(world: World) -> None:
    ann, bob = world.telegram.person(1, "Ann"), world.telegram.person(2, "Bob")
    plan = await world.plan(await world.link())
    await world.pool.execute(
        "insert into promos (code, effect, amount, max_uses, created_at)"
        " values ('LAST', 'percent', 50, 1, $1)",
        world.clock.now(),
    )
    checkouts = []
    for person in (ann, bob):
        world.telegram.say(person, "/promo last")
        await world.quiet()
        invoice = await world.order(person, plan)
        assert invoice["stars"] == 150
        checkouts.append((person, invoice))
    asked = [world.telegram.check_out(person, invoice) for person, invoice in checkouts]
    await world.quiet()

    assert [checkout.ok for checkout in asked] == [True, False]
    assert "used up" in (asked[1].error or "")


async def _invoice(world: World, person: int, plan: int) -> dict[str, object]:
    """An invoice that is ready to be paid at the worst moment."""
    from uuid import uuid4

    order = uuid4()
    await world.pool.execute(
        "insert into orders (id, person_id, plan_id, stars, days, recurring, state, created_at,"
        " expires_at) values ($1, $2, $3, 300, 30, false, 'open', $4, $4)",
        order, person, plan, world.clock.now(),
    )  # fmt: skip
    return {"title": "Month", "payload": payload_for(order), "stars": 300, "period": 0}
