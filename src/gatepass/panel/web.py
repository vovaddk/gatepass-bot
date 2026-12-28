"""What every page of the panel shares: who is asking, forms, safety headers, rendering."""

import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html import unescape
from ipaddress import ip_address
from pathlib import Path as FilePath
from typing import Annotated, Any
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from fastapi import Path, Request
from jinja2 import Environment, FileSystemLoader, StrictUndefined
from starlette.responses import HTMLResponse, RedirectResponse, Response

from gatepass.clock import Clock
from gatepass.config import Settings
from gatepass.db import Conn, Pool
from gatepass.i18n import LOCALES, Locale, as_locale, catalog, day, grouped, moment, translate
from gatepass.panel import auth
from gatepass.panel.auth import Account, Role
from gatepass.say import Voice

HERE = FilePath(__file__).parent
LARGEST_FORM = 64 * 1024
THEMES = ("auto", "light", "dark")
BIGGEST_ID = 2**63 - 1

type Id = Annotated[int, Path(ge=-BIGGEST_ID, le=BIGGEST_ID)]

HEADERS = {
    # There is no script in the panel at all, so none is allowed.
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self';"
        " frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}


class SignedOutError(Exception):
    pass


class NotAllowedError(Exception):
    """The account may look, but this action is for the owner."""


class NotFoundError(Exception):
    pass


class BadRequestError(Exception):
    pass


class AlreadyDoneError(Exception):
    def __init__(self, back: str) -> None:
        super().__init__(back)
        self.back = back


class InvalidFormError(Exception):
    def __init__(self, form: "Form") -> None:
        super().__init__(str(form.errors))
        self.form = form


@dataclass
class Form:
    """Fields as they were sent, and what is wrong with them."""

    values: dict[str, list[str]] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)

    def raw(self, name: str) -> str:
        return self.values.get(name, [""])[0]

    def fail(self, name: str, problem: str) -> None:
        self.errors.setdefault(name, problem)

    def text(self, name: str, longest: int, *, shortest: int = 1) -> str:
        value = self.raw(name).replace("\r\n", "\n").strip()
        if len(value) < shortest:
            self.fail(name, "empty")
        elif len(value) > longest:
            self.fail(name, "too_long")
        return value

    def number(self, name: str, low: int, high: int) -> int:
        text = self.raw(name).strip()
        if not re.fullmatch(r"[0-9]{1,9}", text) or not low <= int(text) <= high:
            self.fail(name, "number")
            return low
        return int(text)

    def choice(self, name: str, options: Iterable[str]) -> str:
        value = self.raw(name)
        if value not in options:
            self.fail(name, "choice")
        return value

    def id(self, name: str) -> int:
        text = self.raw(name)
        if not re.fullmatch(r"-?[0-9]{1,18}", text):
            self.fail(name, "choice")
            return 0
        return int(text)

    def ids(self, name: str) -> set[int]:
        found = self.values.get(name, [])
        if not all(re.fullmatch(r"[0-9]{1,18}", text) for text in found):
            self.fail(name, "choice")
            return set()
        return {int(text) for text in found}

    def flag(self, name: str) -> bool:
        return self.raw(name) == "on"

    def check(self) -> None:
        if self.errors:
            raise InvalidFormError(self)


@dataclass(frozen=True, slots=True)
class Act:
    """One change made by one person, inside one transaction."""

    conn: Conn
    now: datetime
    who: Account
    form: Form

    @property
    def actor(self) -> str:
        return f"panel:{self.who.login}"


def _read_form(body: bytes) -> Form:
    try:
        text = body.decode("utf-8")
        values = parse_qs(text, keep_blank_values=True, max_num_fields=400, errors="strict")
    except ValueError as error:
        raise BadRequestError from error
    # PostgreSQL has no place for this character.
    return Form({name: [v.replace("\x00", "") for v in vs] for name, vs in values.items()})


def same_origin(request: Request) -> bool:
    """Browsers say where a form comes from. Anything that does not say is turned away."""
    site = request.headers.get("sec-fetch-site")
    if site is not None:
        return site == "same-origin"
    origin = request.headers.get("origin")
    return origin is not None and urlsplit(origin).netloc == request.headers.get("host")


class Site:
    def __init__(self, settings: Settings, pool: Pool, clock: Clock, voice: Voice) -> None:
        self.settings = settings
        self.pool = pool
        self.clock = clock
        self.voice = voice
        self.zone: ZoneInfo = voice.zone
        secure = settings.panel_secure_cookie
        self.secure = secure
        self.cookie = "__Host-gatepass" if secure else "gatepass"
        self.env = Environment(
            loader=FileSystemLoader(HERE / "templates"),
            autoescape=True,
            undefined=StrictUndefined,
            trim_blocks=True,
            lstrip_blocks=True,
        )
        self.env.globals["new_id"] = lambda: str(uuid4())

    # --- who is asking -----------------------------------------------------------------------

    def token(self, request: Request) -> str | None:
        return request.cookies.get(self.cookie)

    def address(self, request: Request) -> str:
        """Where a try to sign in comes from."""
        peer = request.client.host if request.client else "unknown"
        proxy = self.settings.panel_trusted_proxy
        if proxy and peer == proxy:
            # Some proxies add a line of their own and leave the visitor's line above it.
            chain = ",".join(request.headers.getlist("x-forwarded-for")).split(",")
            try:
                return str(ip_address(chain[-1].strip()))
            except ValueError:
                return peer
        return peer

    async def viewer(self, request: Request) -> Account:
        who = await auth.find_account(self.pool, self.clock.now(), self.token(request))
        if who is None:
            raise SignedOutError
        return who

    async def form(self, request: Request) -> Form:
        kind = request.headers.get("content-type", "").split(";")[0].strip()
        if kind != "application/x-www-form-urlencoded":
            raise BadRequestError
        return _read_form(await request.body())

    @asynccontextmanager
    async def acting(
        self, request: Request, *roles: Role, back: str = "/", accounts: bool = False
    ) -> AsyncIterator[Act]:
        """Everything that changes something goes through here.

        The session, the role and the change itself are one transaction, with the account
        locked: a role that is taken away a moment earlier no longer works, and one that is
        being taken away has to wait until this change is finished.
        """
        form = await self.form(request)
        async with self.pool.acquire() as conn, conn.transaction():
            now = self.clock.now()
            if accounts:
                # Two owners changing each other would otherwise wait for each other for ever.
                await conn.execute("select pg_advisory_xact_lock(hashtextextended('accounts', 7))")
            who = await auth.find_account(conn, now, self.token(request), lock=True)
            if who is None:
                raise SignedOutError
            if not auth.same_text(form.raw("csrf"), who.csrf):
                raise BadRequestError
            if who.role not in (roles or auth.ROLES):
                raise NotAllowedError
            try:
                form_id = UUID(form.raw("form_id"))
            except ValueError as error:
                raise BadRequestError from error
            fresh = await conn.fetchval(
                "insert into used_forms (id, at) values ($1, $2) on conflict do nothing"
                " returning true",
                form_id, now,
            )  # fmt: skip
            if not fresh:
                raise AlreadyDoneError(back)
            yield Act(conn, now, who, form)

    # --- answers -----------------------------------------------------------------------------

    def locale(self, request: Request, who: Account | None) -> Locale:
        if who is not None:
            return who.locale
        chosen = request.cookies.get("lang")
        if chosen in LOCALES:
            return as_locale(chosen)
        return as_locale(request.headers.get("accept-language", "")[:2], self.voice.default_locale)

    async def page(
        self, request: Request, name: str, who: Account | None, *, status: int = 200, **values: Any
    ) -> HTMLResponse:
        locale = self.locale(request, who)
        now = self.clock.now()

        def t(key: str, **more: Any) -> str:
            # `translate` escapes for Telegram. Here the template engine does it.
            return unescape(translate("panel", locale, key, **more))

        theme = request.cookies.get("theme")
        done = request.query_params.get("ok", "")
        context: dict[str, Any] = {
            "t": t,
            "lang": locale,
            "who": who,
            "owner": who is not None and who.role == "owner",
            "now": now,
            "theme": theme if theme in THEMES else "auto",
            "path": request.url.path,
            "day": lambda value, **kw: day(value.astimezone(self.zone).date(), locale, **kw),
            "moment": lambda value: moment(value, locale, self.zone),
            "number": lambda value: grouped(value, locale),
            "known": lambda key: key in catalog("panel", locale),
            "done": f"ok.{done}" if f"ok.{done}" in catalog("panel", locale) else None,
            "waiting": await self._waiting() if who else {},
            "form": Form(),
        }
        html = await self._render(name, context | values)
        return HTMLResponse(html, status_code=status)

    async def _render(self, name: str, context: dict[str, Any]) -> str:
        return self.env.get_template(name).render(context)

    async def _waiting(self) -> dict[str, int]:
        """The numbers beside the menu."""
        row = await self.pool.fetchrow(
            "select (select count(*) from attention where resolved_at is null"
            "   and kind not in ('support', 'removals_held')) as overview,"
            " (select count(*) from batches where state = 'open') as removals,"
            " (select count(*) from support where answered_at is null) as support"
        )
        assert row is not None  # noqa: S101 - a select without from returns a row
        return dict(row)

    def go(self, where: str, done: str | None = None) -> RedirectResponse:
        query = f"?{urlencode({'ok': done})}" if done else ""
        return RedirectResponse(where + query, status_code=303)

    def keep(self, response: Response, name: str, value: str) -> None:
        response.set_cookie(
            name, value, max_age=int(timedelta(days=365).total_seconds()),
            httponly=True, secure=self.secure, samesite="lax", path="/",
        )  # fmt: skip


type Next = Callable[[Request], Awaitable[Response]]


async def guard(request: Request, call_next: Next) -> Response:
    """Small, same-origin forms in. Safety headers out."""
    if request.method not in ("GET", "HEAD"):
        length = request.headers.get("content-length", "")
        # With both headers the server would believe the other one, so only a length will do.
        chunked = "transfer-encoding" in request.headers
        if chunked or not length.isdecimal() or int(length) > LARGEST_FORM:
            return Response("Too large", status_code=413, headers=HEADERS)
        if not same_origin(request):
            return Response("This form came from another site.", status_code=403, headers=HEADERS)
    response = await call_next(request)
    for name, value in HEADERS.items():
        response.headers[name] = value
    if not request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store"
    return response
