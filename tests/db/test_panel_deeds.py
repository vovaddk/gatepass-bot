"""What the panel changes, followed all the way into the chat."""

import asyncio
from typing import Any

import pytest

from tests.panel import Visitor, manager, owner
from tests.world import CHANNEL, GROUP, World, reached

WHY = "Because I said so"


async def stay(world: World, name: str = "Ann", person: int = 1) -> int:
    """Somebody who has only said hello."""
    world.telegram.person(person, name)
    world.telegram.say(person, "/start")
    await world.quiet()
    return person


async def last_deed(world: World) -> tuple[str, str]:
    row = await world.row("select actor, action from journal order by id desc limit 1")
    return row["actor"], row["action"]


async def test_giving_access(world: World) -> None:
    visitor = await manager(world)
    plan = await world.plan(await world.link())
    ann = await stay(world)
    await visitor.do(f"/people/{ann}/grant", "granted", plan=plan, length="days", days=10, note=WHY)
    await world.quiet()
    await world.enter(ann)
    assert world.telegram.is_in(CHANNEL, ann)
    entry = await world.row("select * from ledger")
    assert (entry["kind"], entry["days"], entry["actor"], entry["note"]) == (
        "grant", 10, "panel:marko", WHY,
    )  # fmt: skip
    page = await visitor.see(f"/people/{ann}")
    assert WHY in page
    assert "b-grant" in page
    await world.later(days=14)
    await world.later(minutes=1)
    assert not world.telegram.is_in(CHANNEL, ann)


async def test_giving_access_for_good_stops_the_subscription(world: World) -> None:
    visitor = await owner(world)
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, plan)
    await visitor.do(f"/people/{ann}/grant", "granted", plan=plan, length="forever", note=WHY)
    await world.quiet()
    assert world.telegram.count("editUserStarSubscription") == 1
    assert (await world.access(ann))["forever"]
    assert "For good" in await visitor.see("/people")


async def test_ending_access(world: World) -> None:
    visitor = await owner(world)
    plan = await world.plan(await world.link(), recurring=True)
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, plan)
    await visitor.do(f"/people/{ann}/revoke", "revoked", plan=plan, note=WHY)
    await world.quiet()
    await world.later(minutes=1)
    assert not world.telegram.is_in(CHANNEL, ann)
    assert world.telegram.count("editUserStarSubscription") == 1
    assert await world.value("select sum(stars) from ledger") == 300, "the money stays"
    await visitor.do(f"/people/{ann}/revoke", "nothing_to_revoke", plan=plan, note=WHY)
    # A new payment after that opens the door again.
    await world.buy(ann, plan)
    await world.enter(ann)
    assert world.telegram.is_in(CHANNEL, ann)


async def test_a_payment_and_the_end_of_access_at_the_same_moment(world: World) -> None:
    """The owner decided about what was there. Money that comes in the same second counts."""
    visitor = await owner(world)
    plan = await world.plan(await world.link())
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, plan)
    invoice = await world.order(ann, plan)
    checkout = world.telegram.check_out(ann, invoice)
    await world.quiet()
    async with world.pool.acquire() as conn, conn.transaction():
        await conn.execute("select from people where id = $1 for update", ann)
        ending = asyncio.create_task(visitor.send(f"/people/{ann}/revoke", plan=plan, note=WHY))
        await asyncio.sleep(0.2)
        assert not ending.done()
    assert (await ending).headers["location"].endswith("ok=revoked")
    world.telegram.charge(checkout)
    await world.quiet()
    access = await world.access(ann)
    assert not access["forever"]
    assert (access["until"] - world.clock.now()).days >= 29


async def test_a_refund(world: World) -> None:
    visitor = await owner(world)
    plan = await world.plan(await world.link())
    ann = world.telegram.person(1, "Ann")
    charge = await world.member(ann, plan)
    gate = world.telegram.hold("refundStarPayment", "before")
    await visitor.do(f"/people/{ann}/refund", "refunding", charge=charge, note=WHY)
    working = asyncio.create_task(world.work())
    await reached(gate)
    # The money is not back yet. The page says so, and a second refund is not started.
    assert "Being returned" in await visitor.see(f"/people/{ann}")
    await visitor.do(f"/people/{ann}/refund", "refund_exists", charge=charge, note=WHY)
    assert world.telegram.is_in(CHANNEL, ann)
    gate.opened.set()
    await working
    await world.quiet()
    await world.later(minutes=1)
    assert not world.telegram.is_in(CHANNEL, ann)
    assert world.telegram.count("refundStarPayment") == 1
    page = await visitor.see(f"/people/{ann}")
    assert "Returned" in page
    assert "Being returned" not in page


async def test_a_refund_of_somebody_elses_payment(world: World) -> None:
    visitor = await owner(world)
    plan = await world.plan(await world.link())
    ann = world.telegram.person(1, "Ann")
    charge = await world.member(ann, plan)
    bob = await stay(world, "Bob", 2)
    await visitor.do(f"/people/{bob}/refund", "refund_exists", charge=charge, note=WHY)
    await world.quiet()
    assert world.telegram.count("refundStarPayment") == 0


async def test_never_remove_this_person(world: World) -> None:
    visitor = await owner(world)
    chat = await world.link()
    plan = await world.plan(chat, grace_days=0)
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, plan)
    path = f"/people/{ann}/chats/{chat}"
    await visitor.do(path, "saved", managed="no")
    await visitor.do(path, "nothing_changed", managed="no")
    await world.later(days=31)
    await world.later(minutes=1)
    assert world.telegram.is_in(CHANNEL, ann)
    await visitor.enter()
    await visitor.do(path, "saved", managed="yes")
    await world.quiet()
    await world.later(minutes=1)
    assert not world.telegram.is_in(CHANNEL, ann)


# --- plans -------------------------------------------------------------------------------------


def plan_form(*chats: int, **more: Any) -> dict[str, Any]:
    return {
        "name_en": "Month", "name_uk": "Місяць", "about_en": "Everything", "about_uk": "Усе",
        "period": "month", "stars": "300", "trial_days": "0", "grace_days": "3",
        "position": "0", "active": "on", "chats": [str(c) for c in chats],
    } | more  # fmt: skip


async def test_a_new_plan_is_on_sale_at_once(world: World) -> None:
    visitor = await owner(world)
    chat = await world.link()
    await visitor.do("/plans/new", "plan_saved", **plan_form(chat, recurring="on", stars="500"))
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.value("select id from plans"))
    assert await last_deed(world) == ("bot", "member.let_in")


@pytest.mark.parametrize(
    ("change", "field"),
    [({"name_en": " "}, "name_en"), ({"name_uk": "x" * 33}, "name_uk"), ({"stars": "0"}, "stars"),
     ({"stars": "1e3"}, "stars"), ({"stars": "١٢"}, "stars"), ({"stars": "-5"}, "stars"),
     ({"stars": "99999999999"}, "stars"), ({"period": "week"}, "period"),
     ({"period": "days", "days": ""}, "days"), ({"recurring": "on", "period": "year"}, "recurring"),
     ({"recurring": "on", "stars": "10001"}, "stars"),
     ({"recurring": "on", "grace_days": "0"}, "grace_days"), ({"trial_days": "91"}, "trial_days"),
     ({"chats": []}, "chats"), ({"chats": ["999"]}, "chats"), ({"chats": ["x"]}, "chats")],
)  # fmt: skip
async def test_a_plan_that_cannot_be(world: World, change: dict[str, Any], field: str) -> None:
    visitor = await owner(world)
    answer = await visitor.send("/plans/new", **(plan_form(await world.link()) | change))
    assert answer.status_code == 422
    assert f'id="{field}-wrong"' in answer.text
    assert await world.value("select count(*) from plans") == 0


async def test_a_plan_opens_one_more_chat(world: World) -> None:
    """People who have already paid get the new chat too, and lose the old one."""
    visitor = await owner(world)
    first, second = await world.link(), await world.link(GROUP, "Table", "supergroup")
    plan = await world.plan(first)
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, plan)
    await visitor.do(f"/plans/{plan}", "plan_saved", **plan_form(second))
    await world.quiet()
    await world.later(minutes=1)
    assert not world.telegram.is_in(CHANNEL, ann)
    await world.enter(ann, "Table")
    assert world.telegram.is_in(GROUP, ann)
    assert await world.value("select count(*) from ledger") == 1


async def test_a_mistake_in_a_plan_does_not_empty_the_chat(world: World) -> None:
    """The owner unticks the chat by mistake while thirty people are inside."""
    visitor = await owner(world)
    chat = await world.link()
    plan = await world.plan(chat)
    now = world.clock.now()
    people = range(100, 130)
    for person in people:
        world.telegram.person(person, f"Guest {person}")
        world.telegram.chats[CHANNEL].members[person] = "member"
        await world.pool.execute(
            "insert into people (id, name, created_at) values ($1, 'Guest', $2)", person, now
        )
        await world.pool.execute(
            "insert into ledger (kind, person_id, plan_id, days, happened_at, recorded_at, source,"
            " actor) values ('grant', $1, $2, 30, $3, $3, 'panel', 'panel:olena')",
            person, plan, now,
        )  # fmt: skip
        await world.pool.execute(
            "insert into access (person_id, plan_id, forever, until, leave_at, basis, updated_at)"
            " values ($1, $2, false, $3::timestamptz + interval '30 days', $3::timestamptz"
            " + interval '33 days', 'grant', $3)",
            person, plan, now,
        )  # fmt: skip
        await world.pool.execute(
            "insert into memberships (person_id, chat_id, presence, presence_at, managed)"
            " values ($1, $2, 'in', $3, true)",
            person, chat, now,
        )  # fmt: skip
    await visitor.do(f"/plans/{plan}", "plan_saved", **plan_form(active=""))
    await world.quiet()
    await world.later(minutes=1)
    assert all(world.telegram.is_in(CHANNEL, person) for person in people)
    assert await world.attention() == ["removals_held"]
    assert "Remove 30 people" in await visitor.see("/removals")

    # The plan is put right, and there is nothing left to ask about.
    await visitor.do(f"/plans/{plan}", "plan_saved", **plan_form(chat))
    await world.quiet()
    await world.later(minutes=1)
    assert all(world.telegram.is_in(CHANNEL, person) for person in people)
    assert await world.attention() == []


async def test_deciding_about_a_crowd_in_the_panel(world: World) -> None:
    from tests.db.test_removals import crowd, inside

    visitor = await owner(world)
    people = await crowd(world, 12, limit=5)
    await world.later(days=31)
    await world.later(minutes=1)
    await visitor.enter()
    forms = await visitor.forms("/removals")
    (path, fields), *_ = [(k, v) for k, v in forms.items() if k.startswith("/removals/")]
    seen = fields["seen_up_to"]
    await visitor.do(path, "removing", answer="remove", seen_up_to=seen)
    await visitor.do(path, "answered_before", answer="keep", seen_up_to=seen)
    await world.quiet()
    assert inside(world, people) == 0


# --- codes, terms, questions, money without an order -------------------------------------------


async def test_codes(world: World) -> None:
    visitor = await owner(world)
    plan = await world.plan(await world.link())
    monthly = await world.plan(recurring=True)
    good = {"code": "spring-20", "plan": plan, "effect": "percent", "amount": 20,
            "max_uses": "", "valid_until": "2027-02-01"}  # fmt: skip
    await visitor.do("/codes", "code_added", **good)
    for bad, field in (
        ({}, "code"), ({"code": "a b"}, "code"), ({"code": "NEW", "amount": 100}, "amount"),
        ({"code": "NEW", "plan": monthly}, "plan"), ({"code": "NEW", "plan": 999}, "plan"),
        ({"code": "NEW", "valid_until": "2026-01-01"}, "valid_until"),
        ({"code": "NEW", "valid_until": "soon"}, "valid_until"),
        ({"code": "NEW", "valid_until": "9999-12-31"}, "valid_until"),
        ({"code": "NEW", "max_uses": "0"}, "max_uses"),
    ):  # fmt: skip
        answer = await visitor.send("/codes", **(good | bad))
        assert (answer.status_code, f'id="{field}-wrong"' in answer.text) == (422, True), bad
    code = await world.value("select id from promos")
    assert "SPRING-20" in await visitor.see("/codes")
    await visitor.do(f"/codes/{code}", "saved", active="no")
    await visitor.do(f"/codes/{code}", "nothing_changed", active="no")


async def test_a_question_and_its_answer(world: World) -> None:
    visitor = await manager(world)
    ann = await stay(world)
    world.telegram.say(ann, "/paysupport")
    await world.quiet()
    world.telegram.say(ann, "Where is <b>my</b> money?")
    await world.quiet()
    page = await visitor.see("/support")
    assert "&lt;b&gt;my&lt;/b&gt;" in page
    question = await world.value("select id from support")
    empty = await visitor.send(f"/support/{question}", answer="  ")
    assert empty.status_code == 422
    await visitor.do(f"/support/{question}", "answered", answer="On its way & safe <3")
    await visitor.do(f"/support/{question}", "answered_before", answer="Again")
    await world.quiet()
    assert "On its way &amp; safe &lt;3" in world.telegram.texts(ann)[-1]
    assert await world.attention() == []


async def test_money_without_an_order(world: World) -> None:
    visitor = await owner(world)
    plan = await world.plan(await world.link())
    ann = await stay(world)
    now = world.clock.now().replace(microsecond=0)
    matter = await world.value(
        "insert into attention (key, kind, details, created_at) values ('payment:c1',"
        " 'unmatched_payment', $1, $2) returning id",
        {"person_id": ann, "charge_id": "c1", "stars": 300, "payload": "?",
         "happened_at": now.isoformat()},
        now,
    )  # fmt: skip
    path = f"/payments/unmatched/{matter}"
    assert (await visitor.send(path, plan=999)).status_code == 422
    assert (await visitor.send(f"/attention/{matter}/close")).status_code in (303, 404)
    await world.pool.execute("update attention set resolved_at = null, resolved_by = null")
    await visitor.do(path, "assigned", plan=plan)
    assert (await visitor.send(path, plan=plan)).status_code == 404
    await world.quiet()
    await world.enter(ann)
    assert world.telegram.is_in(CHANNEL, ann)
    assert await world.value("select count(*) from ledger") == 1


async def test_reading_a_failed_update_again(world: World) -> None:
    visitor = await owner(world)
    seq = await world.value(
        "insert into inbox (update_id, kind, body, received_at, next_try_at, state, attempts,"
        " error) values (1, 'message', $1, $2, $2, 'failed', 5, 'boom') returning seq",
        {"update_id": 1, "message": {
            "message_id": 1, "date": 1, "text": "/start",
            "chat": {"id": 1, "type": "private", "first_name": "Ann"},
            "from": {"id": 1, "is_bot": False, "first_name": "Ann"},
        }}, world.clock.now(),
    )  # fmt: skip
    matter = await world.value(
        "insert into attention (key, kind, details, created_at) values ('update:1',"
        " 'update_failed', $1, $2) returning id",
        {"seq": seq, "error": "boom"}, world.clock.now(),
    )  # fmt: skip
    assert "boom" in await visitor.see("/")
    await visitor.do(f"/attention/{matter}/retry", "retried")
    await world.quiet()
    assert await world.value("select state from inbox where seq = $1", seq) == "done"
    assert (await visitor.send(f"/attention/{matter}/retry")).status_code == 404


async def test_chats(world: World) -> None:
    visitor = await owner(world)
    chat = await world.link()
    plan = await world.plan(chat)
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, plan)
    stranger = world.telegram.person(2, "Stranger")
    world.telegram.chats[CHANNEL].members[stranger] = "member"
    await world.pool.execute("delete from chat_checks")
    await visitor.do(f"/chats/{chat}/check", "checking")
    await visitor.do(f"/chats/{chat}/check", "nothing_changed")
    await world.quiet()
    page = await visitor.see("/chats")
    assert "Inside, but unknown to the bot</dt><dd>1<" in page
    await visitor.do(f"/chats/{chat}/limit", "saved", limit=7)
    assert (await visitor.send(f"/chats/{chat}/limit", limit="0")).status_code == 422
    assert (await visitor.send("/chats/999/limit", limit="5")).status_code == 404
    assert await world.value("select removal_limit from chats") == 7
    await visitor.do(f"/chats/{chat}/unlink", "unlinked")
    await visitor.do(f"/chats/{chat}/unlink", "nothing_changed")
    await world.quiet()
    await world.later(days=60)
    assert world.telegram.is_in(CHANNEL, ann), "nobody is removed from a chat that is unlinked"


async def test_what_is_not_there_cannot_be_changed(world: World) -> None:
    visitor: Visitor = await owner(world)
    plan = await world.plan()
    for path, fields in (
        ("/people/999/grant", {"plan": plan, "length": "forever", "note": WHY}),
        ("/people/999/revoke", {"plan": plan, "note": WHY}),
        ("/people/999/refund", {"charge": "x", "note": WHY}),
        ("/people/999/chats/1", {"managed": "no"}),
        ("/plans/999", plan_form(active="")),
        ("/attention/999/close", {}),
        ("/payments/unmatched/999", {"plan": plan}),
    ):
        assert (await visitor.send(path, **fields)).status_code == 404, path
    assert await world.value("select count(*) from ledger") == 0
