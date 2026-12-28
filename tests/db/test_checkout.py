from datetime import timedelta

import pytest

from tests.world import CHANNEL, World


async def promo(world: World, **fields: object) -> None:
    values = {"code": "SPRING", "effect": "percent", "amount": 25,
              "created_at": world.clock.now()} | fields  # fmt: skip
    marks = ", ".join(f"${n}" for n in range(1, len(values) + 1))
    await world.pool.execute(
        f"insert into promos ({', '.join(values)}) values ({marks})", *values.values()
    )


async def test_an_invoice_can_be_paid_only_by_its_owner(world: World) -> None:
    ann, bob = world.telegram.person(1, "Ann"), world.telegram.person(2, "Bob")
    plan = await world.plan(await world.link(), recurring=True)
    invoice = await world.order(ann, plan)
    checkout = world.telegram.check_out(bob, invoice)
    await world.quiet()
    assert checkout.ok is False
    assert "another person" in (checkout.error or "")


async def test_an_invoice_is_paid_once(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    checkout = await world.check_out(ann, plan)
    world.telegram.charge(checkout)
    again = world.telegram.check_out(ann, checkout.invoice)
    await world.quiet()
    assert again.ok is False


@pytest.mark.parametrize(
    ("change", "answer"),
    [
        ("update plans set active = false", "not on sale"),
        ("update chats set state = 'unlinked'", "not on sale"),
        ("update orders set stars = 1", "does not match"),
        ("insert into terms (body_en, body_uk, created_at) values ('a', 'b', now())", "terms"),
    ],
)
async def test_the_last_check_sees_what_has_changed(world: World, change: str, answer: str) -> None:
    ann = world.telegram.person(1, "Ann")
    invoice = await world.order(ann, await world.plan(await world.link()))
    await world.pool.execute(change)
    checkout = world.telegram.check_out(ann, invoice)
    await world.quiet()
    assert checkout.ok is False
    assert answer in (checkout.error or "")


async def test_an_old_invoice_is_refused(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    invoice = await world.order(ann, await world.plan(await world.link()))
    world.clock.move(minutes=61)
    checkout = world.telegram.check_out(ann, invoice)
    await world.quiet()
    assert "out of date" in (checkout.error or "")


async def test_an_answer_that_would_come_too_late_is_not_sent(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    invoice = await world.order(ann, await world.plan(await world.link()))
    world.telegram.check_out(ann, invoice)
    await world.read()
    world.clock.move(seconds=15)
    await world.quiet()
    assert world.telegram.count("answerPreCheckoutQuery") == 0


async def test_terms_come_before_the_first_payment(world: World) -> None:
    await world.pool.execute(
        "insert into terms (body_en, body_uk, created_at) values ('Be kind.', 'Без зла.', now())"
    )
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    await world.buy(ann, plan)
    agreed = "select terms_version = (select version from terms) from people where id = 1"
    assert await world.value(agreed)
    assert any("Be kind." in text for text in world.telegram.texts(ann))
    await world.buy(ann, plan)
    assert sum("Be kind." in text for text in world.telegram.texts(ann)) == 1


async def test_a_discount(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    await promo(world)
    world.telegram.say(ann, "/promo spring")
    await world.quiet()
    await world.buy(ann, plan)
    assert await world.value("select stars from ledger") == 225
    world.telegram.say(ann, "/promo spring")
    await world.quiet()
    assert "does not work" in world.telegram.texts(ann)[-1], "one person uses a code once"


async def test_a_discount_does_not_touch_a_monthly_subscription(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link(), recurring=True)
    await promo(world)
    world.telegram.say(ann, "/promo SPRING")
    await world.quiet()
    assert "cannot change the price" in world.telegram.texts(ann)[-1]
    assert (await world.order(ann, plan))["stars"] == 300


async def test_extra_days_are_given_once_and_not_with_every_renewal(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link(), recurring=True)
    await promo(world, effect="days", amount=5)
    world.telegram.say(ann, "/promo SPRING")
    await world.quiet()
    first = await world.buy(ann, plan)
    start = world.clock.now()
    assert (await world.access(ann))["until"] == start + timedelta(days=35)
    world.clock.move(days=30)
    world.telegram.renew(first)
    await world.quiet()
    assert (await world.access(ann))["until"] == start + timedelta(days=65)


async def test_free_days_work_once(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.plan(await world.link(), trial_days=7)
    for word in ("/plans",):
        world.telegram.say(ann, word)
    await world.quiet()
    world.telegram.press(ann, "Month")
    await world.quiet()
    world.telegram.press(ann, "Try it free")
    await world.quiet()
    assert "will not be charged" in " ".join(world.telegram.texts(ann))
    await world.enter(ann)
    world.telegram.press(ann, "Try it free")
    await world.quiet()
    assert await world.value("select count(*) from ledger") == 1
    await world.later(days=7, minutes=1)
    assert not world.telegram.is_in(CHANNEL, ann), "free days have no grace days"


async def test_paying_during_the_free_days_keeps_them(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link(), trial_days=7)
    start = world.clock.now()
    world.telegram.say(ann, "/plans")
    await world.quiet()
    world.telegram.press(ann, "Month")
    await world.quiet()
    world.telegram.press(ann, "Try it free")
    await world.quiet()
    await world.buy(ann, plan)
    assert (await world.access(ann))["until"] == start + timedelta(days=37)
