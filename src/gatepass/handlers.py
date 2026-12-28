"""What the bot does with each kind of update.

A handler only reads and writes the database, inside the transaction that marks the update as
done. Everything that has to be said to Telegram becomes a job.
"""

import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from functools import cache
from typing import Any

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotSubscriptionUpdated,
    CallbackQuery,
    ChatJoinRequest,
    ChatMemberUpdated,
    Message,
    PreCheckoutQuery,
    TelegramObject,
    User,
)

from gatepass import chats, members, shop
from gatepass.access import lock_person
from gatepass.db import Conn, Row
from gatepass.i18n import Safe, as_locale
from gatepass.outbox import enqueue
from gatepass.payments import Payment, record_payment, record_refund, subscription_changed
from gatepass.people import remember
from gatepass.say import Button, Keyboard, Voice, button, plan_title, text
from gatepass.settle import decide_batch, settle


class KnowThePerson(BaseMiddleware):
    """Write the sender down and lock them: one person is served one update at a time."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user: User | None = getattr(event, "from_user", None) or getattr(event, "user", None)
        if user is not None and not user.is_bot:
            conn: Conn = data["conn"]
            voice: Voice = data["voice"]
            await remember(
                conn, data["now"], user, default_locale=voice.default_locale,
            )  # fmt: skip
            data["person"] = await lock_person(conn, user.id)
        return await handler(event, data)


private = Router(name="private")
private.message.filter(F.chat.type == ChatType.PRIVATE)
money = Router(name="money")
gate = Router(name="gate")


# --- money ---------------------------------------------------------------------------------


@money.pre_checkout_query()
async def before_checkout(query: PreCheckoutQuery, conn: Conn, now: datetime, person: Row) -> None:
    await shop.check_out(
        conn, now, person, query_id=query.id, payload=query.invoice_payload,
        stars=query.total_amount, currency=query.currency,
    )  # fmt: skip


@money.message(F.successful_payment)
async def paid(message: Message, conn: Conn, now: datetime, voice: Voice, person: Row) -> None:
    payment = message.successful_payment
    if payment is None:
        return
    until = payment.subscription_expiration_date
    await record_payment(
        conn, now, voice, person,
        Payment(
            charge_id=payment.telegram_payment_charge_id, payload=payment.invoice_payload,
            stars=payment.total_amount, happened_at=message.date, source="update",
            paid_until=datetime.fromtimestamp(until, UTC) if until else None,
            starts_subscription=bool(payment.is_first_recurring),
        ),
    )  # fmt: skip


@money.message(F.refunded_payment)
async def refunded(message: Message, conn: Conn, now: datetime, voice: Voice) -> None:
    refund = message.refunded_payment
    if refund is None:
        return
    # The sender of this service message may be the bot itself. The chat is always the buyer.
    person = await lock_person(conn, message.chat.id)
    await record_refund(
        conn, now, voice, person, charge_id=refund.telegram_payment_charge_id,
        stars=refund.total_amount, happened_at=message.date, source="update", actor="telegram",
        payload=refund.invoice_payload,
    )  # fmt: skip


@money.subscription()
async def subscription(
    event: BotSubscriptionUpdated, conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    await subscription_changed(conn, now, voice, person, event.invoice_payload, event.state)


# --- chats ---------------------------------------------------------------------------------


@gate.my_chat_member()
async def own_status(update: ChatMemberUpdated, conn: Conn, now: datetime, voice: Voice) -> None:
    if update.chat.type == ChatType.PRIVATE:
        if update.new_chat_member.status == "kicked":
            await conn.execute(
                "update people set blocked_at = $2 where id = $1", update.from_user.id, now
            )
        return
    await chats.on_own_status(conn, now, voice, update)


@gate.chat_member()
async def member_changed(update: ChatMemberUpdated, conn: Conn, now: datetime, bot: Bot) -> None:
    await members.on_member_update(conn, now, update, bot.id)


@gate.chat_join_request()
async def join_requested(
    request: ChatJoinRequest, conn: Conn, now: datetime, bot: Bot, voice: Voice
) -> None:
    await members.on_join_request(conn, now, request, bot.id, voice.default_locale)


# --- conversation --------------------------------------------------------------------------


@private.message(CommandStart())
async def start(message: Message, conn: Conn, now: datetime, voice: Voice, person: Row) -> None:
    await _await(conn, person, None)
    locale = as_locale(person["locale"])
    if not await shop.on_sale(conn):
        await voice.tell(conn, now, person, "hello.closed", name=person["name"])
        return
    await voice.tell(
        conn, now, person, "hello", name=person["name"],
        keyboard=[
            [button(locale, "button.plans", "plans")],
            [button(locale, "button.access", "access")],
        ],
    )  # fmt: skip


@private.message(Command("help"))
async def show_help(message: Message, conn: Conn, now: datetime, voice: Voice, person: Row) -> None:
    await voice.tell(conn, now, person, "help")


@private.message(Command("plans"))
async def plans_command(
    message: Message, conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    await _await(conn, person, None)
    body, keyboard = await _plans(conn, person)
    await voice.send(conn, now, person["id"], body, keyboard=keyboard)


@private.callback_query(F.data == "plans")
async def plans_button(
    query: CallbackQuery, conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    body, keyboard = await _plans(conn, person)
    await _show(conn, now, voice, query, person, body, keyboard)


async def _plans(conn: Conn, person: Row) -> tuple[str, Keyboard]:
    locale = as_locale(person["locale"])
    plans = await shop.on_sale(conn)
    if not plans:
        return text(locale, "hello.closed", name=person["name"]), []
    return text(locale, "plans"), [
        [
            button(
                locale, "row.recurring" if plan["recurring"] else "row.days",
                f"plan:{plan['id']}", title=plan_title(plan, locale), stars=plan["stars"],
            )
        ]
        for plan in plans
    ]  # fmt: skip


@private.callback_query(F.data.regexp(r"^plan:(\d+)$").as_("match"))
async def plan_card(
    query: CallbackQuery, match: re.Match[str], conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    locale = as_locale(person["locale"])
    plan = await shop.find_plan(conn, int(match[1]))
    if plan is None:
        await _show(conn, now, voice, query, person, text(locale, "plan.gone"), [])
        return
    promo = await shop.find_promo(conn, now, person["id"], person["promo_code"])
    offer = shop.quote(plan, promo)
    if plan["recurring"]:
        price = text(locale, "plan.price.recurring", stars=plan["stars"])
    elif plan["days"] is None:
        price = text(locale, "plan.price.forever", stars=plan["stars"])
    else:
        price = text(locale, "plan.price.days", n=plan["days"], stars=plan["stars"])
    extra = ""
    if offer.promo is not None:
        effect = (
            text(locale, "plan.promo.percent", amount=offer.promo["amount"], stars=offer.stars)
            if offer.promo["effect"] == "percent"
            else text(locale, "plan.promo.days", n=offer.promo["amount"])
        )
        extra = text(locale, "plan.promo", code=offer.promo["code"], effect=Safe(effect))
    body = text(
        locale, "plan", title=plan_title(plan, locale), about=plan[f"about_{locale}"],
        price=Safe(price), extra=Safe(extra),
        chats=Safe(
            text(locale, "plan.chats", chats=", ".join(await shop.chat_titles(conn, plan["id"])))
        ),
    )  # fmt: skip
    pay = "button.subscribe" if plan["recurring"] else "button.pay"
    rows: list[list[Button]] = [[button(locale, pay, f"buy:{plan['id']}", stars=offer.stars)]]
    if await shop.may_try(conn, person["id"], plan):
        rows.append([button(locale, "button.trial", f"try:{plan['id']}", n=plan["trial_days"])])
    if offer.promo is None:
        rows.append([button(locale, "button.promo", "promo")])
    rows.append([button(locale, "button.back", "plans")])
    await _show(conn, now, voice, query, person, body, rows)


@private.callback_query(F.data.regexp(r"^(buy|try):(\d+)$").as_("match"))
async def buy_or_try(
    query: CallbackQuery, match: re.Match[str], conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    locale = as_locale(person["locale"])
    plan = await shop.find_plan(conn, int(match[2]))
    if plan is None:
        await _show(conn, now, voice, query, person, text(locale, "plan.gone"), [])
        return
    if not await shop.has_agreed(conn, person):
        terms = await shop.current_terms(conn)
        assert terms is not None  # noqa: S101 - has_agreed is true without terms
        action = f"agree:{terms['version']}:{match[1]}:{plan['id']}"
        await _answer(conn, now, query)
        await voice.tell(
            conn, now, person, "terms.ask", version=terms["version"], body=terms[f"body_{locale}"],
            keyboard=[[button(locale, "button.agree", action)]],
        )  # fmt: skip
        return
    await _go(conn, now, voice, query, person, match[1], plan)


@private.callback_query(F.data.regexp(r"^agree:(\d+):(buy|try):(\d+)$").as_("match"))
async def agree(
    query: CallbackQuery, match: re.Match[str], conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    terms = await shop.current_terms(conn)
    plan = await shop.find_plan(conn, int(match[3]))
    if plan is None or terms is None or terms["version"] != int(match[1]):
        await _answer(conn, now, query, text(as_locale(person["locale"]), "stale_button"))
        return
    await conn.execute(
        "update people set terms_version = $2, terms_at = $3 where id = $1",
        person["id"], terms["version"], now,
    )  # fmt: skip
    await _go(conn, now, voice, query, person, match[2], plan)


async def _go(
    conn: Conn, now: datetime, voice: Voice, query: CallbackQuery, person: Row, what: str, plan: Row
) -> None:
    locale = as_locale(person["locale"])
    if what == "try":
        started = await shop.start_trial(conn, now, voice, person, plan)
        await _answer(conn, now, query, None if started else text(locale, "trial.used"))
        return
    owned = await conn.fetchval(
        "select forever from access where person_id = $1 and plan_id = $2",
        person["id"], plan["id"],
    )  # fmt: skip
    if owned:
        await _answer(conn, now, query, text(locale, "checkout.forever"))
        return
    await shop.open_order(conn, now, person, plan)
    await _answer(conn, now, query)


@private.message(Command("access"))
async def access_command(
    message: Message, conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    await _tell_access(conn, now, voice, person)


@private.callback_query(F.data == "access")
async def access_button(
    query: CallbackQuery, conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    await _answer(conn, now, query)
    await _tell_access(conn, now, voice, person)


async def _tell_access(conn: Conn, now: datetime, voice: Voice, person: Row) -> None:
    locale = as_locale(person["locale"])
    rows = await conn.fetch(
        "select p.*, a.until, a.leave_at, a.forever, (select s.state from subscriptions s"
        " where s.person_id = a.person_id and s.plan_id = a.plan_id"
        " order by s.updated_at desc limit 1) as renewal"
        " from access a join plans p on p.id = a.plan_id"
        " where a.person_id = $1 and (a.forever or a.leave_at > $2) order by p.position, p.id",
        person["id"], now,
    )  # fmt: skip
    if not rows:
        await voice.tell(
            conn, now, person, "access.none",
            keyboard=[[button(locale, "button.plans", "plans")]],
        )  # fmt: skip
        return
    lines = [text(locale, "access.title"), ""]
    keyboard: Keyboard = []
    for row in rows:
        title = plan_title(row, locale)
        if row["forever"]:
            lines.append(text(locale, "access.row.forever", title=title))
            continue
        until, leave = voice.when(row["until"], locale), voice.when(row["leave_at"], locale)
        key = "access.row" if now < row["until"] else "access.row.grace"
        lines.append(text(locale, key, title=title, until=until, leave=leave))
        note = {"active": "renews", "canceled": "canceled", "failed": "failed"}.get(row["renewal"])
        if note:
            lines.append(text(locale, f"access.{note}"))
        if row["renewal"] != "active" and row["active"]:
            keyboard.append([button(locale, "button.renew", f"plan:{row['id']}")])
    coming = await settle(conn, now, person["id"], reason="access ended", invite=True)
    if not coming:
        lines += ["", text(locale, "access.inside")]
    await voice.send(conn, now, person["id"], "\n".join(lines), keyboard=keyboard)


@private.message(Command("promo"))
@private.callback_query(F.data == "promo")
async def promo(
    event: Message | CallbackQuery, conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    if isinstance(event, CallbackQuery):
        await _answer(conn, now, event)
    elif event.text and len(event.text.split()) > 1:
        await _use_code(conn, now, voice, person, event.text.split()[1])
        return
    await _await(conn, person, "promo")
    await voice.tell(conn, now, person, "promo.ask")


async def _use_code(conn: Conn, now: datetime, voice: Voice, person: Row, raw: str) -> None:
    await _await(conn, person, None)
    code = raw.strip().upper()[:24]
    found = await shop.find_promo(conn, now, person["id"], code)
    if found is None:
        await voice.tell(conn, now, person, "promo.bad")
        return
    await conn.execute("update people set promo_code = $2 where id = $1", person["id"], code)
    await voice.tell(conn, now, person, "promo.kept", code=code)
    if found["effect"] == "percent" and any(p["recurring"] for p in await shop.on_sale(conn)):
        await voice.tell(conn, now, person, "promo.not_recurring")


@private.message(Command("terms"))
async def terms_command(
    message: Message, conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    terms = await shop.current_terms(conn)
    if terms is not None:
        body = terms[f"body_{as_locale(person['locale'])}"]
        await voice.tell(conn, now, person, "terms", version=terms["version"], body=body)


@private.message(Command("paysupport", "support"))
async def support(message: Message, conn: Conn, now: datetime, voice: Voice, person: Row) -> None:
    words = (message.text or "").split(maxsplit=1)
    if len(words) == 2:
        await shop.ask_support(conn, now, voice, person, words[1])
        return
    await _await(conn, person, "support")
    await voice.tell(conn, now, person, "support.ask")


@private.message(Command("language"))
async def language(message: Message, conn: Conn, now: datetime, voice: Voice, person: Row) -> None:
    await voice.tell(
        conn, now, person, "language",
        keyboard=[
            [{"text": "English", "callback_data": "lang:en"}],
            [{"text": "Українська", "callback_data": "lang:uk"}],
        ],
    )  # fmt: skip


@private.callback_query(F.data.regexp(r"^lang:(en|uk)$").as_("match"))
async def set_language(
    query: CallbackQuery, match: re.Match[str], conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    await conn.execute("update people set locale = $2 where id = $1", person["id"], match[1])
    await _answer(conn, now, query)
    await voice.tell(conn, now, await lock_person(conn, person["id"]), "language.set")


@private.callback_query(F.data.regexp(r"^batch:(ok|no):(\d+):(\d+)$").as_("match"))
async def answer_batch(
    query: CallbackQuery, match: re.Match[str], conn: Conn, now: datetime, voice: Voice, person: Row
) -> None:
    locale = as_locale(person["locale"])
    if person["id"] not in voice.owners:
        await _answer(conn, now, query)
        return
    approve = match[1] == "ok"
    people = await decide_batch(
        conn, now, int(match[2]), approve=approve, seen_up_to=int(match[3]),
        actor=f"tg:{person['id']}",
    )  # fmt: skip
    if people is None:
        body = text(locale, "owner.batch.closed")
    elif approve:
        body = text(locale, "owner.batch.approved", n=people)
    else:
        body = text(locale, "owner.batch.dismissed")
    await _show(conn, now, voice, query, person, body, [])


@private.message(F.text & ~F.text.startswith("/"))
async def words(message: Message, conn: Conn, now: datetime, voice: Voice, person: Row) -> None:
    body = message.text or ""
    if person["awaiting"] == "promo":
        await _use_code(conn, now, voice, person, body)
    elif person["awaiting"] == "support":
        await _await(conn, person, None)
        await shop.ask_support(conn, now, voice, person, body)
    else:
        await voice.tell(conn, now, person, "help")


@private.callback_query()
async def unknown_button(query: CallbackQuery, conn: Conn, now: datetime, person: Row) -> None:
    await _answer(conn, now, query, text(as_locale(person["locale"]), "stale_button"))


async def _await(conn: Conn, person: Row, what: str | None) -> None:
    await conn.execute("update people set awaiting = $2 where id = $1", person["id"], what)


async def _answer(conn: Conn, now: datetime, query: CallbackQuery, body: str | None = None) -> None:
    await enqueue(
        conn, now, "answer_callback", lane=f"callback:{query.id}", urgent=True,
        key=f"callback:{query.id}", data={"id": query.id, "text": body},
    )  # fmt: skip


async def _show(
    conn: Conn, now: datetime, voice: Voice, query: CallbackQuery, person: Row, body: str,
    keyboard: Keyboard,
) -> None:  # fmt: skip
    """Change the message with the pressed button instead of sending one more."""
    await _answer(conn, now, query)
    if not isinstance(query.message, Message):
        await voice.send(conn, now, person["id"], body, keyboard=keyboard)
        return
    await enqueue(
        conn, now, "edit", lane=f"person:{person['id']}", person_id=person["id"],
        data={"to": person["id"], "message": query.message.message_id, "text": body,
              "keyboard": keyboard},
    )  # fmt: skip


@cache
def build_dispatcher() -> Dispatcher:
    """The routers belong to this module, so there is one dispatcher for the whole process."""
    dispatcher = Dispatcher()
    know = KnowThePerson()
    for observer in (
        dispatcher.message,
        dispatcher.callback_query,
        dispatcher.pre_checkout_query,
        dispatcher.subscription,
    ):
        observer.outer_middleware(know)
    dispatcher.include_routers(money, gate, private)
    return dispatcher
