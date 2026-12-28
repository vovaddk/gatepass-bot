"""What an independent review of this code found. Each test failed before the fix."""

import asyncio
from typing import Any

import pytest

from gatepass import manual
from gatepass.access import lock_person, recompute, record
from gatepass.chats import unlink
from gatepass.payments import ask_for_refund
from gatepass.reconcile import start_check
from gatepass.settle import decide_batch
from gatepass.timers import prune
from tests.db.test_removals import crowd, inside
from tests.panel import Visitor
from tests.world import CHANNEL, GROUP, OWNER, World, blocked_on_a_lock


async def until_failed(world: World, kind: str) -> None:
    for _ in range(400):
        await world.work()
        state = await world.value(
            "select state from outbox where kind = $1 order by id desc limit 1", kind
        )
        if state == "failed":
            break
        world.clock.move(seconds=20)
    else:
        raise AssertionError(f"{kind} never gave up")
    world.telegram.faults.clear()


# --- updates ---------------------------------------------------------------------------------


async def test_the_timers_start_although_somebody_writes_all_the_time(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    stop = asyncio.Event()
    polling = asyncio.create_task(world.inbox.run_polling(stop))

    async def chatter() -> None:
        while True:
            world.telegram.say(ann, "hi")
            await asyncio.sleep(0.02)

    talking = asyncio.create_task(chatter())
    async with asyncio.timeout(5):
        await world.inbox.caught_up.wait()
    stop.set()
    talking.cancel()
    polling.cancel()
    await asyncio.gather(talking, polling, return_exceptions=True)


async def test_the_timers_wait_until_the_backlog_is_handled(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    for _ in range(130):
        world.telegram.say(ann, "/start")
    await world.inbox.poll_once(0)
    assert not world.inbox.caught_up.is_set(), "a full page means that there is more"
    await world.inbox.poll_once(0)
    waiting = asyncio.create_task(world.inbox.wait_for_backlog())
    for _ in range(129):
        await world.inbox.handle_one()
    await asyncio.sleep(0.3)
    assert not waiting.done()
    await world.inbox.handle_one()
    async with asyncio.timeout(5):
        await waiting


async def test_an_update_postgresql_cannot_keep(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    world.telegram.push(
        "callback_query",
        {"id": "1", "from": world.telegram.users[ann], "chat_instance": "1", "data": "a\x00b"},
    )
    world.telegram.say(ann, "/start")
    await world.quiet()
    assert await world.value("select count(*) from inbox where state = 'done'") == 2


async def test_strangers_in_a_group_are_not_written_down(world: World) -> None:
    await world.link(GROUP, "Table", "supergroup")
    stranger = world.telegram.person(77, "Stranger")
    message: dict[str, Any] = {
        "message_id": 1, "date": 1, "text": "hello", "from": world.telegram.users[stranger],
    }  # fmt: skip
    for chat in (GROUP, -100999):
        world.telegram.push(
            "message", message | {"chat": {"id": chat, "type": "supergroup", "title": "Any"}}
        )
    await world.quiet()
    assert await world.value("select count(*) from people where id = 77") == 0
    assert await world.value("select count(*) from inbox where kind = 'message'") == 0


async def test_a_new_kind_of_star_transaction(world: World) -> None:
    """It must not hide the payments beside it, nor stop the removals."""
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    world.telegram.transactions.append(
        {"id": "x", "amount": 5, "date": 1, "source": {"type": "from_the_future"}}
    )
    await world.later(days=34)
    assert not world.telegram.is_in(CHANNEL, ann)


# --- removals --------------------------------------------------------------------------------


async def test_added_by_hand_while_the_owner_was_thinking(world: World) -> None:
    people = await crowd(world, 3, limit=2)
    await world.later(days=31)
    await world.later(minutes=1)
    ann = people[0]
    # Telegram reports the leaving late: the question already has Ann in it.
    batch = await world.row("select batch_id, max(id) as seen from removals group by 1")
    world.telegram.leave(CHANNEL, ann)
    world.telegram.add_by_hand(CHANNEL, ann, OWNER)
    async with world.pool.acquire() as conn, conn.transaction():
        await decide_batch(
            conn, world.clock.now(), batch["batch_id"], approve=True, seen_up_to=batch["seen"],
            actor="panel:olena",
        )  # fmt: skip
    await world.quiet()
    assert world.telegram.is_in(CHANNEL, ann)
    assert inside(world, people) == 1


async def test_whoever_leaves_is_no_longer_in_the_question(world: World) -> None:
    people = await crowd(world, 3, limit=2)
    await world.later(days=31)
    await world.later(minutes=1)
    world.telegram.leave(CHANNEL, people[0])
    await world.quiet()
    assert await world.value("select count(*) from removals where state = 'held'") == 2


async def test_added_by_hand_while_the_chat_was_unlinked(world: World) -> None:
    chat = await world.link()
    plan = await world.plan(chat, grace_days=0)
    ann, bob = world.telegram.person(1, "Ann"), world.telegram.person(2, "Bob")
    await world.member(ann, plan)
    await world.member(bob, plan)
    async with world.pool.acquire() as conn, conn.transaction():
        await unlink(conn, world.clock.now(), chat, actor="panel:olena")
    world.clock.move(hours=1)
    world.telegram.leave(CHANNEL, ann)
    world.telegram.add_by_hand(CHANNEL, ann, OWNER)
    await world.quiet()
    world.telegram.remove_bot(CHANNEL, OWNER)
    world.telegram.add_bot(CHANNEL, OWNER)
    await world.quiet()
    await world.later(days=31)
    await world.later(hours=2)
    # The bot cannot tell Ann from Bob, so it asks about both.
    assert world.telegram.is_in(CHANNEL, ann)
    assert world.telegram.is_in(CHANNEL, bob)
    assert await world.attention() == ["removals_held"]
    assert "added by hand" in world.telegram.texts(OWNER)[-1]
    # Bob pays and comes in anew, and from now on the bot knows him again.
    world.telegram.leave(CHANNEL, bob)
    await world.quiet()
    await world.member(bob, plan)
    world.telegram.press(OWNER, "Keep them")
    await world.quiet()
    await world.later(days=31)
    await world.later(hours=2)
    assert not world.telegram.is_in(CHANNEL, bob)
    assert world.telegram.is_in(CHANNEL, ann)


async def test_shorter_grace_days_do_not_slip_past_the_limit(world: World) -> None:
    people = await crowd(world, 12, limit=5)
    plan = await world.row("select * from plans order by id desc limit 1")
    chat = await world.value("select id from chats")
    fields = {
        name: plan[name]
        for name in ("name_en", "name_uk", "about_en", "about_uk", "days", "recurring", "stars",
                     "trial_days", "position", "active")
    }  # fmt: skip

    async def grace(days: int) -> None:
        async with world.pool.acquire() as conn, conn.transaction():
            await manual.save_plan(
                conn, world.clock.now(), plan["id"], fields | {"grace_days": days}, {chat},
                actor="panel:olena",
            )  # fmt: skip
        await world.quiet()

    await grace(10)
    await world.later(days=31)
    assert inside(world, people) == 12
    await grace(0)
    assert inside(world, people) == 12, "nobody at all, not the first five"
    assert await world.attention() == ["removals_held"]
    # The timers move with the grace days.
    await grace(20)
    await world.later(minutes=1)
    assert await world.attention() == []
    left = await world.value("select min(due_at) from timers where state = 'waiting'")
    assert left == await world.value("select min(leave_at) from access")


async def test_an_answer_and_a_payment_do_not_wait_for_each_other(world: World) -> None:
    people = await crowd(world, 3, limit=2)
    await world.later(days=31)
    await world.later(minutes=1)
    batch = await world.row("select batch_id, max(id) as seen from removals group by 1")
    plan = await world.value("select max(id) from plans")
    now, ann = world.clock.now(), people[2]
    async with world.pool.acquire() as paying, world.pool.acquire() as answering:
        payment, answer = paying.transaction(), answering.transaction()
        await payment.start()
        await answer.start()
        person = await lock_person(paying, ann)
        deciding = asyncio.create_task(
            decide_batch(
                answering, now, batch["batch_id"], approve=True, seen_up_to=batch["seen"],
                actor="panel:olena",
            )
        )  # fmt: skip
        await blocked_on_a_lock(world.pool)
        row = await paying.fetchrow("select * from plans where id = $1", plan)
        assert row is not None
        await manual.grant(
            paying, now, world.tools.voice, person, row, days=30, actor="panel:olena", note="x"
        )
        await payment.commit()
        await deciding
        await answer.commit()
    await world.quiet()
    assert inside(world, people) == 1
    assert world.telegram.is_in(CHANNEL, ann)


async def test_news_about_a_member_while_the_chat_is_being_unlinked(world: World) -> None:
    chat = await world.link()
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(chat))
    async with world.pool.acquire() as conn, conn.transaction():
        await conn.execute("update chats set title = title where id = $1", chat)
        world.telegram.leave(CHANNEL, ann)
        reading = asyncio.create_task(world.read())
        await blocked_on_a_lock(world.pool)
        await unlink(conn, world.clock.now(), chat, actor="panel:olena")
    await reading
    assert await world.value("select count(*) from inbox where state <> 'done'") == 0
    assert await world.value("select presence from memberships") == "unknown"


async def test_a_check_that_failed_does_not_block_the_next_one(world: World) -> None:
    chat = await world.link()
    await world.later(hours=13)
    world.telegram.fail("getChatMemberCount", "broken", times=100)
    async with world.pool.acquire() as conn, conn.transaction():
        assert await start_check(conn, world.clock.now(), chat)
    await until_failed(world, "finish_check")
    checks = "select count(*) from chat_checks"
    before = await world.value(checks)
    await world.scheduler.tick(world.clock.now())
    assert await world.value(checks) == before, "not again at once"
    await world.later(hours=13)
    assert await world.value(checks) == before + 1
    assert await world.value("select count(*) from chat_checks where state = 'running'") == 0


async def test_a_removal_that_was_queued_before_a_long_break(world: World) -> None:
    """Ann's subscription was renewed while the bot was off, and Telegram has forgotten the
    update by now. Only the book of payments knows."""
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    charge = await world.member(ann, plan)
    await world.later(days=33, minutes=-1)
    world.telegram.fail("getChatMember", "never_arrives", times=1)
    await world.later(minutes=2)
    assert await world.value("select state from removals") == "queued"

    world.telegram.renew(charge)
    world.telegram.forget_updates()
    world.clock.move(hours=30)
    world.restart()
    await world.work()  # the workers do not wait for the timers
    assert world.telegram.count("unbanChatMember") == 0
    await world.retry()
    assert world.telegram.count("unbanChatMember") == 0
    assert await world.value("select state from removals") == "dropped"
    assert (await world.access(ann))["until"] > world.clock.now()


async def test_an_answer_while_the_chat_is_being_unlinked(world: World) -> None:
    await crowd(world, 3, limit=2)
    await world.later(days=31)
    await world.later(minutes=1)
    batch = await world.row("select batch_id, max(id) as seen from removals group by 1")
    chat, now = await world.value("select id from chats"), world.clock.now()

    async def answer() -> int | None:
        async with world.pool.acquire() as conn, conn.transaction():
            return await decide_batch(
                conn, now, batch["batch_id"], approve=True, seen_up_to=batch["seen"],
                actor="panel:olena",
            )  # fmt: skip

    async with world.pool.acquire() as conn, conn.transaction():
        await conn.execute("update chats set title = title where id = $1", chat)
        answering = asyncio.create_task(answer())
        await blocked_on_a_lock(world.pool)
        await unlink(conn, now, chat, actor="panel:olena")
    assert await answering is None
    assert await world.value("select count(*) from removals where state <> 'dropped'") == 0


async def test_an_owner_who_is_a_member_answers_during_a_check(world: World) -> None:
    chat = await world.link()
    world.telegram.say(OWNER, "/start")
    await world.quiet()
    async with world.pool.acquire() as answering, answering.transaction():
        await lock_person(answering, OWNER)
        await answering.execute(
            "insert into memberships (person_id, chat_id, presence, presence_at)"
            " values ($1, $2, 'in', $3) on conflict do nothing",
            OWNER, chat, world.clock.now(),
        )  # fmt: skip
    await world.pool.execute("delete from chat_checks")
    async with world.pool.acquire() as answering, world.pool.acquire() as checking:
        locked, checked = answering.transaction(), checking.transaction()
        await locked.start()
        await lock_person(answering, OWNER)
        await checked.start()
        async with asyncio.timeout(5):
            assert await start_check(checking, world.clock.now(), chat)
        await checked.commit()
        await locked.commit()


async def test_a_change_of_a_plan_does_not_swallow_a_message(world: World) -> None:
    chat, table = await world.link(), await world.link(GROUP, "Table", "supergroup")
    plan_id = await world.plan(chat)
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, plan_id)
    world.clock.move(days=30, minutes=1)  # the bot is off
    async with world.pool.acquire() as conn, conn.transaction():
        plan = await conn.fetchrow("select * from plans where id = $1", plan_id)
        assert plan is not None
        fields = {k: v for k, v in plan.items() if k not in ("id", "created_at")}
        await manual.save_plan(
            conn, world.clock.now(), plan_id, fields, {chat, table}, actor="panel:olena"
        )
    await world.work()
    await world.later(seconds=1)
    assert "has ended" in " ".join(world.telegram.texts(ann)[-2:])


# --- money -----------------------------------------------------------------------------------


@pytest.mark.parametrize("fault", ["broken", "forbidden"])
async def test_a_refund_after_a_long_outage(world: World, fault: str) -> None:
    ann = world.telegram.person(1, "Ann")
    charge = await world.member(ann, await world.plan(await world.link()))

    async def ask() -> bool:
        async with world.pool.acquire() as conn, conn.transaction():
            await lock_person(conn, ann)
            return await ask_for_refund(
                conn, world.clock.now(), ann, charge, actor="panel:olena", reason="asked"
            )

    assert await ask()
    world.telegram.fail("refundStarPayment", fault, times=100)
    await until_failed(world, "refund")
    assert await world.value("select state from refunds") == "failed"
    assert await world.attention() == ["job_failed"]
    assert await ask()
    await world.quiet()
    assert await world.value("select state from refunds") == "done"
    assert not world.telegram.is_in(CHANNEL, ann)


async def test_free_days_do_not_block_a_renewal_that_asks_first(world: World) -> None:
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, plan)
    async with world.pool.acquire() as conn, conn.transaction():
        await record(
            conn, world.clock.now(), "grant", person_id=ann, plan_id=plan, days=20,
            source="panel", actor="panel:olena",
        )  # fmt: skip
        await recompute(conn, world.clock.now(), ann, plan)
    invoice = world.telegram.last_invoice(ann)
    again = world.telegram.check_out(ann, invoice)
    await world.quiet()
    assert not again.ok, "a second payment in the same month"
    await world.later(days=30)
    renewal = world.telegram.check_out(ann, invoice)
    await world.quiet()
    assert renewal.ok


@pytest.mark.parametrize(("ended", "days"), [("canceled", 30), ("stopped", 30), ("unheard", 40)])
async def test_the_link_of_a_subscription_that_ended(world: World, ended: str, days: int) -> None:
    """Its price and terms may be old by now, and paying would start a new subscription."""
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    first = await world.member(ann, plan)
    link = world.telegram.last_invoice(ann)
    if ended == "stopped":
        await ask_back(world, ann, first)
    else:
        world.telegram.change_subscription(first, "canceled")
    if ended == "canceled":
        await world.quiet()  # otherwise the bot is off, and Telegram drops the news after a day
    await world.later(days=days)
    state = await world.value("select state from subscriptions")
    assert state == ("active" if ended == "unheard" else ended)
    again = world.telegram.check_out(ann, link)
    await world.quiet()
    assert not again.ok
    assert "out of date" in str(again.error)


async def test_one_link_paid_on_two_devices(world: World) -> None:
    """Telegram then renews two subscriptions. The bot has to end each of them."""
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    phone = await world.check_out(ann, plan)
    laptop = world.telegram.check_out(ann, phone.invoice)
    await world.quiet()
    first, second = world.telegram.charge(phone), world.telegram.charge(laptop)
    await world.quiet()
    subscriptions = world.telegram.subscriptions
    assert subscriptions[first]["stopped_by_bot"], "one is enough"
    assert not subscriptions[second]["stopped_by_bot"]
    # Telegram names only the invoice, so this news may be about either of them.
    world.telegram.change_subscription(first, "canceled")
    await ask_back(world, ann, second)
    assert subscriptions[second]["stopped_by_bot"]


async def test_the_second_subscription_is_found_in_the_book_of_stars(world: World) -> None:
    """The news about it was lost, and the book does not say that a subscription began."""
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    phone = await world.check_out(ann, plan)
    laptop = world.telegram.check_out(ann, phone.invoice)
    await world.quiet()
    first = world.telegram.charge(phone)
    second = world.telegram.charge(laptop, tell=False)
    await world.later(minutes=31)
    subscriptions = world.telegram.subscriptions
    assert subscriptions[first]["stopped_by_bot"]
    assert not subscriptions[second]["stopped_by_bot"]
    await ask_back(world, ann, second)
    assert subscriptions[second]["stopped_by_bot"]


@pytest.mark.parametrize("refunded", [False, True])
async def test_the_book_of_stars_was_read_before_the_news(world: World, refunded: bool) -> None:
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    first = await world.member(ann, plan)
    await world.later(days=29)
    again = world.telegram.check_out(ann, world.telegram.last_invoice(ann))
    await world.quiet()
    second = world.telegram.charge(again)
    _, _, news = world.telegram.updates.pop()
    await world.later(minutes=31)
    assert await world.value("select count(*) from ledger where kind = 'payment'") == 2
    if refunded:
        await ask_back(world, ann, second)
    kind = next(key for key in news if key != "update_id")
    world.telegram.push(kind, news[kind])
    await world.quiet()
    subscriptions = world.telegram.subscriptions
    assert subscriptions[first]["stopped_by_bot"]
    assert subscriptions[second]["stopped_by_bot"] == refunded
    assert await world.value("select count(*) from ledger where kind = 'payment'") == 2


async def test_a_renewal_beside_a_second_subscription(world: World) -> None:
    """Nobody can tell which is which, so the bot asks instead of stopping the wrong one."""
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    first = await world.member(ann, plan)
    link = world.telegram.last_invoice(ann)
    await world.later(days=29, hours=12)
    again = world.telegram.check_out(ann, link)
    await world.quiet()
    second = world.telegram.charge(again, tell=False)
    await world.later(hours=12)
    world.telegram.renew(first)
    await world.quiet()
    assert await world.value("select count(*) from ledger where kind = 'payment'") == 3
    subscriptions = world.telegram.subscriptions
    assert not subscriptions[first]["stopped_by_bot"]
    assert not subscriptions[second]["stopped_by_bot"]
    assert await world.value("select first_charge_id from subscriptions") == first
    assert await world.attention() == ["two_subscriptions"]


async def test_a_stop_that_failed_is_tried_again(world: World) -> None:
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    phone = await world.check_out(ann, plan)
    laptop = world.telegram.check_out(ann, phone.invoice)
    await world.quiet()
    first = world.telegram.charge(phone)
    world.telegram.charge(laptop)
    world.telegram.fail("editUserStarSubscription", "broken", times=100)
    await world.read()
    await until_failed(world, "stop_subscription")
    assert not world.telegram.subscriptions[first]["stopped_by_bot"]
    await world.later(minutes=31)  # the book of stars shows both payments once more
    assert world.telegram.subscriptions[first]["stopped_by_bot"]


async def ask_back(world: World, person: int, charge: str) -> None:
    async with world.pool.acquire() as conn, conn.transaction():
        await lock_person(conn, person)
        assert await ask_for_refund(
            conn, world.clock.now(), person, charge, actor="owner", reason="asked"
        )
    await world.quiet()


async def test_one_code_and_two_open_invoices(world: World) -> None:
    plan = await world.plan(await world.link())
    await world.pool.execute(
        "insert into promos (code, effect, amount, created_at) values ('HALF', 'percent', 50, $1)",
        world.clock.now(),
    )
    ann = world.telegram.person(1, "Ann")
    world.telegram.say(ann, "/promo HALF")
    await world.quiet()
    first, second = await world.order(ann, plan), await world.order(ann, plan)
    one = world.telegram.check_out(ann, first)
    two = world.telegram.check_out(ann, second)
    await world.quiet()
    assert (one.ok, two.ok) == (True, False)
    assert "another open invoice" in str(two.error)
    # The first invoice was given up. The code belongs to nobody after a while.
    world.clock.move(minutes=16)
    three = world.telegram.check_out(ann, second)
    await world.quiet()
    assert three.ok


async def test_a_refund_that_is_heard_of_before_its_payment(world: World) -> None:
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    charge = world.telegram.charge(await world.check_out(ann, plan))
    _, _, payment = world.telegram.updates.pop()
    world.telegram.give_back(charge)
    await world.read()
    kind = next(key for key in payment if key != "update_id")
    world.telegram.push(kind, payment[kind])
    await world.quiet()
    assert (await world.access(ann))["until"] is None
    assert await world.value("select state from subscriptions") == "stopped"
    assert world.telegram.count("editUserStarSubscription") == 1


async def test_a_refund_without_its_payment_does_not_stop_the_cleaning(world: World) -> None:
    plan = await world.plan(await world.link())
    ann = world.telegram.person(1, "Ann")
    charge = world.telegram.charge(await world.check_out(ann, plan))
    world.telegram.updates.pop()
    world.telegram.give_back(charge)
    world.telegram.transactions.clear()
    await world.quiet()
    assert await world.value("select count(*) from orders where state = 'open'") == 1
    world.clock.move(days=31)
    async with world.pool.acquire() as conn:
        await prune(conn, world.clock.now())


# --- the panel and the questions -------------------------------------------------------------


async def test_one_person_cannot_bury_all_the_other_questions(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    for n in range(8):
        world.telegram.say(ann, f"/paysupport Where is my money {n}?")
    await world.quiet()
    assert await world.value("select count(*) from support") == 5
    assert "still waiting" in world.telegram.texts(ann)[-1]


async def test_a_form_that_hides_its_size(world: World) -> None:
    visitor = Visitor(world)
    answer = await visitor.http.post(
        "/login",
        content=b"login=a&password=b",
        headers={
            "content-type": "application/x-www-form-urlencoded", "content-length": "18",
            "transfer-encoding": "chunked", "sec-fetch-site": "same-origin",
        },
    )  # fmt: skip
    assert answer.status_code == 413


async def test_a_worker_that_lost_its_job_reports_nothing(world: World) -> None:
    """The slow one gives up after another worker has taken the job over."""
    from gatepass.outbox import claim

    ann = world.telegram.person(1, "Ann")
    charge = await world.member(ann, await world.plan(await world.link()))
    async with world.pool.acquire() as conn, conn.transaction():
        await lock_person(conn, ann)
        await ask_for_refund(conn, world.clock.now(), ann, charge, actor="x", reason="asked")
    slow = await claim(world.pool, world.clock.now())
    world.clock.move(seconds=91)
    assert await claim(world.pool, world.clock.now())
    assert slow
    await world.worker._give_up(slow, "too slow")
    assert await world.value("select state from refunds") == "asked"
    assert await world.attention() == []
