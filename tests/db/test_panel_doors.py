"""Who may enter the panel and what they may do there, also at the worst moment."""

import asyncio
import re
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from uuid import uuid4

import pytest

from gatepass.panel import auth
from tests.panel import PASSWORD, Visitor, account, manager, owner
from tests.world import World, blocked_on_a_lock

OWNER_ONLY = [
    "/attention/1/retry", "/removals/1", "/payments/unmatched/1", "/team", "/team/1",
    "/people/1/revoke", "/people/1/refund", "/people/1/chats/1", "/plans/new", "/plans/1",
    "/codes", "/codes/1", "/chats/1/limit", "/chats/1/unlink", "/terms",
]  # fmt: skip
EVERYBODY = ["/attention/1/close", "/support/1", "/people/1/grant", "/chats/1/check", "/password"]
OUTSIDE = ["/login", "/logout", "/look"]


def posts(visitor: Visitor) -> set[str]:
    schema = visitor.app.openapi()
    return {
        re.sub(r"\{\w+\}", "1", path)
        for path, methods in schema["paths"].items()
        if "post" in methods
    }


async def test_every_action_is_on_one_of_the_lists(world: World) -> None:
    assert posts(Visitor(world)) == {*OWNER_ONLY, *EVERYBODY, *OUTSIDE}


@pytest.mark.parametrize("path", OWNER_ONLY)
async def test_a_manager_is_turned_away(world: World, path: str) -> None:
    visitor = await manager(world)
    before = await world.value("select count(*) from journal")
    answer = await visitor.send(path)
    assert answer.status_code == 403
    assert "Only an owner can do this" in answer.text
    assert await world.value("select count(*) from journal") == before


@pytest.mark.parametrize("path", [*OWNER_ONLY, *EVERYBODY])
async def test_a_stranger_is_sent_to_the_door(world: World, path: str) -> None:
    answer = await Visitor(world).send(path)
    assert (answer.status_code, answer.headers["location"]) == (303, "/login")


@pytest.mark.parametrize("path", [*OWNER_ONLY, *EVERYBODY])
async def test_a_form_from_elsewhere_is_refused(world: World, path: str) -> None:
    visitor = await owner(world)
    good = {"csrf": visitor.csrf, "form_id": str(uuid4()), "password": PASSWORD,
            "new_password": "another long one", "login": "eva", "role": "owner"}  # fmt: skip
    before = await world.value("select count(*) from journal")
    for headers, fields, status in (
        ({"sec-fetch-site": "cross-site"}, good, 403),
        ({"sec-fetch-site": "same-site"}, good, 403),
        ({"sec-fetch-site": "none"}, good, 403),
        ({}, good | {"csrf": "x"}, 400),
        ({}, good | {"csrf": "не те"}, 400),
        ({}, good | {"form_id": "x"}, 400),
        ({"content-type": "text/plain"}, good, 400),
        ({"content-type": "multipart/form-data; boundary=x"}, good, 400),
    ):
        answer = await visitor.http.post(path, data=fields, headers=headers)
        assert answer.status_code == status, (headers, fields)
    assert await world.value("select count(*) from journal") == before
    await visitor.see("/")


async def test_a_browser_that_does_not_say_where_a_form_is_from(world: World) -> None:
    visitor = Visitor(world)
    del visitor.http.headers["sec-fetch-site"]
    await account(world)
    fields = {"login": "olena", "password": PASSWORD}
    assert (await visitor.http.post("/login", data=fields)).status_code == 403
    for origin, status in (("http://evil.test", 403), ("null", 403), ("http://panel.test", 303)):
        answer = await visitor.http.post("/login", data=fields, headers={"origin": origin})
        assert answer.status_code == status, origin


async def test_too_much_text(world: World) -> None:
    visitor = await owner(world)
    assert (await visitor.send("/terms", body_en="x" * 70_000)).status_code == 413

    async def no_length() -> Any:
        yield b"a=1"

    assert (await visitor.http.post("/terms", content=no_length())).status_code == 413


async def test_the_same_form_twice(world: World) -> None:
    visitor = await owner(world)
    form = {"csrf": visitor.csrf, "form_id": str(uuid4()), "body_en": "Be kind to each other.",
            "body_uk": "Будьте добрими одне до одного."}  # fmt: skip
    both = await asyncio.gather(*(visitor.http.post("/terms", data=form) for _ in range(2)))
    assert sorted(a.headers["location"] for a in both) == [
        "/terms?ok=again",
        "/terms?ok=terms_added",
    ]
    assert await world.value("select count(*) from terms") == 1


async def test_a_form_with_a_mistake_can_be_sent_again(world: World) -> None:
    visitor = await owner(world)
    form = {"csrf": visitor.csrf, "form_id": str(uuid4()), "body_en": "Be kind to each other."}
    assert (await visitor.http.post("/terms", data=form)).status_code == 422
    form["body_uk"] = "Будьте добрими одне до одного."
    answer = await visitor.http.post("/terms", data=form)
    assert answer.headers["location"] == "/terms?ok=terms_added"


# --- passwords ---------------------------------------------------------------------------------


async def test_the_cookie(world: World) -> None:
    await account(world)
    answer = await Visitor(world).enter()
    cookie = answer.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    token = cookie.split("=", 1)[1].split(";")[0]
    stored = await world.value("select token_hash from sessions")
    assert token.encode() not in stored

    secure = Visitor(world)
    secure.app = None  # type: ignore[assignment]
    from gatepass.panel.app import build_panel

    safe = build_panel(
        secure.settings.model_copy(update={"panel_secure_cookie": True}), world.pool, world.clock
    )
    assert safe.state.site.cookie == "__Host-gatepass"
    assert safe.state.site.secure


async def test_guessing_is_stopped(world: World) -> None:
    await account(world)
    visitor = Visitor(world)
    answers = await asyncio.gather(*(visitor.enter(password=f"guess {n}") for n in range(12)))
    codes = [a.status_code for a in answers]
    assert codes.count(401) == 8, "the parallel ones are counted too"
    assert codes.count(429) == 4
    assert (await visitor.enter()).status_code == 429, "even the right one has to wait"
    assert (await Visitor(world, address="10.0.0.9").enter()).status_code == 303
    world.clock.move(minutes=16)
    assert (await visitor.enter()).status_code == 303


async def test_guessing_many_logins_from_one_place(world: World) -> None:
    visitor = Visitor(world)
    now = world.clock.now()
    await world.pool.execute(
        "insert into login_attempts (key, at) select '10.0.0.1', $1 from generate_series(1, 40)",
        now,
    )
    assert (await visitor.enter("somebody")).status_code == 429


async def test_the_address_behind_a_proxy(world: World) -> None:
    """Only the proxy that was named is believed, and only its own entry."""
    await account(world)
    lying = Visitor(world, address="6.6.6.6", panel_trusted_proxy="127.0.0.1")
    behind = Visitor(world, address="127.0.0.1", panel_trusted_proxy="127.0.0.1")
    for visitor in (lying, behind):
        await visitor.http.post(
            "/login", data={"login": "x", "password": "y"},
            headers={"x-forwarded-for": "1.1.1.1, 2.2.2.2"},
        )  # fmt: skip
    keys = {r["key"] for r in await world.pool.fetch("select key from login_attempts")}
    assert keys == {"6.6.6.6", "6.6.6.6 x", "2.2.2.2", "2.2.2.2 x"}


@pytest.mark.parametrize(
    ("lines", "counted"),
    [
        (["1.1.1.1", "2.2.2.2"], "2.2.2.2"),
        (["1.1.1.1", "nonsense"], "127.0.0.1"),
        ([], "127.0.0.1"),
    ],
)
async def test_a_proxy_that_adds_a_line_of_its_own(
    world: World, lines: list[str], counted: str
) -> None:
    """The visitor writes the first line, so it must not decide whose tries are counted."""
    await account(world)
    visitor = Visitor(world, address="127.0.0.1", panel_trusted_proxy="127.0.0.1")
    await visitor.http.post(
        "/login", data={"login": "x", "password": "y"},
        headers=[("x-forwarded-for", line) for line in lines],
    )  # fmt: skip
    keys = {r["key"] for r in await world.pool.fetch("select key from login_attempts")}
    assert keys == {counted, f"{counted} x"}


async def test_sessions_end(world: World) -> None:
    visitor = await owner(world)
    old = dict(visitor.http.cookies)
    await visitor.http.post("/logout")
    thief = Visitor(world)
    thief.http.cookies.update(old)
    assert (await thief.http.get("/")).headers["location"] == "/login"
    await visitor.enter()
    world.clock.move(days=3, seconds=1)
    assert (await visitor.http.get("/")).headers["location"] == "/login"


async def test_a_new_password_ends_every_session(world: World) -> None:
    visitor = await owner(world)
    elsewhere = Visitor(world)
    await elsewhere.enter()
    wrong = await visitor.send("/password", password="not it at all", new_password="a new long one")
    assert wrong.status_code == 422
    assert "not your present password" in wrong.text
    short = await visitor.send("/password", password=PASSWORD, new_password="short")
    assert short.status_code == 422
    done = await visitor.send("/password", password=PASSWORD, new_password="a new long one")
    assert done.headers["location"] == "/login"
    assert (await elsewhere.http.get("/")).headers["location"] == "/login"
    assert (await visitor.enter()).status_code == 401
    assert (await visitor.enter(password="a new long one")).status_code == 303


async def test_a_stolen_session_cannot_guess_the_password(world: World) -> None:
    visitor = await owner(world)
    for _ in range(8):
        await visitor.send("/password", password="guess", new_password="a new long one")
    last = await visitor.send("/password", password=PASSWORD, new_password="a new long one")
    assert last.status_code == 429


# --- the bad moments ---------------------------------------------------------------------------


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], tuple[asyncio.Event, asyncio.Event]]:
    """Stop a function of `auth` right after it has done its work."""

    def hold(name: str) -> tuple[asyncio.Event, asyncio.Event]:
        reached, go_on = asyncio.Event(), asyncio.Event()
        real = getattr(auth, name)

        async def slow(*args: Any, **more: Any) -> Any:
            result = await real(*args, **more)
            if not reached.is_set():
                reached.set()
                await go_on.wait()
            return result

        monkeypatch.setattr(auth, name, slow)
        return reached, go_on

    return hold


async def change(world: World, person: int, **what: Any) -> None:
    async with world.pool.acquire() as conn, conn.transaction():
        await auth.change_account(conn, world.clock.now(), person, actor="console", **what)


@pytest.mark.parametrize("what", ["password", "role", "disabled"])
async def test_the_account_changes_after_the_password_was_checked(
    world: World, held: Callable[[str], tuple[asyncio.Event, asyncio.Event]], what: str
) -> None:
    await account(world, "boss")
    olena = await account(world)
    visitor = Visitor(world)
    new_hash = await auth.hash_password("a new long one")
    reached, go_on = held("verify")
    entering = asyncio.create_task(visitor.http.post(
        "/login", data={"login": "olena", "password": PASSWORD}
    ))  # fmt: skip
    await asyncio.wait_for(reached.wait(), 5)

    match what:
        case "password":
            await change(world, olena, password_hash=new_hash)
        case "role":
            await change(world, olena, role="manager")
        case _:
            await change(world, olena, disabled=True)
    go_on.set()

    assert (await entering).status_code == 401
    assert await world.value("select count(*) from sessions") == 0


async def test_a_change_waits_for_a_login_that_is_being_written(world: World) -> None:
    """The other order: the session is there first, and then the change ends it."""
    olena = await account(world)
    await account(world, "boss")
    async with world.pool.acquire() as conn:
        entering = conn.transaction()
        await entering.start()
        version = await conn.fetchval(
            "select auth_version from accounts where id = $1 for share", olena
        )
        await conn.execute(
            "insert into sessions (token_hash, account_id, auth_version, csrf, created_at,"
            " expires_at) values ('x', $1, $2, 'c', $3, $4)",
            olena, version, world.clock.now(), world.clock.now() + timedelta(days=1),
        )  # fmt: skip
        changing = asyncio.create_task(change(world, olena, role="manager"))
        await blocked_on_a_lock(world.pool)
        await entering.commit()
    await changing
    assert await world.value("select count(*) from sessions") == 0


async def test_the_role_is_taken_away_while_a_page_is_open(world: World) -> None:
    olena = await account(world)
    visitor = Visitor(world)
    await visitor.enter()
    await account(world, "boss")
    await change(world, olena, role="manager")
    answer = await visitor.send("/terms", body_en="x" * 30, body_uk="y" * 30)
    assert answer.headers["location"] == "/login"
    assert await world.value("select count(*) from terms") == 0


async def test_the_role_is_taken_away_in_the_middle_of_an_action(
    world: World, held: Callable[[str], tuple[asyncio.Event, asyncio.Event]]
) -> None:
    """The action has begun, so it ends first. The change waits, and nothing is half done."""
    visitor = await owner(world)
    await account(world, "boss")
    olena = await world.value("select id from accounts where login = 'olena'")
    reached, go_on = held("find_account")
    acting = asyncio.create_task(visitor.send("/terms", body_en="x" * 30, body_uk="y" * 30))
    await asyncio.wait_for(reached.wait(), 5)
    changing = asyncio.create_task(change(world, olena, role="manager"))
    await blocked_on_a_lock(world.pool)
    assert not changing.done()
    go_on.set()
    assert (await acting).headers["location"] == "/terms?ok=terms_added"
    await changing
    assert (await visitor.send("/codes")).headers["location"] == "/login"
    order = [r["action"] for r in await world.pool.fetch("select action from journal order by id")]
    assert order[-2:] == ["terms.added", "account.changed"]


async def test_two_owners_demote_each_other(world: World) -> None:
    ids = [await account(world), await account(world, "boss")]
    first, second = Visitor(world), Visitor(world, address="10.0.0.2")
    await first.enter()
    await second.enter("boss")
    answers = await asyncio.wait_for(asyncio.gather(
        first.send(f"/team/{ids[1]}", change="manager"),
        second.send(f"/team/{ids[0]}", change="manager"),
    ), 10)  # fmt: skip
    owners = await world.value("select count(*) from accounts where role = 'owner'")
    assert owners == 1
    # The slower one has lost the session together with the role.
    assert sorted(a.headers["location"] for a in answers) == ["/login", "/team?ok=account_changed"]


async def test_the_last_owner_stays(world: World) -> None:
    visitor = await owner(world)
    olena = await world.value("select id from accounts")
    await account(world, "marko", "manager")
    for wish in ("manager", "disable"):
        answer = await visitor.send(f"/team/{olena}", change=wish)
        assert answer.headers["location"] == "/team?ok=last_owner"
    await visitor.see("/team?ok=last_owner")


async def test_the_team(world: World) -> None:
    visitor = await owner(world)
    fields = {"login": "Marko", "role": "manager", "password": PASSWORD}
    await visitor.do("/team", "account_added", **fields)
    assert (await visitor.send("/team", **fields)).status_code == 422
    for bad in ({"login": "a b"}, {"role": "king"}, {"password": "short"}):
        assert (await visitor.send("/team", **(fields | {"login": "eva"} | bad))).status_code == 422
    marko = await world.value("select id from accounts where login = 'marko'")
    helper = Visitor(world, address="10.0.0.2")
    await helper.enter("marko")
    await visitor.do(f"/team/{marko}", "account_changed", change="disable")
    assert (await helper.http.get("/")).headers["location"] == "/login"
    assert (await helper.enter("marko")).status_code == 401
    await visitor.do(f"/team/{marko}", "account_changed", change="enable")
    assert (await helper.enter("marko")).status_code == 303
    assert (await visitor.send("/team/999", change="owner")).status_code == 404


async def test_language_and_theme(world: World) -> None:
    visitor = Visitor(world)
    assert '<html lang="uk"' in (await visitor.http.get(
        "/login", headers={"accept-language": "uk-UA,uk;q=0.9"})).text  # fmt: skip
    answer = await visitor.http.post("/look", data={"theme": "dark", "back": "/login"})
    assert answer.headers["location"] == "/login"
    assert 'data-theme="dark"' in await visitor.see("/login")
    for back in ("//evil.test", "https://evil.test", "/\\evil.test", "", "/a//b"):
        answer = await visitor.http.post("/look", data={"lang": "uk", "back": back})
        assert answer.headers["location"] == "/", back
