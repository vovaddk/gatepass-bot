"""What we know about people in chats, and news from Telegram about them."""

from datetime import datetime, timedelta

from aiogram.enums import ChatMemberStatus
from aiogram.types import (
    ChatJoinRequest,
    ChatMemberAdministrator,
    ChatMemberBanned,
    ChatMemberLeft,
    ChatMemberMember,
    ChatMemberOwner,
    ChatMemberRestricted,
    ChatMemberUpdated,
)

from gatepass.access import lock_person, may_be_in
from gatepass.db import Conn, Row
from gatepass.outbox import enqueue
from gatepass.people import remember
from gatepass.settle import settle

type Member = (
    ChatMemberOwner
    | ChatMemberAdministrator
    | ChatMemberMember
    | ChatMemberRestricted
    | ChatMemberLeft
    | ChatMemberBanned
)


def presence_of(member: Member) -> str:
    match member.status:
        case ChatMemberStatus.CREATOR | ChatMemberStatus.ADMINISTRATOR:
            return "admin"
        case ChatMemberStatus.MEMBER:
            return "in"
        case ChatMemberStatus.RESTRICTED:
            return "in" if getattr(member, "is_member", False) else "out"
        case ChatMemberStatus.KICKED:
            return "banned"
        case _:
            return "out"


async def known(conn: Conn, person_id: int, chat_id: int) -> Row | None:
    return await conn.fetchrow(
        "select * from memberships where person_id = $1 and chat_id = $2", person_id, chat_id
    )


async def open_links(conn: Conn, person_id: int, now: datetime) -> list[Row]:
    return await conn.fetch(
        "select c.title, m.link from memberships m join chats c on c.id = m.chat_id"
        " where m.person_id = $1 and c.state = 'linked' and m.link is not null"
        " and m.link_expires_at > $2 and m.presence not in ('in', 'admin', 'banned')"
        " order by c.title, c.id",
        person_id, now,
    )  # fmt: skip


async def keep_link(
    conn: Conn, now: datetime, person_id: int, chat_id: int, link: str, expires: datetime
) -> None:
    await conn.execute(
        "insert into memberships (person_id, chat_id, presence, presence_at, link,"
        " link_expires_at) values ($1, $2, 'unknown', $3, $4, $5)"
        " on conflict (person_id, chat_id) do update"
        " set link = excluded.link, link_expires_at = excluded.link_expires_at",
        person_id, chat_id, datetime.min.replace(tzinfo=now.tzinfo), link, expires,
    )  # fmt: skip


async def entered(conn: Conn, now: datetime, person_id: int, chat_id: int) -> None:
    """The bot let this person in, so it may also take them out."""
    await conn.execute(
        "insert into memberships (person_id, chat_id, presence, presence_at, managed, let_in_link)"
        " values ($1, $2, 'in', $3, true, (select link_no from chats where id = $2))"
        " on conflict (person_id, chat_id) do update set managed = true,"
        " let_in_link = excluded.let_in_link,"
        " presence = case when memberships.presence = 'admin' then 'admin' else 'in' end,"
        " presence_at = greatest(memberships.presence_at, excluded.presence_at)",
        person_id, chat_id, now.replace(microsecond=0),
    )  # fmt: skip


async def seen(conn: Conn, at: datetime, person_id: int, chat_id: int, presence: str) -> None:
    """Remember where a person was at a certain time. Older news does not replace newer."""
    await conn.execute(
        "insert into memberships (person_id, chat_id, presence, presence_at)"
        " values ($1, $2, $3, $4)"
        " on conflict (person_id, chat_id) do update set presence = excluded.presence,"
        " presence_at = excluded.presence_at,"
        # Whoever is outside and comes back some other way was not let in by the bot.
        " managed = memberships.managed and excluded.presence in ('in', 'admin')"
        " where memberships.presence_at <= excluded.presence_at",
        person_id, chat_id, presence, at.replace(microsecond=0),
    )  # fmt: skip


async def close_removal(conn: Conn, now: datetime, removal_id: int, state: str, note: str) -> None:
    await conn.execute(
        "update removals set state = $2, closed_at = $3, note = $4"
        " where id = $1 and state = 'queued'",
        removal_id, state, now, note,
    )  # fmt: skip


async def on_member_update(
    conn: Conn, now: datetime, update: ChatMemberUpdated, bot_id: int
) -> None:
    """Somebody joined, left or changed their role.

    Only people who have talked to the bot are looked at. Strangers in the chat are not
    written down anywhere.
    """
    person_id = update.new_chat_member.user.id
    chat = await conn.fetchrow(
        "select id from chats where telegram_id = $1 and state = 'linked'", update.chat.id
    )
    if chat is None or not await conn.fetchval("select true from people where id = $1", person_id):
        return
    await lock_person(conn, person_id)
    # Before anything is written about the chat: unlinking it takes the same locks in this order.
    if not await conn.fetchval(
        "select true from chats where id = $1 and state = 'linked' for share", chat["id"]
    ):
        return
    presence = presence_of(update.new_chat_member)
    ours = update.from_user.id == bot_id
    if presence == "in" and presence_of(update.old_chat_member) not in ("in", "admin"):
        by_our_link = update.invite_link is not None and update.invite_link.creator.id == bot_id
        if ours or (by_our_link and await may_be_in(conn, person_id, chat["id"], now)):
            await entered(conn, update.date, person_id, chat["id"])
    await seen(conn, update.date, person_id, chat["id"], presence)
    # A person taken out by the bot although they have access was removed by a call that
    # reached Telegram late. They get a new invitation. Whoever left on their own does not.
    await settle(
        conn, now, person_id, reason="member update",
        invite=ours and presence == "out", greeting="pass.back",
    )  # fmt: skip


async def on_join_request(
    conn: Conn, now: datetime, request: ChatJoinRequest, bot_id: int, default_locale: str
) -> None:
    chat = await conn.fetchrow(
        "select id, link_no from chats where telegram_id = $1 and state = 'linked'",
        request.chat.id,
    )
    person_id = request.from_user.id
    ours = request.invite_link is not None and request.invite_link.creator.id == bot_id
    known_person = await conn.fetchval("select true from people where id = $1", person_id)
    if chat is None or not (ours or known_person):
        return  # a stranger with an administrator's link is not our business
    await remember(conn, now, request.from_user, default_locale=default_locale, talking=False)
    await lock_person(conn, person_id)
    recently = await conn.fetchval(
        "select true from outbox where lane = $1 and kind = 'answer_join' and chat_id = $2"
        " and created_at > $3 limit 1",
        f"person:{person_id}", chat["id"], now - timedelta(hours=1),
    )  # fmt: skip
    await enqueue(
        conn, now, "answer_join", lane=f"person:{person_id}", person_id=person_id,
        chat_id=chat["id"], link_no=chat["link_no"], urgent=True,
        data={"ours": ours, "reply_to": request.user_chat_id, "explain": not recently},
    )  # fmt: skip
