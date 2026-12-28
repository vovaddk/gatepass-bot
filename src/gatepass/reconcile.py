"""Compare the ledger with what Telegram shows.

The Bot API has no list of members. A bot can ask how many people are in a chat, who the
administrators are, and what one person it already knows is doing there. So the check can say
"17 people here are unknown to me" but never who they are.
"""

from datetime import datetime
from typing import Any

from aiogram.methods import (
    GetChatAdministrators,
    GetChatMemberCount,
    TelegramMethod,
)
from aiogram.types import StarTransaction, TransactionPartnerUser

from gatepass import members
from gatepass.access import ENTITLED, lock_person
from gatepass.db import Conn, Row, get_fact, journal, set_fact
from gatepass.outbox import enqueue
from gatepass.payments import Payment, record_payment, record_refund
from gatepass.people import remember
from gatepass.settle import LAPSED, settle
from gatepass.worker import Work, handles

PAGE = 100


class GetRawStarTransactions(TelegramMethod[dict[str, Any]]):
    """`getStarTransactions` without reading the content.

    Telegram adds new kinds of transactions. One that aiogram does not know yet would hide a
    whole page of payments, so only the lines about our own invoices are read.
    """

    __returning__ = dict[str, Any]
    __api_method__ = "getStarTransactions"

    offset: int
    limit: int


async def start_check(conn: Conn, now: datetime, chat_id: int) -> int | None:
    """Ask about everyone we know in this chat, one by one, behind the more urgent work."""
    link_no = await conn.fetchval(
        "select link_no from chats where id = $1 and state = 'linked' for share", chat_id
    )
    if link_no is None:
        return None
    check_id: int | None = await conn.fetchval(
        "insert into chat_checks (chat_id, state, started_at) values ($1, 'running', $2)"
        " on conflict do nothing returning id",
        chat_id, now,
    )  # fmt: skip
    if check_id is None:
        return None
    people = await conn.fetch(
        f"select person_id from memberships where chat_id = $1"  # noqa: S608 - a constant
        f" union {ENTITLED} order by 1",
        chat_id, now,
    )  # fmt: skip
    lane = f"check:{chat_id}"
    for row in people:
        await enqueue(
            conn, now, "check_member", lane=lane, person_id=row["person_id"], chat_id=chat_id,
            link_no=link_no,
        )  # fmt: skip
    await enqueue(
        conn, now, "finish_check", lane=lane, chat_id=chat_id, link_no=link_no,
        data={"check": check_id},
    )  # fmt: skip
    return check_id


@handles("check_member")
async def check_member(work: Work) -> None:
    async with work.step():
        target = (work.chat["telegram_id"], work.person["id"])
    asked_at = work.clock.now()
    presence = await work.presence(*target)
    async with work.step() as conn:
        now = work.clock.now()
        await members.seen(conn, asked_at, work.person["id"], work.chat["id"], presence)
        await settle(conn, now, work.person["id"], reason="access ended")
        await work.done(conn)


@handles("finish_check")
async def finish_check(work: Work) -> None:
    async with work.step():
        chat_id, telegram_id = work.chat["id"], work.chat["telegram_id"]
    headcount = await work.call(GetChatMemberCount(chat_id=telegram_id))
    admins = await work.call(GetChatAdministrators(chat_id=telegram_id, return_bots=True))
    admin_ids = [admin.user.id for admin in admins]
    async with work.step() as conn:
        now = work.clock.now()
        numbers = await conn.fetchrow(
            f"with entitled as ({ENTITLED})"  # noqa: S608 - constants of this package
            " select count(*) filter (where m.presence = 'in' and e.person_id is not null)"
            "   as entitled_in,"
            " count(*) filter (where e.person_id is not null and m.presence is distinct from"
            "   'in' and m.presence is distinct from 'admin') as entitled_out,"
            f" (select count(*) from ({LAPSED}) lapsed) as lapsed_in,"
            " count(*) filter (where m.presence = 'in' and m.person_id <> all($3)) as known_in"
            " from (select * from memberships where chat_id = $1) m"
            " full join entitled e using (person_id)",
            chat_id, now, admin_ids,
        )  # fmt: skip
        assert numbers is not None  # noqa: S101 - an aggregate always returns a row
        await conn.execute(
            "update chat_checks set state = 'done', finished_at = $2, headcount = $3,"
            " admins = $4, entitled_in = $5, entitled_out = $6, lapsed_in = $7, unnamed = $8"
            " where id = $1 and state = 'running'",
            work.data["check"], now, headcount, len(admin_ids), numbers["entitled_in"],
            numbers["entitled_out"], numbers["lapsed_in"],
            max(0, headcount - len(admin_ids) - numbers["known_in"]),
        )  # fmt: skip
        await work.done(conn)


async def _stars_offset(work: Work) -> int:
    async with work.tools.pool.acquire() as conn:
        return int(await get_fact(conn, "stars_offset") or 0)


@handles("read_stars")
async def read_stars(work: Work) -> None:
    """Read Telegram's book of payments from the place where we stopped.

    This is the only way to learn about a payment whose update was lost: Telegram keeps
    updates for 24 hours. The payment id is the same, so nothing is counted twice.
    """
    offset = await _stars_offset(work)
    # The page must have been read after this moment to prove that nothing is missing.
    asked_at = work.clock.now()
    answer = await work.call(GetRawStarTransactions(offset=offset, limit=PAGE))
    page = answer["transactions"]
    for line in page:
        incoming = "source" in line
        about = line.get("source") or line.get("receiver") or {}
        if about.get("type") != "user" or about.get("transaction_type") != "invoice_payment":
            continue
        item = StarTransaction.model_validate(line)
        partner = item.source or item.receiver
        assert isinstance(partner, TransactionPartnerUser)  # noqa: S101 - its type is "user"
        async with work.tools.pool.acquire() as conn, conn.transaction():
            now = work.clock.now()
            await remember(
                conn, now, partner.user, default_locale=work.voice.default_locale, talking=False
            )
            person: Row = await lock_person(conn, partner.user.id)
            if incoming:
                found = await record_payment(
                    conn, now, work.voice, person,
                    Payment(
                        charge_id=item.id, payload=partner.invoice_payload or "",
                        stars=item.amount, happened_at=item.date, source="star_book",
                    ),
                )  # fmt: skip
            else:
                found = await record_refund(
                    conn, now, work.voice, person, charge_id=item.id, stars=item.amount,
                    happened_at=item.date, source="star_book", actor="telegram",
                    payload=partner.invoice_payload or "",
                )  # fmt: skip
            if found:
                await journal(
                    conn, now, "bot", "stars.recovered", person_id=person["id"],
                    charge_id=item.id, incoming=incoming,
                )  # fmt: skip
    async with work.step() as own:
        await set_fact(own, "stars_offset", offset + len(page))
        if len(page) < PAGE:
            await set_fact(own, "stars_checked_at", asked_at.isoformat())
        else:
            await enqueue(own, work.clock.now(), "read_stars", lane="stars")
        await work.done(own)
