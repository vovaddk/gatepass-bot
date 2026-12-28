"""What each job does. Every job may be repeated, also after a reply from Telegram was lost."""

import logging
from datetime import timedelta

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import (
    AnswerCallbackQuery,
    AnswerPreCheckoutQuery,
    ApproveChatJoinRequest,
    CreateChatInviteLink,
    CreateInvoiceLink,
    DeclineChatJoinRequest,
    EditMessageText,
    EditUserStarSubscription,
    RefundStarPayment,
    RevokeChatInviteLink,
    SendInvoice,
    SendMessage,
    UnbanChatMember,
)
from aiogram.types import InlineKeyboardMarkup, LabeledPrice, LinkPreviewOptions

from gatepass import members
from gatepass.access import may_be_in, may_enter
from gatepass.db import Conn, journal
from gatepass.i18n import as_locale
from gatepass.outbox import enqueue
from gatepass.payments import record_refund
from gatepass.say import Keyboard, button, plain, text
from gatepass.settle import ask_for_stars, close_if_empty, settle, stars_checked_at
from gatepass.worker import ChatGoneError, NotYetError, Work, handles

log = logging.getLogger(__name__)

SUBSCRIPTION_PERIOD = 30 * 24 * 60 * 60
BOOK_IS_FRESH = timedelta(hours=1)
NO_PREVIEW = LinkPreviewOptions(is_disabled=True)


def markup(keyboard: Keyboard | None) -> InlineKeyboardMarkup | None:
    if not keyboard:
        return None
    return InlineKeyboardMarkup.model_validate({"inline_keyboard": keyboard})


@handles("message")
async def send_message(work: Work) -> None:
    await work.call(
        SendMessage(
            chat_id=work.data["to"],
            text=work.data["text"],
            parse_mode="HTML",
            reply_markup=markup(work.data.get("keyboard")),
            link_preview_options=NO_PREVIEW,
        )
    )


@handles("edit")
async def edit_message(work: Work) -> None:
    try:
        await work.call(
            EditMessageText(
                chat_id=work.data["to"],
                message_id=work.data["message"],
                text=work.data["text"],
                parse_mode="HTML",
                reply_markup=markup(work.data.get("keyboard")),
                link_preview_options=NO_PREVIEW,
            )
        )
    except TelegramBadRequest as error:
        if "not modified" not in error.message:
            await send_message(work)


@handles("answer_callback")
async def answer_callback(work: Work) -> None:
    await work.call(AnswerCallbackQuery(callback_query_id=work.data["id"], text=work.data["text"]))


@handles("answer_checkout")
async def answer_checkout(work: Work) -> None:
    refusal = work.data["refusal"]
    await work.call(
        AnswerPreCheckoutQuery(
            pre_checkout_query_id=work.data["id"], ok=refusal is None, error_message=refusal
        )
    )


@handles("invoice")
async def send_invoice(work: Work) -> None:
    """A one-time purchase is a message with a Pay button. A subscription must be a link."""
    order = work.data
    price = [LabeledPrice(label=order["title"], amount=order["stars"])]
    if not order["recurring"]:
        await work.call(
            SendInvoice(
                chat_id=work.job.person_id or 0,
                title=order["title"],
                description=order["about"],
                payload=order["payload"],
                provider_token="",
                currency="XTR",
                prices=price,
            )
        )
        return
    url = await work.call(
        CreateInvoiceLink(
            title=order["title"],
            description=order["about"],
            payload=order["payload"],
            provider_token="",
            currency="XTR",
            prices=price,
            subscription_period=SUBSCRIPTION_PERIOD,
        )
    )
    async with work.step() as conn:
        locale = as_locale(work.person["locale"])
        await work.voice.tell(
            conn, work.clock.now(), work.person, "subscribe",
            title=order["title"], stars=order["stars"],
            keyboard=[[{"text": plain(locale, "button.subscribe", stars=order["stars"]),
                        "url": url}]],
        )  # fmt: skip
        await work.done(conn)


@handles("make_link")
async def make_link(work: Work) -> None:
    now = work.clock.now()
    async with work.step() as conn:
        member = await members.known(conn, work.person["id"], work.chat["id"])
        has_link = member and member["link"] and member["link_expires_at"] > now
        if has_link or not await may_enter(conn, work.person["id"], work.chat["id"], now):
            await work.done(conn, "dropped", "no link needed")
            return
    expires = now + timedelta(days=work.tools.invite_days)
    created = await work.call(
        CreateChatInviteLink(
            chat_id=work.chat["telegram_id"],
            name=f"gatepass {work.person['id']}",
            expire_date=int(expires.timestamp()),
            creates_join_request=True,
        )
    )
    try:
        async with work.step() as conn:
            now = work.clock.now()
            if await may_enter(conn, work.person["id"], work.chat["id"], now):
                await members.keep_link(
                    conn, now, work.person["id"], work.chat["id"], created.invite_link, expires
                )
            else:
                await _forget_link(work, conn, created.invite_link)
            await work.done(conn)
    except ChatGoneError:
        # The chat was unlinked while Telegram was making the link. Nobody gets to see it.
        async with work.tools.pool.acquire() as conn:
            await _forget_link(work, conn, created.invite_link)
        raise


async def _forget_link(work: Work, conn: Conn, link: str) -> None:
    await enqueue(
        conn, work.clock.now(), "revoke_link", lane="cleanup",
        data={"chat": work.chat["telegram_id"], "link": link},
    )  # fmt: skip


@handles("revoke_link")
async def revoke_link(work: Work) -> None:
    await work.call(RevokeChatInviteLink(chat_id=work.data["chat"], invite_link=work.data["link"]))


@handles("pass")
async def send_pass(work: Work) -> None:
    now = work.clock.now()
    async with work.step() as conn:
        links = await members.open_links(conn, work.person["id"], now)
        if not links:
            await work.done(conn, "dropped", "no links to send")
            return
    locale = as_locale(work.person["locale"])
    await work.call(
        SendMessage(
            chat_id=work.person["id"],
            text=text(locale, work.data["greeting"]),
            parse_mode="HTML",
            protect_content=True,
            link_preview_options=NO_PREVIEW,
            reply_markup=markup(
                [
                    [{"text": plain(locale, "button.join", chat=row["title"]), "url": row["link"]}]
                    for row in links
                ]
            ),
        )
    )


@handles("answer_join")
async def answer_join(work: Work) -> None:
    """Let a person in, or not. The right is checked at the last moment, not when they asked."""
    now = work.clock.now()
    async with work.step() as conn:
        person_id, chat = work.person["id"], work.chat
        welcome = await may_enter(conn, person_id, chat["id"], now)
        if not welcome and not work.data["ours"]:
            # Somebody else's invitation link: the decision belongs to the administrators.
            await work.done(conn, "dropped", "not our link")
            return
    target = {"chat_id": chat["telegram_id"], "user_id": person_id}
    if not welcome:
        await _decline(work, target)
        return
    try:
        await work.call(ApproveChatJoinRequest(**target))
    except TelegramBadRequest as error:
        # The request is gone: a repeated attempt, or an administrator was faster.
        if await work.presence(chat["telegram_id"], person_id) not in ("in", "admin"):
            async with work.step() as conn:
                await work.done(conn, "dropped", work.tools.redact(error))
            return
    async with work.step() as conn:
        now = work.clock.now()
        await members.entered(conn, now, person_id, chat["id"])
        await journal(conn, now, "bot", "member.let_in", person_id=person_id, chat_id=chat["id"])
        # The money may have gone back while Telegram was opening the door.
        await settle(conn, now, person_id, reason="refund while joining")
        await work.done(conn)


async def _decline(work: Work, target: dict[str, int]) -> None:
    locale = as_locale(work.person["locale"])
    if work.data["explain"]:
        # Telegram lets a bot write to a stranger only until the request is answered.
        try:
            await work.call(
                SendMessage(
                    chat_id=work.data["reply_to"],
                    text=text(locale, "join.declined", chat=work.chat["title"]),
                    parse_mode="HTML",
                    reply_markup=markup(
                        [[{"text": plain(locale, "button.plans"), "callback_data": "plans"}]]
                    ),
                )
            )
        except (TelegramBadRequest, TelegramForbiddenError) as error:
            log.info("no explanation for the declined request: %s", work.tools.redact(error))
    try:
        await work.call(DeclineChatJoinRequest(**target))
    except TelegramBadRequest as error:
        if "REQUESTER_MISSING" not in error.message:
            raise
    async with work.step() as conn:
        now = work.clock.now()
        await journal(
            conn, now, "bot", "member.declined",
            person_id=work.person["id"], chat_id=work.chat["id"],
        )  # fmt: skip
        # They may have paid while we were saying no.
        await settle(conn, now, work.person["id"], reason="declined", invite=True)
        await work.done(conn)


@handles("remove")
async def remove_member(work: Work) -> None:
    """Take a person out of a chat, unless something has changed.

    `unbanChatMember` without `only_if_banned` removes a member and leaves them free to come
    back. It is one call, so there is no moment when a lost reply leaves a person banned.
    """
    removal_id = work.data["removal"]
    async with work.step() as conn:
        state = await conn.fetchval("select state from removals where id = $1", removal_id)
        if state != "queued" and work.job.attempts == 1:
            await work.done(conn, "dropped", f"removal is {state}")
            return
    now = work.clock.now()
    if now - work.job.created_at > BOOK_IS_FRESH:
        # This job is older than a break in the work of the bot. Whatever was paid meanwhile
        # has to be known before anybody is taken out.
        async with work.tools.pool.acquire() as conn:
            checked_at = await stars_checked_at(conn)
            if checked_at is None or now - checked_at > BOOK_IS_FRESH:
                await ask_for_stars(conn, now)
                raise NotYetError("the book of payments has to be read first")
    target = {"chat_id": work.chat["telegram_id"], "user_id": work.person["id"]}
    presence = await work.presence(target["chat_id"], target["user_id"])

    async with work.step() as conn:
        now = work.clock.now()
        person_id, chat_id = work.person["id"], work.chat["id"]
        entitled = await may_be_in(conn, person_id, chat_id, now)
        member = await members.known(conn, person_id, chat_id)
        # Somebody who left while the owner was thinking may have been added by hand since.
        ours = member is not None and member["managed"]
        state = await conn.fetchval("select state from removals where id = $1", removal_id)
        if entitled or not ours or state != "queued" or presence != "in":
            # Paid in time, called off, already outside, or an administrator by now.
            await members.seen(conn, now, person_id, chat_id, presence)
            await members.close_removal(
                conn, now, removal_id, "done" if presence == "out" else "dropped", presence
            )
            # An earlier attempt whose reply was lost may have removed a person who then paid.
            await settle(
                conn, now, person_id, reason="checked before removal",
                invite=work.job.attempts > 1, greeting="pass.back",
            )  # fmt: skip
            await work.done(conn, "dropped", f"entitled={entitled} ours={ours} presence={presence}")
            return

    await work.call(UnbanChatMember(**target))

    async with work.step() as conn:
        now = work.clock.now()
        await members.seen(conn, now, person_id, chat_id, "out")
        await members.close_removal(conn, now, removal_id, "done", "")
        await journal(conn, now, "bot", "member.removed", person_id=person_id, chat_id=chat_id)
        back = await settle(
            conn, now, person_id, reason="paid while being removed", invite=True,
            greeting="pass.back",
        )  # fmt: skip
        if not back:
            await work.voice.tell(
                conn, now, work.person, "removed", chat=work.chat["title"],
                dedupe=f"removed:{removal_id}",
            )  # fmt: skip
        await work.done(conn)


@handles("refund")
async def refund(work: Work) -> None:
    charge_id = work.data["charge_id"]
    try:
        await work.call(
            RefundStarPayment(user_id=work.job.person_id or 0, telegram_payment_charge_id=charge_id)
        )
    except TelegramBadRequest as error:
        # Our earlier attempt got through and only the reply was lost.
        if "ALREADY_REFUNDED" not in error.message:
            raise
    async with work.step() as conn:
        now = work.clock.now()
        await record_refund(
            conn, now, work.voice, work.person, charge_id=charge_id,
            stars=work.data["stars"], happened_at=now, source="panel", actor=work.data["actor"],
        )  # fmt: skip
        await work.done(conn)


@handles("stop_subscription")
async def stop_subscription(work: Work) -> None:
    await work.call(
        EditUserStarSubscription(
            user_id=work.job.person_id or 0,
            telegram_payment_charge_id=work.data["charge_id"],
            is_canceled=True,
        )
    )


@handles("ask_owner")
async def ask_owner(work: Work) -> None:
    """Show the owners how many people would leave, and let them decide."""
    batch_id = work.data["batch"]
    async with work.step() as conn:
        now = work.clock.now()
        batch = await conn.fetchrow(
            "select c.title, c.removal_limit, b.reason, count(r.id) as people, max(r.id) as newest"
            " from batches b join chats c on c.id = b.chat_id"
            " join removals r on r.batch_id = b.id and r.state = 'held'"
            " where b.id = $1 and b.state = 'open' group by c.id, b.id",
            batch_id,
        )
        if batch is None:
            await close_if_empty(conn, now, batch_id)
            await work.done(conn, "dropped", "nobody is waiting any more")
            return
        for owner in work.voice.owners:
            locale = as_locale(
                await conn.fetchval("select locale from people where id = $1", owner),
                work.voice.default_locale,
            )
            choice = f"{batch_id}:{batch['newest']}"
            await enqueue(
                conn, now, "message", lane=f"owner:{owner}",
                data={
                    "to": owner,
                    "text": text(
                        locale, f"owner.batch.{batch['reason']}", n=batch["people"],
                        chat=batch["title"], limit=batch["removal_limit"],
                    ),
                    "keyboard": [
                        [button(locale, "owner.batch.dismiss", f"batch:no:{choice}")],
                        [button(locale, "owner.batch.approve", f"batch:ok:{choice}",
                                n=batch["people"])],
                    ],
                },
            )  # fmt: skip
        await work.done(conn)
