"""The list of people, one person's page, and what can be done for them by hand."""

from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from gatepass import manual
from gatepass.access import lock_person
from gatepass.db import Conn, Row
from gatepass.ledger import Entry, spans
from gatepass.panel.auth import Account
from gatepass.panel.band import Band, draw
from gatepass.panel.office import page_number
from gatepass.panel.web import Act, Form, Id, InvalidFormError, NotFoundError, Site
from gatepass.payments import ask_for_refund

PAGE = 30
SHOW = {
    "all": "true",
    "active": "exists (select from access a where a.person_id = p.id"
    " and (a.forever or a.until > $1))",
    "ending": "exists (select from access a where a.person_id = p.id and not a.forever"
    " and a.until > $1 and a.until < $1 + interval '7 days' and not exists (select from"
    " subscriptions s where s.person_id = a.person_id and s.plan_id = a.plan_id"
    " and s.state = 'active'))",
    "grace": "exists (select from access a where a.person_id = p.id and not a.forever"
    " and a.until <= $1 and a.leave_at > $1)",
    "ended": "exists (select from access a where a.person_id = p.id) and not exists"
    " (select from access a where a.person_id = p.id and (a.forever or a.leave_at > $1))",
}

PASSES = (
    "select a.*, pl.name_en, pl.name_uk, pl.grace_days, pl.active,"
    " (select s.state from subscriptions s where s.person_id = a.person_id"
    "  and s.plan_id = a.plan_id order by s.updated_at desc limit 1) as subscription"
    " from access a join plans pl on pl.id = a.plan_id where a.person_id = any($1::bigint[])"
    " order by a.person_id, a.forever desc, a.until desc nulls last, a.plan_id"
)


async def passes(conn: Conn, now: Any, people: Iterable[int]) -> dict[int, list[dict[str, Any]]]:
    """The plans of these people, each with its band."""
    ids = list(people)
    entries: dict[tuple[int, int], list[Entry]] = defaultdict(list)
    for row in await conn.fetch(
        "select person_id, plan_id, id, kind, happened_at, days, forever, charge_id, paid_until,"
        " cuts_through from ledger where person_id = any($1::bigint[]) order by id",
        ids,
    ):
        values = dict(row)
        key = (values.pop("person_id"), values.pop("plan_id"))
        entries[key].append(Entry(**values))
    found: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in await conn.fetch(PASSES, ids):
        told = spans(entries[row["person_id"], row["plan_id"]])
        band: Band = draw(told, row["leave_at"], now)
        found[row["person_id"]].append({**dict(row), "band": band, "state": state_of(row, now)})
    return found


def state_of(row: Row, now: Any) -> str:
    if row["forever"]:
        return "forever"
    if row["until"] is not None and now < row["until"]:
        if row["subscription"] == "active":
            return "renews"
        if row["subscription"] == "failed":
            return "failed"
        return "until"
    if row["leave_at"] is not None and now < row["leave_at"]:
        return "grace"
    return "ended"


def routes(site: Site) -> APIRouter:
    router = APIRouter(prefix="/people")

    @router.get("")
    async def people_page(request: Request) -> Response:
        who = await site.viewer(request)
        now = site.clock.now()
        show = request.query_params.get("show", "all")
        show = show if show in SHOW else "all"
        search = request.query_params.get("q", "").replace("\x00", "").strip()[:64]
        name = (
            search.removeprefix("@").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        page = page_number(request)
        async with site.pool.acquire() as conn:
            rows = await conn.fetch(
                "select p.* from people p where $1::timestamptz is not null"  # noqa: S608
                f" and {SHOW[show]} and ($2 = '' or p.name ilike $3 or p.username ilike $3"
                " or p.id::text = $2) order by p.created_at desc, p.id limit $4 offset $5",
                now, search, f"%{name}%", PAGE + 1, (page - 1) * PAGE,
            )  # fmt: skip
            shown = rows[:PAGE]
            theirs = await passes(conn, now, (row["id"] for row in shown))
        return await site.page(
            request, "people.html", who, rows=shown, passes=theirs, show=show, shows=list(SHOW),
            q=search, page=page, more=len(rows) > PAGE,
        )  # fmt: skip

    async def person_page(
        request: Request, who: Account, person_id: int, *, form: Form | None = None,
        failed: str = "", status: int = 200,
    ) -> Response:  # fmt: skip
        now = site.clock.now()
        async with site.pool.acquire() as conn:
            person = await conn.fetchrow("select * from people where id = $1", person_id)
            if person is None:
                raise NotFoundError
            context: dict[str, Any] = {
                "person": person,
                "passes": (await passes(conn, now, [person_id]))[person_id],
                "plans": await conn.fetch("select * from plans order by position, id"),
                "places": await conn.fetch(
                    "select m.*, c.title, c.kind, c.state as chat_state from memberships m"
                    " join chats c on c.id = m.chat_id where m.person_id = $1 order by c.title",
                    person_id,
                ),
                "ledger": await conn.fetch(
                    "select l.*, pl.name_en, pl.name_uk, r.state as refund,"
                    " exists (select from ledger b where b.kind = 'refund'"
                    "   and b.charge_id = l.charge_id) as returned"
                    " from ledger l join plans pl on pl.id = l.plan_id"
                    " left join refunds r on r.charge_id = l.charge_id and l.kind = 'payment'"
                    " where l.person_id = $1 order by l.happened_at desc, l.id desc limit 200",
                    person_id,
                ),
                "removals": await conn.fetch(
                    "select r.*, c.title from removals r join chats c on c.id = r.chat_id"
                    " where r.person_id = $1"
                    " order by coalesce(r.closed_at, r.created_at) desc, r.id desc limit 10",
                    person_id,
                ),
                "history": await conn.fetch(
                    "select j.*, c.title, pl.name_en, pl.name_uk from journal j"
                    " left join chats c on c.id = j.chat_id left join plans pl on pl.id = j.plan_id"
                    " where j.person_id = $1 order by j.id desc limit 20",
                    person_id,
                ),
            }
        return await site.page(
            request, "person.html", who, status=status, form=form or Form(), failed=failed,
            **context,
        )  # fmt: skip

    @router.get("/{person_id}")
    async def one_person(request: Request, person_id: Id) -> Response:
        return await person_page(request, await site.viewer(request), person_id)

    async def subject(act: Act, person_id: int) -> tuple[Row, Row]:
        """The person, locked, and the plan named in the form."""
        try:
            person = await lock_person(act.conn, person_id)
        except LookupError as error:
            raise NotFoundError from error
        plan = await act.conn.fetchrow(
            "select * from plans where id = $1", act.form.id("plan") if act.form.raw("plan") else 0
        )
        if plan is None:
            act.form.fail("plan", "choice")
        act.form.check()
        assert plan is not None  # noqa: S101 - checked a line above
        return person, plan

    async def refused(
        request: Request, person_id: int, error: InvalidFormError, failed: str
    ) -> Response:
        who = await site.viewer(request)
        return await person_page(
            request, who, person_id, form=error.form, failed=failed, status=422
        )

    @router.post("/{person_id}/grant")
    async def grant(request: Request, person_id: Id) -> Response:
        back = f"/people/{person_id}"
        try:
            async with site.acting(request, back=back) as act:
                note = act.form.text("note", 300, shortest=3)
                length = act.form.choice("length", ("days", "forever"))
                days = act.form.number("days", 1, 3650) if length == "days" else None
                person, plan = await subject(act, person_id)
                await manual.grant(
                    act.conn, act.now, site.voice, person, plan, days=days, actor=act.actor,
                    note=note,
                )  # fmt: skip
        except InvalidFormError as error:
            return await refused(request, person_id, error, "grant")
        return site.go(back, "granted")

    @router.post("/{person_id}/revoke")
    async def revoke(request: Request, person_id: Id) -> Response:
        back = f"/people/{person_id}"
        try:
            async with site.acting(request, "owner", back=back) as act:
                note = act.form.text("note", 300, shortest=3)
                person, plan = await subject(act, person_id)
                found = await manual.revoke(
                    act.conn, act.now, site.voice, person, plan, actor=act.actor, note=note
                )
        except InvalidFormError as error:
            return await refused(request, person_id, error, "revoke")
        return site.go(back, "revoked" if found else "nothing_to_revoke")

    @router.post("/{person_id}/refund")
    async def refund(request: Request, person_id: Id) -> Response:
        back = f"/people/{person_id}"
        try:
            async with site.acting(request, "owner", back=back) as act:
                reason = act.form.text("note", 300, shortest=3)
                act.form.check()
                try:
                    await lock_person(act.conn, person_id)
                except LookupError as error:
                    raise NotFoundError from error
                started = await ask_for_refund(
                    act.conn, act.now, person_id, act.form.raw("charge")[:200], actor=act.actor,
                    reason=reason,
                )  # fmt: skip
        except InvalidFormError as error:
            return await refused(request, person_id, error, "refund")
        return site.go(back, "refunding" if started else "refund_exists")

    @router.post("/{person_id}/chats/{chat_id}")
    async def trust(request: Request, person_id: Id, chat_id: Id) -> Response:
        back = f"/people/{person_id}"
        async with site.acting(request, "owner", back=back) as act:
            managed = act.form.choice("managed", ("yes", "no")) == "yes"
            act.form.check()
            try:
                await lock_person(act.conn, person_id)
            except LookupError as error:
                raise NotFoundError from error
            changed = await manual.trust_bot_with(
                act.conn, act.now, person_id, chat_id, managed=managed, actor=act.actor
            )
        return site.go(back, "saved" if changed else "nothing_changed")

    return router
