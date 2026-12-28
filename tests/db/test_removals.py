"""Nobody may be removed by mistake, and never a crowd at once."""

import asyncio

import pytest

from gatepass.access import recompute, record
from gatepass.settle import decide_batch
from tests.world import CHANNEL, OWNER, World, blocked_on_a_lock


async def crowd(world: World, size: int, limit: int) -> list[int]:
    """People inside the chat with a paid plan, put there directly to keep the test short."""
    chat = await world.link()
    plan = await world.plan(chat, grace_days=0)
    await world.pool.execute("update chats set removal_limit = $1", limit)
    people = [world.telegram.person(100 + n, f"Guest {n}") for n in range(size)]
    now = world.clock.now()
    for person in people:
        world.telegram.chats[CHANNEL].members[person] = "member"
        await world.pool.execute(
            "insert into people (id, name, created_at) values ($1, $2, $3)",
            person, f"Guest {person}", now,
        )  # fmt: skip
        await world.pool.execute(
            "insert into ledger (kind, person_id, plan_id, charge_id, stars, days, happened_at,"
            " recorded_at, source, actor) values ('payment', $1, $2, $3, 300, 30, $4, $4,"
            " 'update', 'telegram')",
            person, plan, f"c{person}", now,
        )  # fmt: skip
        async with world.pool.acquire() as conn:
            await recompute(conn, now, person, plan)
        await world.pool.execute(
            "insert into memberships (person_id, chat_id, presence, presence_at, managed)"
            " values ($1, $2, 'in', $3, true)",
            person, chat, now,
        )  # fmt: skip
    return people


def inside(world: World, people: list[int]) -> int:
    return sum(world.telegram.is_in(CHANNEL, person) for person in people)


async def test_a_few_removals_need_no_question(world: World) -> None:
    people = await crowd(world, 3, limit=5)
    await world.later(days=31)
    assert inside(world, people) == 0


async def test_a_crowd_is_held_and_the_owner_is_asked(world: World) -> None:
    people = await crowd(world, 12, limit=5)
    await world.later(days=31)
    await world.later(minutes=1)
    assert inside(world, people) == 12, "not even the first five"
    question = world.telegram.texts(OWNER)[-1]
    assert "Nobody has been removed" in question
    assert "12 people" in question
    assert await world.attention() == ["removals_held"]

    # One of them pays while the owner is thinking.
    lucky = people[4]
    await world.buy(lucky, await world.value("select max(id) from plans"))
    world.telegram.press(OWNER, "Remove 12")
    await world.quiet()
    assert inside(world, people) == 1
    assert world.telegram.is_in(CHANNEL, lucky)
    assert await world.attention() == []
    assert "11 people will be removed" in world.telegram.texts(OWNER)[-1]


async def test_everyone_in_the_crowd_pays_before_the_owner_answers(world: World) -> None:
    """The question goes away, and the next single removal is not stuck behind it."""
    people = await crowd(world, 3, limit=2)
    await world.later(days=31)
    await world.later(minutes=1)
    assert await world.attention() == ["removals_held"]
    plan = await world.value("select max(id) from plans")
    for person in people:
        await world.buy(person, plan)
    await world.later(minutes=1)
    assert await world.attention() == []
    assert await world.value("select count(*) from batches where state = 'open'") == 0
    assert inside(world, people) == 3


async def test_one_more_person_while_the_owner_is_answering(world: World) -> None:
    """The answer is being written when somebody else's time ends. They must not be put
    into a question that is already closed, where nobody would ever find them."""
    people = await crowd(world, 12, limit=5)
    late = people.pop()
    plan = await world.value("select max(id) from plans")
    async with world.pool.acquire() as conn, conn.transaction():
        await record(
            conn, world.clock.now(), "grant", person_id=late, plan_id=plan, days=2,
            source="panel", actor="panel:olena",
        )  # fmt: skip
        await recompute(conn, world.clock.now(), late, plan)
    await world.later(days=31)
    await world.later(minutes=1)
    batch = await world.row(
        "select b.id, max(r.id) as seen from batches b join removals r on r.batch_id = b.id"
        " where b.state = 'open' group by b.id"
    )
    now = world.clock.move(days=2)
    await world.scheduler.tick(now)
    await world.work()  # reads the book of payments, which every removal waits for
    async with world.pool.acquire() as conn:
        answering = conn.transaction()
        await answering.start()
        await decide_batch(
            conn, now, batch["id"], approve=True, seen_up_to=batch["seen"], actor="panel:olena"
        )
        leaving = asyncio.create_task(world.scheduler.tick(now))
        await blocked_on_a_lock(world.pool)
        await answering.commit()
    await leaving
    stuck = await world.value(
        "select count(*) from removals r join batches b on b.id = r.batch_id"
        " where r.state = 'held' and b.state <> 'open'"
    )
    assert stuck == 0
    await world.quiet()
    await world.later(minutes=1)
    assert inside(world, people) == 0


async def test_the_owner_keeps_the_crowd(world: World) -> None:
    people = await crowd(world, 8, limit=5)
    await world.later(days=31)
    await world.later(minutes=1)
    world.telegram.press(OWNER, "Keep them")
    await world.quiet()
    await world.later(days=2)
    assert inside(world, people) == 8
    assert "Nobody will be removed" in world.telegram.texts(OWNER)[-1], "no new question yet"

    await world.later(days=6)
    await world.later(minutes=1)
    assert inside(world, people) == 8
    assert "Nobody has been removed" in world.telegram.texts(OWNER)[-1], "asked again"


async def test_the_answer_covers_only_the_people_who_were_shown(world: World) -> None:
    people = await crowd(world, 8, limit=5)
    late = people[-1]
    await world.pool.execute(
        "update timers set due_at = due_at + interval '1 day' where person_id = $1", late
    )
    await world.pool.execute(
        "update access set leave_at = leave_at + interval '1 day',"
        " until = until + interval '1 day' where person_id = $1",
        late,
    )
    await world.later(days=30, hours=1)
    await world.later(minutes=1)
    assert "7 people" in world.telegram.texts(OWNER)[-1]
    await world.pool.execute(
        "insert into removals (person_id, chat_id, batch_id, state, reason, created_at)"
        " select $1, chat_id, id, 'held', 'access ended', created_at from batches",
        late,
    )
    world.telegram.press(OWNER, "Remove 7")
    await world.quiet()
    assert inside(world, people) == 1
    assert world.telegram.is_in(CHANNEL, late)


async def test_only_an_owner_can_answer(world: World) -> None:
    people = await crowd(world, 8, limit=5)
    await world.later(days=31)
    await world.later(minutes=1)
    question = world.telegram.messages[OWNER][-1]
    world.telegram.messages[people[0]].append(question)
    world.telegram.press(people[0], "Remove 8")
    await world.quiet()
    assert inside(world, people) == 8
    assert await world.value("select state from batches") == "open"


async def test_a_mistake_in_a_plan_removes_nobody(world: World) -> None:
    people = await crowd(world, 10, limit=5)
    await world.pool.execute("delete from plan_chats")
    await world.later(hours=2)
    await world.later(minutes=1)
    assert inside(world, people) == 10
    assert "10 people" in world.telegram.texts(OWNER)[-1]


async def test_the_limit_counts_a_whole_day(world: World) -> None:
    people = await crowd(world, 7, limit=5)
    for step, person in enumerate(people):
        await world.pool.execute(
            "update timers set due_at = due_at + make_interval(hours => $2)"
            " where person_id = $1", person, step,
        )  # fmt: skip
        await world.pool.execute(
            "update access set leave_at = leave_at + make_interval(hours => $2)"
            " where person_id = $1", person, step,
        )  # fmt: skip
    await world.later(days=30, minutes=5)
    for _ in range(6):
        await world.later(hours=1)
    assert inside(world, people) == 2, "five in a row, and then the bot stops"


@pytest.mark.parametrize("status", ["administrator", "creator"])
async def test_administrators_stay(world: World, status: str) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    world.telegram.set_status(CHANNEL, ann, status, OWNER)
    world.telegram.forget_updates()  # the bot has not heard about the promotion
    await world.later(days=40)
    assert world.telegram.is_in(CHANNEL, ann)
    assert world.telegram.count("unbanChatMember") == 0


async def test_people_added_by_hand_stay(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    world.telegram.say(ann, "/start")
    await world.quiet()
    world.telegram.add_by_hand(CHANNEL, ann, OWNER)
    await world.quiet()
    await world.later(days=2)
    assert world.telegram.is_in(CHANNEL, ann)
    await world.buy(ann, plan)
    await world.later(days=40)
    assert world.telegram.is_in(CHANNEL, ann)


async def test_somebody_who_left_and_was_added_by_hand_stays(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    world.telegram.leave(CHANNEL, ann)
    await world.quiet()
    world.telegram.add_by_hand(CHANNEL, ann, OWNER)
    await world.quiet()
    await world.later(days=40)
    assert world.telegram.is_in(CHANNEL, ann)


async def test_without_the_right_to_remove_the_owner_is_told(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    world.telegram.add_bot(CHANNEL, OWNER, can_restrict_members=False)
    await world.quiet()
    assert await world.attention() == ["chat_rights"]
    await world.later(days=40)
    assert world.telegram.is_in(CHANNEL, ann)
    world.telegram.add_bot(CHANNEL, OWNER)
    await world.quiet()
    await world.later(hours=2)
    assert not world.telegram.is_in(CHANNEL, ann)
    assert await world.attention() == []


async def test_a_ban_by_an_administrator_is_respected(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    plan = await world.plan(await world.link())
    await world.member(ann, plan)
    world.telegram.set_status(CHANNEL, ann, "kicked", OWNER)
    await world.quiet()
    assert await world.attention() == ["banned_but_paid"]
    await world.buy(ann, plan)
    assert world.telegram.chats[CHANNEL].members[ann] == "kicked"
    await world.later(days=70)
    assert world.telegram.chats[CHANNEL].members[ann] == "kicked"
