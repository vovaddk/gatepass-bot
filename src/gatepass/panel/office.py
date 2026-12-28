"""Signing in, the overview, held removals, money, questions, the journal and the team."""

import re
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import Response

from gatepass import stats
from gatepass.access import lock_person, resolve_attention
from gatepass.db import Row, journal
from gatepass.i18n import LOCALES, as_locale
from gatepass.panel import auth
from gatepass.panel.auth import Account
from gatepass.panel.web import (
    THEMES,
    Form,
    Id,
    InvalidFormError,
    NotAllowedError,
    NotFoundError,
    Site,
)
from gatepass.payments import assign_payment
from gatepass.say import text
from gatepass.settle import decide_batch

PAGE = 50
KINDS = ("payment", "refund", "trial", "grant", "revoke")
WHERE = re.compile(r"/[a-z0-9/_-]{0,80}")


def page_number(request: Request) -> int:
    text = request.query_params.get("page", "1")
    return max(1, int(text)) if re.fullmatch(r"[0-9]{1,5}", text) else 1


def routes(site: Site) -> APIRouter:
    router = APIRouter()

    # --- the door ----------------------------------------------------------------------------

    @router.get("/login")
    async def login_page(request: Request) -> Response:
        if await auth.find_account(site.pool, site.clock.now(), site.token(request)):
            return site.go("/")
        return await site.page(request, "login.html", None)

    @router.post("/login")
    async def login(request: Request) -> Response:
        form = await site.form(request)
        try:
            token = await auth.log_in(
                site.pool, site.clock.now(), form.raw("login"), form.raw("password"),
                site.address(request),
            )  # fmt: skip
        except auth.TooManyTriesError:
            form.fail("login", "too_many")
            return await site.page(request, "login.html", None, status=429, form=form)
        if token is None:
            form.fail("login", "wrong")
            return await site.page(request, "login.html", None, status=401, form=form)
        # A session from before must not live on beside the new one.
        await auth.log_out(site.pool, site.token(request))
        response = site.go("/")
        response.set_cookie(
            site.cookie, token, max_age=int(auth.SESSION_LIFE.total_seconds()), path="/",
            httponly=True, secure=site.secure, samesite="lax",
        )  # fmt: skip
        return response

    @router.post("/logout")
    async def logout(request: Request) -> Response:
        await auth.log_out(site.pool, site.token(request))
        response = site.go("/login")
        response.delete_cookie(
            site.cookie, path="/", httponly=True, secure=site.secure, samesite="lax"
        )
        return response

    @router.post("/look")
    async def look(request: Request) -> Response:
        """The language and the theme. They belong to the browser until somebody signs in."""
        form = await site.form(request)
        back = form.raw("back")
        response = site.go(back if WHERE.fullmatch(back) and "//" not in back else "/")
        if form.raw("theme") in THEMES:
            site.keep(response, "theme", form.raw("theme"))
        if form.raw("lang") in LOCALES:
            site.keep(response, "lang", form.raw("lang"))
            who = await auth.find_account(site.pool, site.clock.now(), site.token(request))
            if who is not None:
                await site.pool.execute(
                    "update accounts set locale = $2 where id = $1", who.id, form.raw("lang")
                )
        return response

    # --- overview ----------------------------------------------------------------------------

    @router.get("/")
    async def overview(request: Request) -> Response:
        who = await site.viewer(request)
        now = site.clock.now()
        async with (
            site.pool.acquire() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            months = await stats.money_by_month(conn, now, site.zone)
            context: dict[str, Any] = {
                "months": months,
                "tallest": max(1, *(m.received for m in months)),
                "people": await stats.right_now(conn, now),
                "cohorts": await stats.retention(conn, now, site.zone),
                "ahead": await stats.ending_by_day(conn, now, site.zone),
                "leaving": await stats.leaving_soon(conn, now),
                "why": await stats.why_people_left(conn, now),
                "matters": await conn.fetch(
                    "select a.*, p.name, c.title from attention a"
                    " left join people p on p.id = (a.details->>'person_id')::bigint"
                    " left join chats c on c.id = (a.details->>'chat_id')::bigint"
                    " where a.resolved_at is null and a.kind <> 'support'"
                    " order by a.id limit 20"
                ),
                "plans": await conn.fetch("select * from plans order by position, id"),
                "set_up": await conn.fetchrow(
                    "select exists (select from chats where state = 'linked') as chats,"
                    " exists (select from plan_chats) as plans,"
                    " exists (select from terms) as terms,"
                    " exists (select from ledger) as people"
                ),
            }
        return await site.page(request, "overview.html", who, **context)

    @router.post("/attention/{matter_id}/close")
    async def close_matter(request: Request, matter_id: Id) -> Response:
        async with site.acting(request) as act:
            matter = await act.conn.fetchrow(
                "select key, kind from attention where id = $1 and resolved_at is null", matter_id
            )
            if matter is None or matter["kind"] in ("removals_held", "support"):
                raise NotFoundError
            if act.who.role != "owner" and matter["kind"].startswith("unmatched"):
                raise NotFoundError
            await resolve_attention(act.conn, act.now, matter["key"], act.actor)
            await journal(act.conn, act.now, act.actor, "attention.closed", kind=matter["kind"])
        return site.go("/", "closed")

    @router.post("/attention/{matter_id}/retry")
    async def retry_update(request: Request, matter_id: Id) -> Response:
        """Read an update once more that the bot could not handle."""
        async with site.acting(request, "owner") as act:
            matter = await act.conn.fetchrow(
                "update attention set resolved_at = $2, resolved_by = $3 where id = $1"
                " and resolved_at is null and kind = 'update_failed' returning details",
                matter_id, act.now, act.actor,
            )  # fmt: skip
            if matter is None:
                raise NotFoundError
            await act.conn.execute(
                "update inbox set state = 'new', attempts = 0, next_try_at = $2"
                " where seq = $1 and state = 'failed'",
                matter["details"]["seq"], act.now,
            )  # fmt: skip
            await journal(act.conn, act.now, act.actor, "update.retried", **matter["details"])
        return site.go("/", "retried")

    # --- removals ----------------------------------------------------------------------------

    @router.get("/removals")
    async def removals(request: Request) -> Response:
        who = await site.viewer(request)
        async with (
            site.pool.acquire() as conn,
            conn.transaction(isolation="repeatable_read", readonly=True),
        ):
            batches = await conn.fetch(
                "select b.*, c.title, c.removal_limit from batches b join chats c"
                " on c.id = b.chat_id where b.state = 'open' order by b.id"
            )
            held = await conn.fetch(
                "select r.id, r.batch_id, r.reason, r.created_at, p.id as person_id, p.name,"
                " p.username, (select max(a.leave_at) from access a join plan_chats pc"
                "   using (plan_id) where a.person_id = p.id and pc.chat_id = r.chat_id) as ended"
                " from removals r join people p on p.id = r.person_id"
                " where r.state = 'held' order by r.id"
            )
            page = page_number(request)
            past = await conn.fetch(
                "select r.*, p.name, c.title from removals r join people p on p.id = r.person_id"
                " join chats c on c.id = r.chat_id where r.state <> 'held'"
                " order by coalesce(r.closed_at, r.created_at) desc, r.id desc limit $1 offset $2",
                PAGE + 1, (page - 1) * PAGE,
            )  # fmt: skip
        groups = [(batch, [r for r in held if r["batch_id"] == batch["id"]]) for batch in batches]
        return await site.page(
            request, "removals.html", who, groups=groups, past=past[:PAGE], page=page,
            more=len(past) > PAGE,
        )  # fmt: skip

    @router.post("/removals/{batch_id}")
    async def decide(request: Request, batch_id: Id) -> Response:
        async with site.acting(request, "owner", back="/removals") as act:
            answer = act.form.choice("answer", ("remove", "keep"))
            seen = act.form.id("seen_up_to")
            act.form.check()
            count = await decide_batch(
                act.conn, act.now, batch_id, approve=answer == "remove", seen_up_to=seen,
                actor=act.actor,
            )  # fmt: skip
        if count is None:
            return site.go("/removals", "answered_before")
        return site.go("/removals", "removing" if answer == "remove" else "kept")

    # --- money -------------------------------------------------------------------------------

    async def payments_page(
        request: Request, who: Account, *, form: Form | None = None, status: int = 200
    ) -> Response:
        kind = request.query_params.get("kind", "")
        kinds = [kind] if kind in KINDS else list(KINDS)
        page = page_number(request)
        async with site.pool.acquire() as conn:
            rows = await conn.fetch(
                "select l.*, p.name, pl.name_en, pl.name_uk from ledger l"
                " join people p on p.id = l.person_id join plans pl on pl.id = l.plan_id"
                " where l.kind = any($1::text[])"
                " order by l.happened_at desc, l.id desc limit $2 offset $3",
                kinds, PAGE + 1, (page - 1) * PAGE,
            )  # fmt: skip
            unmatched = await conn.fetch(
                "select a.*, p.name from attention a left join people p"
                " on p.id = (a.details->>'person_id')::bigint"
                " where a.kind = 'unmatched_payment' and a.resolved_at is null order by a.id"
            )
            plans = await conn.fetch("select * from plans order by position, id")
        return await site.page(
            request, "payments.html", who, status=status, rows=rows[:PAGE], page=page,
            more=len(rows) > PAGE, kind=kind if kind in KINDS else "", kinds=KINDS,
            unmatched=unmatched, plans=plans, form=form or Form(),
        )  # fmt: skip

    @router.get("/payments")
    async def payments(request: Request) -> Response:
        return await payments_page(request, await site.viewer(request))

    @router.post("/payments/unmatched/{matter_id}")
    async def assign(request: Request, matter_id: Id) -> Response:
        try:
            async with site.acting(request, "owner", back="/payments") as act:
                plan_id = act.form.id("plan")
                plan = await act.conn.fetchrow("select * from plans where id = $1", plan_id)
                if plan is None:
                    act.form.fail("plan", "choice")
                act.form.check()
                assert plan is not None  # noqa: S101 - checked a line above
                details = await act.conn.fetchval(
                    "select details from attention where id = $1 and resolved_at is null"
                    " and kind = 'unmatched_payment'",
                    matter_id,
                )
                if details is None:
                    raise NotFoundError
                person = await lock_person(act.conn, details["person_id"])
                counted = await assign_payment(
                    act.conn, act.now, site.voice, person, charge_id=details["charge_id"],
                    stars=details["stars"], plan=plan,
                    happened_at=datetime.fromisoformat(details["happened_at"]),
                    actor=act.actor,
                )  # fmt: skip
                await resolve_attention(
                    act.conn, act.now, f"payment:{details['charge_id']}", act.actor
                )
                if counted:
                    await journal(
                        act.conn, act.now, act.actor, "payment.assigned", person_id=person["id"],
                        plan_id=plan_id, charge_id=details["charge_id"], stars=details["stars"],
                    )  # fmt: skip
        except InvalidFormError as error:
            who = await site.viewer(request)
            return await payments_page(request, who, form=error.form, status=422)
        return site.go("/payments", "assigned")

    # --- questions ---------------------------------------------------------------------------

    async def support_page(
        request: Request, who: Account, *, form: Form | None = None, failed: int = 0,
        status: int = 200,
    ) -> Response:  # fmt: skip
        async with site.pool.acquire() as conn:
            query = (
                "select s.*, p.name, p.username, p.blocked_at from support s"
                " join people p on p.id = s.person_id"
            )
            waiting = await conn.fetch(f"{query} where answered_at is null order by s.id limit 50")
            answered = await conn.fetch(
                f"{query} where answered_at is not null order by s.answered_at desc limit 30"
            )
        return await site.page(
            request, "support.html", who, status=status, open_questions=waiting,
            answered=answered, form=form or Form(), failed=failed,
        )  # fmt: skip

    @router.get("/support")
    async def support(request: Request) -> Response:
        return await support_page(request, await site.viewer(request))

    @router.post("/support/{question_id}")
    async def answer(request: Request, question_id: Id) -> Response:
        try:
            async with site.acting(request, back="/support") as act:
                body = act.form.text("answer", 2000)
                act.form.check()
                question = await act.conn.fetchrow(
                    "update support set answer = $2, answered_by = $3, answered_at = $4"
                    " where id = $1 and answered_at is null returning person_id",
                    question_id, body, act.actor, act.now,
                )  # fmt: skip
                if question is None:
                    return site.go("/support", "answered_before")
                person = await lock_person(act.conn, question["person_id"])
                await site.voice.send(
                    act.conn, act.now, person["id"],
                    text(as_locale(person["locale"]), "support.answer", body=body),
                    dedupe=f"answer:{question_id}",
                )  # fmt: skip
                await resolve_attention(act.conn, act.now, f"support:{question_id}", act.actor)
                await journal(
                    act.conn, act.now, act.actor, "support.answered", person_id=person["id"],
                    question=question_id,
                )  # fmt: skip
        except InvalidFormError as error:
            who = await site.viewer(request)
            return await support_page(request, who, form=error.form, failed=question_id, status=422)
        return site.go("/support", "answered")

    # --- the journal -------------------------------------------------------------------------

    @router.get("/journal")
    async def journal_page(request: Request) -> Response:
        who = await site.viewer(request)
        by = request.query_params.get("by", "")
        page = page_number(request)
        rows = await site.pool.fetch(
            "select j.*, p.name, c.title, pl.name_en, pl.name_uk from journal j"
            " left join people p on p.id = j.person_id left join chats c on c.id = j.chat_id"
            " left join plans pl on pl.id = j.plan_id"
            " where case $1 when 'people' then j.actor <> 'bot' when 'bot' then j.actor = 'bot'"
            " else true end order by j.id desc limit $2 offset $3",
            by, PAGE + 1, (page - 1) * PAGE,
        )  # fmt: skip
        return await site.page(
            request, "journal.html", who, rows=rows[:PAGE], page=page, more=len(rows) > PAGE,
            by=by if by in ("people", "bot") else "",
        )  # fmt: skip

    # --- the team ----------------------------------------------------------------------------

    async def team_page(
        request: Request, who: Account, *, form: Form | None = None, status: int = 200
    ) -> Response:
        accounts: list[Row] = await site.pool.fetch(
            "select id, login, role, disabled_at, created_at from accounts order by login"
        )
        return await site.page(
            request, "team.html", who, status=status, accounts=accounts, form=form or Form(),
            shortest=auth.SHORTEST_PASSWORD,
        )  # fmt: skip

    @router.get("/team")
    async def team(request: Request) -> Response:
        return await team_page(request, await site.viewer(request))

    def new_password(form: Form, name: str) -> str:
        password = form.raw(name)
        if not auth.SHORTEST_PASSWORD <= len(password) <= auth.LONGEST_PASSWORD:
            form.fail(name, "password")
        return password

    @router.post("/team")
    async def add_account(request: Request) -> Response:
        form = await site.form(request)
        if (await site.viewer(request)).role != "owner":
            raise NotAllowedError
        try:
            login = form.raw("login").strip().lower()
            if not auth.LOGIN_FORM.fullmatch(login):
                form.fail("login", "login")
            role = form.choice("role", auth.ROLES)
            password = new_password(form, "password")
            form.check()
            password_hash = await auth.hash_password(password)
            async with site.acting(request, "owner", back="/team", accounts=True) as act:
                created = await auth.create_account(
                    act.conn, act.now, login, password_hash,
                    "owner" if role == "owner" else "manager",
                    locale=act.who.locale, actor=act.actor,
                )  # fmt: skip
                if not created:
                    form.fail("login", "taken")
                    form.check()
        except InvalidFormError as error:
            who = await site.viewer(request)
            return await team_page(request, who, form=error.form, status=422)
        return site.go("/team", "account_added")

    @router.post("/team/{account_id}")
    async def edit_account(request: Request, account_id: Id) -> Response:
        try:
            async with site.acting(request, "owner", back="/team", accounts=True) as act:
                change = act.form.choice("change", ("owner", "manager", "disable", "enable"))
                act.form.check()
                found = await auth.change_account(
                    act.conn, act.now, account_id, actor=act.actor,
                    role="owner" if change == "owner" else "manager" if change == "manager"
                    else None,
                    disabled={"disable": True, "enable": False}.get(change),
                )  # fmt: skip
                if found is None:
                    raise NotFoundError
        except auth.LastOwnerError:
            return site.go("/team", "last_owner")
        return site.go("/team", "account_changed")

    @router.post("/password")
    async def change_password(request: Request) -> Response:
        form = await site.form(request)
        who = await site.viewer(request)
        try:
            password = new_password(form, "new_password")
            form.check()
            # A stolen session must not become a way to guess the password.
            tries = await auth.count_try(
                site.pool, site.clock.now(), who.login, site.address(request)
            )
            stored = await site.pool.fetchval(
                "select password_hash from accounts where id = $1", who.id
            )
            if not await auth.verify(stored, form.raw("password")[:1000]):
                form.fail("password", "wrong_password")
            form.check()
            password_hash = await auth.hash_password(password)
            # If somebody has changed this account in the meantime, its sessions have ended
            # and `acting` turns us away.
            async with site.acting(request, back="/team", accounts=True) as act:
                await auth.forget_tries(act.conn, tries)
                await auth.change_account(
                    act.conn, act.now, who.id, actor=act.actor, password_hash=password_hash
                )
        except auth.TooManyTriesError:
            form.fail("password", "too_many")
            return await team_page(request, who, form=form, status=429)
        except InvalidFormError as error:
            return await team_page(request, who, form=error.form, status=422)
        response = site.go("/login")
        response.delete_cookie(
            site.cookie, path="/", httponly=True, secure=site.secure, samesite="lax"
        )
        return response

    return router
