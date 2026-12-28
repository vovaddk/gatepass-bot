"""Every page of the panel, with a whole business behind it and with none."""

import re

import pytest

from gatepass.demo import seed
from tests.panel import Visitor, manager, owner
from tests.world import World

PAGES = [
    "/", "/people", "/people?show=active", "/people?show=ending", "/people?show=grace",
    "/people?show=ended", "/people?q=kov", "/support", "/payments", "/payments?kind=refund",
    "/plans", "/plans/new", "/codes", "/chats", "/removals", "/journal", "/journal?by=people",
    "/journal?by=bot", "/terms", "/team",
]  # fmt: skip


async def test_an_empty_panel_opens_everywhere(world: World) -> None:
    visitor = await owner(world)
    for lang in ("en", "uk"):
        await visitor.http.post("/look", data={"lang": lang, "back": "/"})
        for path in PAGES:
            page = await visitor.see(path)
            assert f'<html lang="{lang}"' in page
    assert "Three steps" not in page


async def test_the_demo_fills_every_page(world: World) -> None:
    await seed(world.pool, world.telegram, world.tools.voice, world.clock.now())
    visitor = await owner(world)
    helper = await manager(world)
    links: set[str] = set()
    for who in (visitor, helper):
        for path in PAGES:
            links |= set(re.findall(r'href="(/[^"#]*)"', await who.see(path)))
    inner = {link for link in links if re.match(r"/(people|plans)/-?\d", link)}
    assert len(inner) > 40
    for path in links:
        await visitor.see(path.replace("&amp;", "&"))
    # The four plans, the crowd, the unmatched payment and the two questions are all there.
    overview = await visitor.see("/")
    assert "Removals wait for your answer" in overview
    assert "A payment without an order" in overview
    assert overview.count("<tr>") > 20
    assert "Remove 27 people" in await visitor.see("/removals")
    assert "Remove 27 people" not in await helper.see("/removals")


async def test_the_demo_agrees_with_the_bot(world: World) -> None:
    """The bot finds nothing to correct in the made-up history."""
    await seed(world.pool, world.telegram, world.tools.voice, world.clock.now())
    before = await world.pool.fetch("select * from access order by person_id, plan_id")
    entries = await world.value("select count(*) from ledger")
    inside = {k: dict(room.members) for k, room in world.telegram.chats.items()}
    await world.later(minutes=1)
    assert await world.value("select count(*) from ledger") == entries
    assert await world.pool.fetch("select * from access order by person_id, plan_id") == before
    assert {k: dict(room.members) for k, room in world.telegram.chats.items()} == inside
    check = await world.row(
        "select * from chat_checks k join chats c on c.id = k.chat_id"
        " where c.title = 'Slow Kitchen' and k.state = 'done' order by k.id desc limit 1"
    )
    assert check["unnamed"] == 9
    assert check["lapsed_in"] == 0
    assert check["entitled_out"] == 0


@pytest.mark.parametrize("path", ["/people/99", "/plans/99", "/nowhere", "/people/abc",
                                  "/people/99999999999999999999", "/plans/9223372036854775807",
                                  "/people/%00", "/static/../web.py"])  # fmt: skip
async def test_what_is_not_there(world: World, path: str) -> None:
    visitor = await owner(world)
    assert "There is no such page" in await visitor.see(path, 404)


@pytest.mark.parametrize("query", ["page=0", "page=-1", "page=99999", "page=x", "q=%25", "q=_",
                                   "q=%00", "show=nothing", "q=" + "x" * 500, "ok=<b>",
                                   "ok=x"])  # fmt: skip
async def test_odd_addresses(world: World, query: str) -> None:
    visitor = await owner(world)
    for path in ("/people", "/payments", "/journal", "/removals"):
        assert "<b>&" not in await visitor.see(f"{path}?{query}")


async def test_names_cannot_bring_markup_in(world: World) -> None:
    visitor = await owner(world)
    ann = world.telegram.person(1, "<script>alert(1)</script>")
    chat = await world.link(title="<img src=x>")
    plan = await world.plan(chat, name_en="<i>Month</i>")
    await world.pool.execute(
        "insert into people (id, name, locale, created_at) values ($1, $2, 'en', $3)",
        ann, "<script>alert(1)</script>", world.clock.now(),
    )  # fmt: skip
    await visitor.do(
        f"/people/{ann}/grant", "granted", plan=plan, length="days", days=5, note="<u>why</u>"
    )
    for path in ("/", "/people", f"/people/{ann}", "/journal", "/plans", "/chats", "/payments"):
        page = await visitor.see(path)
        assert not re.search(r"<(script|img|i|u)\b", page), path


async def test_every_answer_carries_the_safety_headers(world: World) -> None:
    visitor = await owner(world)
    stranger = Visitor(world)
    for answer in (
        await visitor.http.get("/"), await visitor.http.get("/nowhere"),
        await stranger.http.get("/"), await stranger.http.get("/login"),
        await stranger.http.get("/static/panel.css"), await stranger.http.post("/nowhere"),
    ):  # fmt: skip
        policy = answer.headers["content-security-policy"]
        assert "default-src 'none'" in policy
        assert "script" not in policy
        assert answer.headers["x-content-type-options"] == "nosniff"
    assert (await visitor.http.get("/people")).headers["cache-control"] == "no-store"
    for path in PAGES:
        page = await visitor.see(path)
        assert "<script" not in page
        assert not re.search(r"\s(style|on\w+)=", page), path
