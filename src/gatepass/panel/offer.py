"""What is for sale and where it leads: plans, codes, chats and terms."""

import re
from datetime import datetime, time, timedelta
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from gatepass.chats import unlink
from gatepass.db import journal
from gatepass.manual import save_plan
from gatepass.panel.auth import Account
from gatepass.panel.web import Form, Id, InvalidFormError, NotFoundError, Site
from gatepass.reconcile import start_check

PERIODS = ("month", "year", "days", "forever")
CODE = re.compile(r"[A-Z0-9-]{3,24}")


def read_plan(form: Form) -> tuple[dict[str, Any], set[int]]:
    """Check the plan form. The rules of Telegram's subscriptions are explained, not enforced
    by an error page of the database."""
    fields: dict[str, Any] = {
        "name_en": form.text("name_en", 32),
        "name_uk": form.text("name_uk", 32),
        "about_en": form.text("about_en", 255),
        "about_uk": form.text("about_uk", 255),
    }
    period = form.choice("period", PERIODS)
    fields["days"] = {"month": 30, "year": 365, "forever": None}.get(period)
    if period == "days":
        fields["days"] = form.number("days", 1, 3650)
    fields["recurring"] = form.flag("recurring")
    fields["stars"] = form.number("stars", 1, 100000)
    fields["trial_days"] = form.number("trial_days", 0, 90)
    fields["grace_days"] = form.number("grace_days", 0, 30)
    fields["position"] = form.number("position", 0, 999)
    fields["active"] = form.flag("active")
    if fields["recurring"]:
        if fields["days"] != 30:
            form.fail("recurring", "recurring_month")
        if fields["stars"] > 10000:
            form.fail("stars", "recurring_price")
        if fields["grace_days"] < 1:
            form.fail("grace_days", "recurring_grace")
    return fields, form.ids("chats")


def routes(site: Site) -> APIRouter:
    router = APIRouter()

    # --- plans -------------------------------------------------------------------------------

    @router.get("/plans")
    async def plans(request: Request) -> Response:
        who = await site.viewer(request)
        now = site.clock.now()
        rows = await site.pool.fetch(
            "select p.*, (select array_agg(c.title order by c.title) from plan_chats pc"
            "   join chats c on c.id = pc.chat_id where pc.plan_id = p.id"
            "   and c.state = 'linked') as chats,"
            " (select count(*) from access a where a.plan_id = p.id"
            "   and (a.forever or a.leave_at > $1)) as people,"
            " (select coalesce(sum(stars), 0) from ledger l where l.plan_id = p.id"
            "   and l.happened_at > $2) as stars_30"
            " from plans p order by p.active desc, p.position, p.id",
            now, now - timedelta(days=30),
        )  # fmt: skip
        return await site.page(request, "plans.html", who, rows=rows)

    async def plan_page(
        request: Request, who: Account, plan_id: int | None, *, form: Form | None = None,
        status: int = 200,
    ) -> Response:  # fmt: skip
        async with site.pool.acquire() as conn:
            chats = await conn.fetch(
                "select id, title from chats where state = 'linked' or id in"
                " (select chat_id from plan_chats where plan_id = $1) order by title, id",
                plan_id,
            )
            plan = None
            if plan_id is not None:
                plan = await conn.fetchrow("select * from plans where id = $1", plan_id)
                if plan is None:
                    raise NotFoundError
            chosen = {
                str(row["chat_id"])
                for row in await conn.fetch(
                    "select chat_id from plan_chats where plan_id = $1", plan_id
                )
            }
            people = await conn.fetchval(
                "select count(*) from access where plan_id = $1 and (forever or leave_at > $2)",
                plan_id, site.clock.now(),
            )  # fmt: skip
        if form is None:
            form = Form(_plan_values(dict(plan) if plan else None) | {"chats": sorted(chosen)})
        return await site.page(
            request, "plan.html", who, status=status, plan=plan, chats=chats, form=form,
            people=people, periods=PERIODS,
        )  # fmt: skip

    @router.get("/plans/new")
    async def new_plan(request: Request) -> Response:
        return await plan_page(request, await site.viewer(request), None)

    @router.get("/plans/{plan_id}")
    async def one_plan(request: Request, plan_id: Id) -> Response:
        return await plan_page(request, await site.viewer(request), plan_id)

    async def write_plan(request: Request, plan_id: int | None) -> Response:
        try:
            async with site.acting(request, "owner", back="/plans") as act:
                fields, chats = read_plan(act.form)
                known = await act.conn.fetch(
                    "select id from chats where id = any($1::bigint[]) for share", list(chats)
                )
                if len(known) != len(chats):
                    act.form.fail("chats", "choice")
                if fields["active"] and not chats:
                    act.form.fail("chats", "no_chats")
                act.form.check()
                saved = await save_plan(act.conn, act.now, plan_id, fields, chats, actor=act.actor)
                if saved is None:
                    raise NotFoundError
        except InvalidFormError as error:
            who = await site.viewer(request)
            return await plan_page(request, who, plan_id, form=error.form, status=422)
        return site.go("/plans", "plan_saved")

    @router.post("/plans/new")
    async def create_plan(request: Request) -> Response:
        return await write_plan(request, None)

    @router.post("/plans/{plan_id}")
    async def change_plan(request: Request, plan_id: Id) -> Response:
        return await write_plan(request, plan_id)

    # --- codes -------------------------------------------------------------------------------

    async def codes_page(
        request: Request, who: Account, *, form: Form | None = None, status: int = 200
    ) -> Response:
        now = site.clock.now()
        async with site.pool.acquire() as conn:
            rows = await conn.fetch(
                "select c.*, p.name_en, p.name_uk, (select count(*) from orders o"
                "   where o.promo_id = c.id and o.state = 'paid') as used,"
                " c.active and (c.valid_until is null or c.valid_until > $1) as works"
                " from promos c left join plans p on p.id = c.plan_id order by c.id desc",
                now,
            )
            plans = await conn.fetch("select * from plans order by position, id")
        return await site.page(
            request, "codes.html", who, status=status, rows=rows, plans=plans, form=form or Form()
        )

    @router.get("/codes")
    async def codes(request: Request) -> Response:
        return await codes_page(request, await site.viewer(request))

    @router.post("/codes")
    async def add_code(request: Request) -> Response:
        try:
            async with site.acting(request, "owner", back="/codes") as act:
                form = act.form
                code = form.raw("code").strip().upper()
                if not CODE.fullmatch(code):
                    form.fail("code", "code")
                effect = form.choice("effect", ("percent", "days"))
                amount = form.number("amount", 1, 99 if effect == "percent" else 365)
                plan_id = form.id("plan") if form.raw("plan") else None
                max_uses = form.number("max_uses", 1, 1_000_000) if form.raw("max_uses") else None
                until = _end_of_day(form, "valid_until", site) if form.raw("valid_until") else None
                if until is not None and until <= act.now:
                    form.fail("valid_until", "past")
                plan = await act.conn.fetchrow("select * from plans where id = $1", plan_id)
                if plan_id is not None and plan is None:
                    form.fail("plan", "choice")
                if plan is not None and effect == "percent" and plan["recurring"]:
                    form.fail("plan", "percent_recurring")
                if plan is not None and effect == "days" and plan["days"] is None:
                    form.fail("plan", "days_forever")
                form.check()
                created = await act.conn.fetchval(
                    "insert into promos (code, effect, amount, plan_id, max_uses, valid_until,"
                    " created_at) values ($1, $2, $3, $4, $5, $6, $7) on conflict (code)"
                    " do nothing returning true",
                    code, effect, amount, plan_id, max_uses, until, act.now,
                )  # fmt: skip
                if not created:
                    form.fail("code", "taken")
                    form.check()
                await journal(
                    act.conn, act.now, act.actor, "code.created", plan_id=plan_id, code=code,
                    effect=effect, amount=amount,
                )  # fmt: skip
        except InvalidFormError as error:
            who = await site.viewer(request)
            return await codes_page(request, who, form=error.form, status=422)
        return site.go("/codes", "code_added")

    @router.post("/codes/{code_id}")
    async def switch_code(request: Request, code_id: Id) -> Response:
        async with site.acting(request, "owner", back="/codes") as act:
            active = act.form.choice("active", ("yes", "no")) == "yes"
            act.form.check()
            code = await act.conn.fetchval(
                "update promos set active = $2 where id = $1 and active <> $2 returning code",
                code_id, active,
            )  # fmt: skip
            if code is not None:
                await journal(
                    act.conn, act.now, act.actor, "code.started" if active else "code.stopped",
                    code=code,
                )  # fmt: skip
        return site.go("/codes", "saved" if code is not None else "nothing_changed")

    # --- chats -------------------------------------------------------------------------------

    async def chats_page(
        request: Request, who: Account, *, form: Form | None = None, failed: int = 0,
        status: int = 200,
    ) -> Response:  # fmt: skip
        now = site.clock.now()
        async with site.pool.acquire() as conn:
            rows = await conn.fetch(
                "select c.*, k.headcount, k.admins, k.entitled_in, k.entitled_out, k.lapsed_in,"
                " k.unnamed, k.finished_at, (select started_at from chat_checks r"
                "   where r.chat_id = c.id and r.state = 'running') as checking_since,"
                " (select count(*) from removals r where r.chat_id = c.id and r.state = 'done'"
                "   and r.closed_at > $1) as removed_today,"
                " (select array_agg(p.id) from plan_chats pc join plans p on p.id = pc.plan_id"
                "   where pc.chat_id = c.id) as plan_ids from chats c"
                " left join lateral (select * from chat_checks k where k.chat_id = c.id"
                "   and k.state = 'done' order by k.id desc limit 1) k on true"
                " order by c.state, c.title, c.id",
                now - timedelta(days=1),
            )
            plans = {row["id"]: row for row in await conn.fetch("select * from plans")}
            book = await conn.fetchval("select value from facts where key = 'stars_checked_at'")
        return await site.page(
            request, "chats.html", who, status=status, rows=rows, plans=plans,
            book=datetime.fromisoformat(book) if book else None, form=form or Form(),
            failed=failed,
        )  # fmt: skip

    @router.get("/chats")
    async def chats(request: Request) -> Response:
        return await chats_page(request, await site.viewer(request))

    @router.post("/chats/{chat_id}/check")
    async def check(request: Request, chat_id: Id) -> Response:
        async with site.acting(request, back="/chats") as act:
            started = await start_check(act.conn, act.now, chat_id)
        return site.go("/chats", "checking" if started else "nothing_changed")

    @router.post("/chats/{chat_id}/limit")
    async def limit(request: Request, chat_id: Id) -> Response:
        try:
            async with site.acting(request, "owner", back="/chats") as act:
                value = act.form.number("limit", 1, 10000)
                act.form.check()
                old = await act.conn.fetchval(
                    "select removal_limit from chats where id = $1 for update", chat_id
                )
                if old is None:
                    raise NotFoundError
                await act.conn.execute(
                    "update chats set removal_limit = $2 where id = $1", chat_id, value
                )
                if old != value:
                    await journal(
                        act.conn, act.now, act.actor, "chat.limit", chat_id=chat_id,
                        changes={"limit": [old, value]},
                    )  # fmt: skip
        except InvalidFormError as error:
            who = await site.viewer(request)
            return await chats_page(request, who, form=error.form, failed=chat_id, status=422)
        return site.go("/chats", "saved")

    @router.post("/chats/{chat_id}/unlink")
    async def cut_off(request: Request, chat_id: Id) -> Response:
        async with site.acting(request, "owner", back="/chats") as act:
            done = await unlink(act.conn, act.now, chat_id, actor=act.actor)
        return site.go("/chats", "unlinked" if done else "nothing_changed")

    # --- terms -------------------------------------------------------------------------------

    async def terms_page(
        request: Request, who: Account, *, form: Form | None = None, status: int = 200
    ) -> Response:
        rows = await site.pool.fetch(
            "select t.*, (select count(*) from people p where p.terms_version = t.version)"
            " as agreed from terms t order by version desc limit 20"
        )
        if form is None:
            now_valid = rows[0] if rows else None
            form = Form(
                {
                    name: [now_valid[name].replace("\n", "\r\n")] if now_valid else [""]
                    for name in ("body_en", "body_uk")
                }
            )
        return await site.page(request, "terms.html", who, status=status, rows=rows, form=form)

    @router.get("/terms")
    async def terms(request: Request) -> Response:
        return await terms_page(request, await site.viewer(request))

    @router.post("/terms")
    async def add_terms(request: Request) -> Response:
        try:
            async with site.acting(request, "owner", back="/terms") as act:
                # Telegram shows at most 4096 characters in one message.
                english = act.form.text("body_en", 3500, shortest=20)
                ukrainian = act.form.text("body_uk", 3500, shortest=20)
                act.form.check()
                version = await act.conn.fetchval(
                    "insert into terms (body_en, body_uk, created_at) values ($1, $2, $3)"
                    " returning version",
                    english, ukrainian, act.now,
                )  # fmt: skip
                await journal(act.conn, act.now, act.actor, "terms.added", version=version)
        except InvalidFormError as error:
            who = await site.viewer(request)
            return await terms_page(request, who, form=error.form, status=422)
        return site.go("/terms", "terms_added")

    return router


def _plan_values(plan: dict[str, Any] | None) -> dict[str, list[str]]:
    if plan is None:
        return {
            "period": ["month"], "stars": ["300"], "trial_days": ["0"], "grace_days": ["3"],
            "position": ["0"], "active": ["on"], "recurring": ["on"], "days": ["90"],
        }  # fmt: skip
    values = {
        name: [str(plan[name])]
        for name in ("name_en", "name_uk", "about_en", "about_uk", "stars", "trial_days",
                     "grace_days", "position")
    }  # fmt: skip
    values["period"] = [{30: "month", 365: "year", None: "forever"}.get(plan["days"], "days")]
    values["days"] = [str(plan["days"] or 90)]
    for name in ("active", "recurring"):
        values[name] = ["on"] if plan[name] else [""]
    return values


def _end_of_day(form: Form, name: str, site: Site) -> datetime | None:
    try:
        chosen = datetime.strptime(form.raw(name), "%Y-%m-%d").date()  # noqa: DTZ007
    except ValueError:
        chosen = None
    if chosen is None or not 2000 <= chosen.year < 2100:
        form.fail(name, "date")
        return None
    return datetime.combine(chosen + timedelta(days=1), time(0), tzinfo=site.zone)
