"""The whole way of one person: pay, enter, run out, leave, come back."""

from datetime import timedelta

from tests.world import CHANNEL, START, World


async def test_from_payment_to_return(world: World) -> None:
    telegram = world.telegram
    ann = telegram.person(1, "Ann")
    plan = await world.plan(await world.link())

    await world.buy(ann, plan)
    access = await world.access(ann)
    assert access["until"] == START + timedelta(days=30)
    assert access["leave_at"] == START + timedelta(days=33)
    assert "Payment received" in telegram.texts(ann)[-2]
    assert "personal way in" in telegram.texts(ann)[-1]
    assert not telegram.is_in(CHANNEL, ann)

    await world.enter(ann)
    assert telegram.is_in(CHANNEL, ann)

    await world.later(days=27, minutes=1)
    assert "ends on 9 February 2027" in telegram.texts(ann)[-1]
    await world.later(days=2)
    assert "Less than a day left" in telegram.texts(ann)[-1]
    await world.later(days=1)
    assert "Your place is kept until 12 February 2027" in telegram.texts(ann)[-1]
    assert telegram.is_in(CHANNEL, ann)

    await world.later(days=3)
    assert not telegram.is_in(CHANNEL, ann)
    assert "has removed you" in telegram.texts(ann)[-1]
    assert telegram.chats[CHANNEL].members[ann] == "left", "removed, but not banned"

    await world.buy(ann, plan)
    assert (await world.access(ann))["until"] == world.clock.now() + timedelta(days=30)
    await world.enter(ann)
    assert telegram.is_in(CHANNEL, ann)
    assert await world.attention() == []


async def test_a_link_lets_in_only_its_owner(world: World) -> None:
    telegram = world.telegram
    ann, bob = telegram.person(1, "Ann"), telegram.person(2, "Bob")
    plan = await world.plan(await world.link())
    await world.buy(ann, plan)
    url = telegram.press(ann, "Join")
    assert url

    telegram.open_link(bob, url)
    await world.quiet()

    assert not telegram.is_in(CHANNEL, bob)
    assert (CHANNEL, bob) not in telegram.requests
    assert "cannot be passed on" in telegram.texts(bob)[-1]
    await world.enter(ann)
    assert telegram.is_in(CHANNEL, ann)


async def test_a_renewal_adds_to_the_days_that_are_left(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    await world.member(ann, plan)
    await world.later(days=10)
    await world.buy(ann, plan)
    assert (await world.access(ann))["until"] == START + timedelta(days=60)
    await world.later(days=35)
    assert world.telegram.is_in(CHANNEL, ann)
    await world.later(days=20)
    assert not world.telegram.is_in(CHANNEL, ann)
