from tests.world import CHANNEL, OWNER, World


async def test_a_stranger_cannot_link_a_chat(world: World) -> None:
    eve = world.telegram.person(66, "Eve")
    world.telegram.room(-100500, "Eve's channel")
    world.telegram.add_bot(-100500, eve)
    await world.quiet()
    assert await world.value("select count(*) from chats") == 0


async def test_a_basic_group_is_explained(world: World) -> None:
    world.telegram.room(-77, "Old group", "group")
    world.telegram.add_bot(-77, OWNER)
    await world.quiet()
    assert await world.value("select count(*) from chats") == 0
    assert "supergroup" in world.telegram.texts(OWNER)[-1]


async def test_losing_the_bot_removes_nobody(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    world.telegram.remove_bot(CHANNEL, OWNER)
    await world.quiet()
    assert await world.value("select state from chats") == "unlinked"
    await world.later(days=40)
    assert world.telegram.is_in(CHANNEL, ann)
    assert "no longer linked" in " ".join(world.telegram.texts(OWNER))


async def test_the_bot_returns_and_goes_on(world: World) -> None:
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    world.telegram.remove_bot(CHANNEL, OWNER)
    await world.quiet()
    await world.later(days=40)
    world.telegram.add_bot(CHANNEL, OWNER)
    await world.quiet()
    await world.later(hours=1)
    assert world.telegram.is_in(CHANNEL, ann), "somebody may have added her by hand meanwhile"
    await world.later(minutes=1)  # the question comes half a minute later
    world.telegram.press(OWNER, "Remove 1")
    await world.quiet()
    assert not world.telegram.is_in(CHANNEL, ann), "the time ran out while the bot was away"


async def test_a_request_through_somebody_elses_link_is_left_alone(world: World) -> None:
    ann, bob = world.telegram.person(1, "Ann"), world.telegram.person(2, "Bob")
    plan = await world.plan(await world.link())
    await world.buy(ann, plan)
    world.telegram.links["https://t.me/+admin"] = {
        "invite_link": "https://t.me/+admin", "creator": world.telegram.users[OWNER],
        "is_primary": False, "is_revoked": False, "creates_join_request": True,
        "expire_date": 2_000_000_000, "chat": CHANNEL,
    }  # fmt: skip
    world.telegram.open_link(bob, "https://t.me/+admin")
    world.telegram.open_link(ann, "https://t.me/+admin")
    await world.quiet()
    assert (CHANNEL, bob) in world.telegram.requests, "the administrators decide about Bob"
    assert world.telegram.is_in(CHANNEL, ann), "Ann has paid"
    assert await world.value("select count(*) from people where id = $1", bob) == 0


async def test_the_check_counts_and_does_not_pretend(world: World) -> None:
    ann, bob = world.telegram.person(1, "Ann"), world.telegram.person(2, "Bob")
    plan = await world.plan(await world.link())
    await world.member(ann, plan)
    await world.buy(bob, plan)  # paid, but has not come in
    for number in range(5):
        stranger = world.telegram.person(900 + number, "Stranger")
        world.telegram.chats[CHANNEL].members[stranger] = "member"
    await world.later(hours=13)
    check = await world.row("select * from chat_checks order by id desc limit 1")
    assert check["state"] == "done"
    assert check["headcount"] == 8  # Ann, five strangers, the owner and the bot
    assert check["admins"] == 2
    assert (check["entitled_in"], check["entitled_out"], check["lapsed_in"]) == (1, 1, 0)
    assert check["unnamed"] == 5
    assert await world.value("select count(*) from people where id >= 900 and id < 1000") == 0


async def test_the_check_finds_a_person_who_should_be_outside(world: World) -> None:
    """The news about a member was lost, and so was the reply to the approval."""
    ann = world.telegram.person(1, "Ann")
    await world.member(ann, await world.plan(await world.link()))
    await world.pool.execute("update memberships set presence = 'out'")
    await world.later(days=40)
    assert not world.telegram.is_in(CHANNEL, ann)
