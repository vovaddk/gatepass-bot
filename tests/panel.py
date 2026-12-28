"""A person at a browser, without the browser: signs in, reads pages, fills forms."""

import re
from html.parser import HTMLParser
from typing import Any
from uuid import uuid4

import httpx

from gatepass.config import Settings
from gatepass.panel import auth
from gatepass.panel.app import build_panel
from tests.world import World

PASSWORD = "correct horse battery"
_HASH = ""


async def fast_hash() -> str:
    """The same password for everybody, hashed once for a whole run."""
    global _HASH  # noqa: PLW0603
    _HASH = _HASH or await auth.hash_password(PASSWORD)
    return _HASH


class _Forms(HTMLParser):
    """Collects what a browser would send for every form of a page."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: dict[str, dict[str, str]] = {}
        self._open: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        if tag == "form":
            self._open = self.forms.setdefault(a.get("action") or "", {})
        elif tag == "input" and self._open is not None and a.get("type") == "hidden":
            self._open[a["name"] or ""] = a.get("value") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._open = None


class Visitor:
    def __init__(self, world: World, address: str = "10.0.0.1", **settings: Any) -> None:
        self.world = world
        self.settings = Settings(
            _env_file=None, database_url="postgresql://unused", panel_secure_cookie=False,
            **settings,
        )  # fmt: skip
        self.app = build_panel(self.settings, world.pool, world.clock)
        self.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app, client=(address, 5000)),
            base_url="http://panel.test",
            headers={"sec-fetch-site": "same-origin"},
        )
        self.csrf = ""

    async def enter(self, login: str = "olena", password: str = PASSWORD) -> httpx.Response:
        answer = await self.http.post("/login", data={"login": login, "password": password})
        if answer.status_code == 303:
            page = await self.http.get("/team")
            found = re.search(r'name="csrf" value="([^"]+)"', page.text)
            assert found
            self.csrf = found[1]
        return answer

    async def see(self, path: str, status: int = 200) -> str:
        answer = await self.http.get(path)
        assert answer.status_code == status, (path, answer.status_code, answer.text[:300])
        return answer.text

    async def forms(self, path: str) -> dict[str, dict[str, str]]:
        parser = _Forms()
        parser.feed(await self.see(path))
        return parser.forms

    async def send(self, path: str, **fields: Any) -> httpx.Response:
        """Press the button of a form that has just been opened."""
        return await self.http.post(
            path, data={"csrf": self.csrf, "form_id": str(uuid4())} | fields
        )

    async def do(self, path: str, expect: str, **fields: Any) -> None:
        """Press the button and see the confirmation."""
        answer = await self.send(path, **fields)
        assert answer.status_code == 303, re.findall(r'class="wrong"[^>]*>([^<]+)', answer.text)
        assert answer.headers["location"].endswith(f"ok={expect}"), answer.headers["location"]
        await self.see(answer.headers["location"])


async def account(world: World, login: str = "olena", role: auth.Role = "owner") -> int:
    async with world.pool.acquire() as conn, conn.transaction():
        await auth.create_account(
            conn, world.clock.now(), login, await fast_hash(), role, locale="en", actor="console"
        )
    return int(await world.value("select id from accounts where login = $1", login))


async def owner(world: World, **more: Any) -> Visitor:
    await account(world)
    visitor = Visitor(world, **more)
    assert (await visitor.enter()).status_code == 303
    return visitor


async def manager(world: World, login: str = "marko") -> Visitor:
    await account(world, login, "manager")
    visitor = Visitor(world, address="10.0.0.2")
    assert (await visitor.enter(login)).status_code == 303
    return visitor
