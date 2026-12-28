"""Linking chats, losing them, and the rights the bot needs in them."""

from datetime import datetime

from aiogram.enums import ChatType
from aiogram.types import ChatMemberAdministrator, ChatMemberUpdated

from gatepass.access import raise_attention, resolve_attention
from gatepass.db import Conn, journal
from gatepass.outbox import enqueue
from gatepass.say import Voice


async def on_own_status(conn: Conn, now: datetime, voice: Voice, update: ChatMemberUpdated) -> None:
    """The bot was added somewhere, got other rights, or was taken out."""
    if update.chat.type == ChatType.PRIVATE:
        return
    new = update.new_chat_member
    title = update.chat.title or str(update.chat.id)
    actor = f"tg:{update.from_user.id}"
    chat = await conn.fetchrow(
        "select id, state from chats where telegram_id = $1 for update", update.chat.id
    )
    linked = chat is not None and chat["state"] == "linked"

    if not isinstance(new, ChatMemberAdministrator):
        if chat is not None and linked:
            await unlink(conn, now, chat["id"], actor=actor)
            await voice.tell_owners(conn, now, "owner.unlinked", chat=title)
        return
    if update.chat.type == ChatType.GROUP:
        if update.from_user.id in voice.owners:
            await voice.tell_owners(conn, now, "owner.kind", chat=title)
        return
    # Anybody can add a bot to their chat. Only an owner can link one.
    if not linked and update.from_user.id not in voice.owners:
        return

    can_invite, can_restrict = new.can_invite_users, new.can_restrict_members
    chat_id = await conn.fetchval(
        "insert into chats (telegram_id, title, kind, state, can_invite, can_restrict, linked_at)"
        " values ($1, $2, $3, 'linked', $4, $5, $6)"
        " on conflict (telegram_id) do update set title = excluded.title,"
        " can_invite = excluded.can_invite, can_restrict = excluded.can_restrict,"
        " state = 'linked', unlinked_at = null,"
        " linked_at = case chats.state when 'linked' then chats.linked_at"
        "   else excluded.linked_at end,"
        " link_no = chats.link_no + case chats.state when 'linked' then 0 else 1 end"
        " returning id",
        update.chat.id, title, str(update.chat.type), can_invite, can_restrict, now,
    )  # fmt: skip
    if can_invite and can_restrict:
        await resolve_attention(conn, now, f"rights:{chat_id}", actor)
    else:
        await raise_attention(conn, now, f"rights:{chat_id}", "chat_rights", chat_id=chat_id)
        await voice.tell_owners(conn, now, "owner.rights", chat=title)
    if not linked:
        await journal(conn, now, actor, "chat.linked", chat_id=chat_id)
        await voice.tell_owners(conn, now, "owner.linked", chat=title)


async def unlink(conn: Conn, now: datetime, chat_id: int, *, actor: str) -> bool:
    """Stop working in a chat. Nobody is removed from it.

    Jobs that are waiting are dropped here. A job that is talking to Telegram right now finds
    out by itself: see `Work.step`.
    """
    chat = await conn.fetchrow(
        "update chats set state = 'unlinked', unlinked_at = $2 where id = $1"
        " and state = 'linked' returning telegram_id",
        chat_id, now,
    )  # fmt: skip
    if chat is None:
        return False
    await conn.execute(
        "update outbox set state = 'dropped', closed_at = $2, error = 'the chat was unlinked'"
        " where chat_id = $1 and state = 'waiting'",
        chat_id, now,
    )  # fmt: skip
    await conn.execute(
        "update removals set state = 'dropped', closed_at = $2, note = 'the chat was unlinked'"
        " where chat_id = $1 and state in ('held', 'queued')",
        chat_id, now,
    )  # fmt: skip
    await conn.execute(
        "with closed as (update batches set state = 'dismissed', decided_at = $2,"
        " decided_by = $3 where chat_id = $1 and state = 'open' returning id)"
        " update attention set resolved_at = $2, resolved_by = $3 from closed"
        " where key = 'batch:' || closed.id and resolved_at is null",
        chat_id, now, actor,
    )  # fmt: skip
    await conn.execute(
        "update chat_checks set state = 'dropped', finished_at = $2 where chat_id = $1"
        " and state = 'running'",
        chat_id, now,
    )  # fmt: skip
    await resolve_attention(conn, now, f"rights:{chat_id}", actor)
    links = await conn.fetch(
        "select person_id, link from memberships where chat_id = $1 and link is not null"
        " and link_expires_at > $2 for update",
        chat_id, now,
    )  # fmt: skip
    for row in links:
        await enqueue(
            conn, now, "revoke_link", lane="cleanup",
            data={"chat": chat["telegram_id"], "link": row["link"]},
        )  # fmt: skip
    # News from this chat stops here. The next check after linking fills the gaps.
    await conn.execute(
        "update memberships set presence = 'unknown', presence_at = $2, link = null,"
        " link_expires_at = null where chat_id = $1",
        chat_id,
        now,
    )
    await journal(conn, now, actor, "chat.unlinked", chat_id=chat_id)
    return True
