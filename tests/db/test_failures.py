"""Lost replies, floods, crashes and restarts, everywhere along the way."""

from datetime import timedelta

import pytest

from gatepass.outbox import LEASE, claim
from tests.world import CHANNEL, START, World

ON_THE_WAY = [
    "getUpdates", "sendMessage", "editMessageText", "answerCallbackQuery", "sendInvoice",
    "answerPreCheckoutQuery", "createChatInviteLink", "approveChatJoinRequest",
    "getStarTransactions", "getChatMember", "unbanChatMember",
]  # fmt: skip


async def patient(world: World, times: int = 2) -> None:
    for _ in range(times):
        await world.quiet()
        world.clock.move(seconds=5)
    await world.quiet()


@pytest.mark.parametrize("trouble", ["lose_reply", "never_arrives", "flood", "broken"])
@pytest.mark.parametrize("method", ON_THE_WAY)
async def test_one_failure_changes_nothing_in_the_end(
    world: World, method: str, trouble: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = world.inbox.poll_once

    async def stubborn(wait: int = 0) -> int:
        try:
            return await read(wait)
        except Exception:
            return await read(wait)

    monkeypatch.setattr(world.inbox, "poll_once", stubborn)
    telegram = world.telegram
    ann = telegram.person(1, "Ann")
    await world.plan(await world.link())
    telegram.fail(method, trouble)

    telegram.say(ann, "/plans")
    await patient(world)
    telegram.press(ann, "Month")
    await patient(world)
    telegram.press(ann, "Pay")
    await patient(world)
    checkout = telegram.check_out(ann, telegram.last_invoice(ann))
    await patient(world)
    telegram.charge(checkout)
    await patient(world)
    url = telegram.press(ann, "Join")
    assert url
    telegram.open_link(ann, url)
    await patient(world)
    assert telegram.is_in(CHANNEL, ann)
    assert await world.value("select count(*) from ledger") == 1

    await world.later(days=33, minutes=1)
    for _ in range(4):
        await world.later(seconds=10)
    assert not telegram.is_in(CHANNEL, ann)
    assert telegram.chats[CHANNEL].members[ann] == "left"
    assert not any(fault.times for fault in telegram.faults), "the failure really happened"
    assert await world.value("select count(*) from removals where state = 'done'") == 1
    assert await world.attention() == []


async def test_every_timer_survives_a_restart(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    for step in ({"days": 27, "minutes": 1}, {"days": 2}, {"days": 1}, {"days": 3}):
        world.restart()
        await world.later(**step)
    texts = " ".join(world.telegram.texts(ann))
    for part in ("Renew now", "Less than a day", "Your place is kept", "has removed you"):
        assert texts.count(part) == 1, part
    assert not world.telegram.is_in(CHANNEL, ann)


async def test_after_a_long_sleep_only_the_newest_reminder_is_sent(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    before = len(world.telegram.texts(ann))
    world.restart()
    await world.later(days=31)
    new = world.telegram.texts(ann)[before:]
    assert len(new) == 1
    assert "Your place is kept" in new[0]


async def test_a_crash_after_storing_an_update(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    world.telegram.charge(await world.check_out(ann, plan))
    assert await world.inbox.poll_once(0) > 0  # stored, not handled, not confirmed
    world.restart()
    await world.quiet()
    assert (await world.access(ann))["until"] == START + timedelta(days=30)
    assert await world.value("select count(*) from ledger") == 1


async def test_a_worker_that_died_with_a_job(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.plan(await world.link())
    world.telegram.say(ann, "/help")
    await world.read()
    job = await claim(world.pool, world.clock.now())
    assert job is not None  # and the process ends here
    await world.work()
    assert world.telegram.texts(ann) == []
    world.clock.move(seconds=LEASE.total_seconds() + 1)
    await world.work()
    assert len(world.telegram.texts(ann)) == 1


async def test_a_worker_that_was_only_slow_changes_nothing(world: World) -> None:
    """Its job was given to another worker, so its late result is thrown away."""
    from gatepass.worker import ClaimLostError, Work

    ann = world.telegram.person(1, "Ann")
    await world.buy(ann, await world.plan(await world.link()))
    world.telegram.open_link(ann, str(world.telegram.press(ann, "Join")))
    await world.read()
    slow = await claim(world.pool, world.clock.now())
    assert slow is not None
    world.clock.move(seconds=LEASE.total_seconds() + 1)
    fast = await claim(world.pool, world.clock.now())
    assert fast is not None
    assert fast.id == slow.id
    with pytest.raises(ClaimLostError):
        async with Work(world.tools, slow).step():
            pass


async def test_an_update_nobody_understands_does_not_block_the_next(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.plan(await world.link())
    world.telegram.push("message", {"broken": True})
    world.telegram.say(ann, "/help")
    await world.quiet()
    assert len(world.telegram.texts(ann)) == 1
    for _ in range(8):
        await world.retry()
    assert await world.value("select state from inbox where state <> 'done'") == "failed"
    assert await world.attention() == ["update_failed"]


async def test_an_old_update_number_can_come_back(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.plan(await world.link())
    world.telegram.say(ann, "/help")
    await world.quiet()
    await world.later(days=8)
    world.telegram._update_id -= 1
    world.telegram.say(ann, "/help")
    await world.quiet()
    assert len(world.telegram.texts(ann)) == 2


async def test_a_person_who_blocked_the_bot(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    world.telegram.blocked.add(ann)
    await world.later(days=40)
    assert not world.telegram.is_in(CHANNEL, ann), "access ends with or without messages"
    assert await world.value("select blocked_at is not null from people where id = 1")
    assert await world.attention() == []


async def test_the_token_never_reaches_the_database(world: World) -> None:
    await world.link()
    world.tools.bot.session.api = type(world.tools.bot.session.api).from_base(  # type: ignore[misc]
        "http://127.0.0.1:9"
    )
    async with world.pool.acquire() as conn:
        await world.tools.voice.tell_owners(conn, world.clock.now(), "owner.linked", chat="x")
    await world.work()
    error = await world.value("select error from outbox where state = 'waiting'")
    assert error
    assert "stand-in-token" not in error
