import asyncio
import json
import secrets
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from aiohttp import web

from gatepass.clock import Clock

type Json = dict[str, Any]
type When = Literal["before", "after"]

PERIOD = 2592000
RIGHTS = ("can_invite_users", "can_restrict_members")


class ApiError(Exception):
    def __init__(self, code: int, text: str, **parameters: Any) -> None:
        super().__init__(text)
        self.code = code
        self.text = text
        self.parameters = parameters


@dataclass
class Fault:
    method: str
    kind: Literal["lose_reply", "never_arrives", "flood", "broken", "forbidden"]
    times: int = 1
    retry_after: int = 3


@dataclass
class Gate:
    """Stops one call at a chosen moment, so a test can do something in between."""

    method: str
    when: When
    reached: asyncio.Event = field(default_factory=asyncio.Event)
    opened: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class ChatRoom:
    id: int
    title: str
    kind: str
    members: dict[int, str] = field(default_factory=dict)
    rights: dict[str, bool] = field(default_factory=lambda: dict.fromkeys(RIGHTS, True))


@dataclass
class Checkout:
    user: int
    invoice: Json
    query_id: str
    ok: bool | None = None
    error: str | None = None


class Telegram:
    """The state of a tiny Telegram: people, chats, money and one bot."""

    def __init__(self, token: str, clock: Clock) -> None:
        self.token = token
        self.clock = clock
        self.bot: Json = {
            "id": int(token.split(":", maxsplit=1)[0]), "is_bot": True, "first_name": "Gatepass",
            "username": "gatepass_demo_bot",
        }  # fmt: skip
        self.users: dict[int, Json] = {}
        self.blocked: set[int] = set()
        self.chats: dict[int, ChatRoom] = {}
        self.links: dict[str, Json] = {}
        self.requests: dict[tuple[int, int], Json] = {}
        self.updates: list[tuple[int, datetime, Json]] = []
        self.delivered: list[tuple[int, datetime, Json]] = []
        self.messages: dict[int, list[Json]] = defaultdict(list)
        self.invoices: dict[str, Json] = {}
        self.checkouts: dict[str, Checkout] = {}
        self.transactions: list[Json] = []
        self.subscriptions: dict[str, Json] = {}
        self.callbacks: dict[str, Json] = {}
        self.calls: list[tuple[str, Json]] = []
        self.faults: list[Fault] = []
        self.gates: list[Gate] = []
        self._update_id = 500000
        self._message_id = 100
        self._news = asyncio.Event()

    # --- what a test or the demo can do ------------------------------------------------------

    def person(self, user_id: int, name: str, language: str = "en") -> int:
        self.users[user_id] = {
            "id": user_id, "is_bot": False, "first_name": name,
            "username": f"user{user_id}", "language_code": language,
        }  # fmt: skip
        return user_id

    def room(self, chat_id: int, title: str, kind: str = "channel") -> ChatRoom:
        self.chats[chat_id] = ChatRoom(chat_id, title, kind)
        return self.chats[chat_id]

    def add_bot(self, chat_id: int, by: int, **rights: bool) -> None:
        room = self.chats[chat_id]
        old = self._member(room, self.bot["id"])
        room.members[by] = "creator"
        room.members[self.bot["id"]] = "administrator"
        room.rights = {name: rights.get(name, True) for name in RIGHTS}
        self._member_update("my_chat_member", room, by, old, self.bot["id"])

    def remove_bot(self, chat_id: int, by: int) -> None:
        self._set_status(self.chats[chat_id], self.bot["id"], "left", by, event="my_chat_member")

    def say(self, user_id: int, text: str) -> None:
        message = self._message(user_id, self.users[user_id], text=text)
        if text.startswith("/"):
            length = len(text.split(maxsplit=1)[0])
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": length}]
        self.push("message", message)

    def press(self, user_id: int, label: str) -> str | None:
        """Press the newest button with this text. Returns the address of a link button."""
        for message in reversed(self.messages[user_id]):
            for row in message.get("reply_markup", {}).get("inline_keyboard", []):
                for key in row:
                    if label.lower() not in key["text"].lower():
                        continue
                    if "url" in key:
                        return str(key["url"])
                    query_id = secrets.token_hex(8)
                    self.callbacks[query_id] = {"answer": None}
                    self.push(
                        "callback_query",
                        {
                            "id": query_id, "from": self.users[user_id], "chat_instance": "1",
                            "message": message, "data": key["callback_data"],
                        },
                    )  # fmt: skip
                    return None
        raise LookupError(f"no button {label!r} for {user_id}: {self.texts(user_id)[-3:]}")

    def texts(self, user_id: int) -> list[str]:
        return [message["text"] for message in self.messages[user_id] if "text" in message]

    def last_invoice(self, user_id: int) -> Json:
        for message in reversed(self.messages[user_id]):
            if "invoice_payload" in message:
                return self.invoices[message["invoice_payload"]]
            for row in message.get("reply_markup", {}).get("inline_keyboard", []):
                for key in row:
                    if key.get("url", "").startswith("https://t.me/$"):
                        return self.invoices[key["url"]]
        raise LookupError(f"no invoice for {user_id}")

    def check_out(self, user_id: int, invoice: Json) -> Checkout:
        """The person presses Pay. Telegram asks the bot first."""
        checkout = Checkout(user_id, invoice, secrets.token_hex(8))
        self.checkouts[checkout.query_id] = checkout
        self.push(
            "pre_checkout_query",
            {
                "id": checkout.query_id, "from": self.users[user_id], "currency": "XTR",
                "total_amount": invoice["stars"], "invoice_payload": invoice["payload"],
            },
        )  # fmt: skip
        return checkout

    def charge(self, checkout: Checkout, *, tell: bool = True) -> str:
        """The bot said yes, so Telegram takes the money."""
        if not checkout.ok:
            raise RuntimeError(f"the checkout was not accepted: {checkout.error}")
        return self.take_money(checkout.user, checkout.invoice, tell=tell)

    def take_money(
        self, user_id: int, invoice: Json, *, renewal: str | None = None, tell: bool = True
    ) -> str:
        charge_id = f"stx{secrets.token_hex(12)}"
        now = self._now()
        payment: Json = {
            "currency": "XTR", "total_amount": invoice["stars"],
            "invoice_payload": invoice["payload"], "telegram_payment_charge_id": charge_id,
            "provider_payment_charge_id": "",
        }  # fmt: skip
        partner: Json = {
            "type": "user", "transaction_type": "invoice_payment", "user": self.users[user_id],
            "invoice_payload": invoice["payload"],
        }  # fmt: skip
        if invoice["period"]:
            partner["subscription_period"] = invoice["period"]
            payment |= {
                "is_recurring": True, "subscription_expiration_date": now + invoice["period"],
            }  # fmt: skip
            if renewal is None:
                payment["is_first_recurring"] = True
                self.subscriptions[charge_id] = {
                    "user": user_id, "invoice": invoice, "until": now + invoice["period"],
                    "state": "active", "stopped_by_bot": False,
                }  # fmt: skip
            else:
                self.subscriptions[renewal]["until"] = now + invoice["period"]
        self.transactions.append(
            {"id": charge_id, "amount": invoice["stars"], "date": now, "source": partner}
        )
        if tell:
            message = self._message(user_id, self.users[user_id])
            self.push("message", message | {"successful_payment": payment})
        return charge_id

    def renew(self, first_charge_id: str, *, enough_stars: bool = True) -> str | None:
        """The end of a paid month: Telegram charges again, unless renewal is off."""
        subscription = self.subscriptions[first_charge_id]
        if subscription["state"] != "active":
            return None
        if not enough_stars:
            self.change_subscription(first_charge_id, "failed")
            return None
        return self.take_money(
            subscription["user"], subscription["invoice"], renewal=first_charge_id
        )

    def change_subscription(self, first_charge_id: str, state: str) -> None:
        subscription = self.subscriptions[first_charge_id]
        subscription["state"] = state
        self.push(
            "subscription",
            {
                "user": self.users[subscription["user"]],
                "invoice_payload": subscription["invoice"]["payload"], "state": state,
            },
        )  # fmt: skip

    def open_link(self, user_id: int, url: str) -> bool:
        """Follow an invitation. Returns False when Telegram says the link has expired."""
        link = self.links.get(url)
        if link is None or link["is_revoked"] or link.get("expire_date", 0) < self._now():
            return False
        room = self.chats[link["chat"]]
        if self._status(room, user_id) in ("member", "administrator", "creator"):
            return True
        if self._status(room, user_id) == "kicked":
            return False
        self.requests[room.id, user_id] = link
        self.push(
            "chat_join_request",
            {
                "chat": self._chat(room), "from": self.users[user_id], "user_chat_id": user_id,
                "date": self._now(), "invite_link": self._link(link),
            },
        )  # fmt: skip
        return True

    def add_by_hand(self, chat_id: int, user_id: int, by: int) -> None:
        self._set_status(self.chats[chat_id], user_id, "member", by)

    def leave(self, chat_id: int, user_id: int) -> None:
        self._set_status(self.chats[chat_id], user_id, "left", user_id)

    def set_status(self, chat_id: int, user_id: int, status: str, by: int) -> None:
        self._set_status(self.chats[chat_id], user_id, status, by)

    def is_in(self, chat_id: int, user_id: int) -> bool:
        return self._status(self.chats[chat_id], user_id) in ("member", "administrator", "creator")

    def repeat_updates(self, count: int = 1) -> None:
        """Deliver the last updates once more, as Telegram does when a confirmation is lost."""
        self.updates = self.delivered[-count:] + self.updates
        self._news.set()

    def forget_updates(self) -> None:
        """What happens to updates that nobody picked up for 24 hours."""
        self.updates.clear()

    def fail(self, method: str, kind: Any, times: int = 1, retry_after: int = 3) -> None:
        self.faults.append(Fault(method, kind, times, retry_after))

    def hold(self, method: str, when: When) -> Gate:
        gate = Gate(method, when)
        self.gates.append(gate)
        return gate

    def count(self, method: str) -> int:
        return sum(name == method for name, _ in self.calls)

    # --- the inside --------------------------------------------------------------------------

    def _now(self) -> int:
        return int(self.clock.now().timestamp())

    def push(self, kind: str, body: Json) -> None:
        self._update_id += 1
        update = {"update_id": self._update_id, kind: json.loads(json.dumps(body))}
        self.updates.append((self._update_id, self.clock.now(), update))
        self._news.set()

    def _message(self, chat_id: int, sender: Json, **more: Any) -> Json:
        self._message_id += 1
        user = self.users[chat_id]
        return {
            "message_id": self._message_id, "date": self._now(), "from": sender,
            "chat": {"id": chat_id, "type": "private", "first_name": user["first_name"]},
            **more,
        }  # fmt: skip

    def _chat(self, room: ChatRoom) -> Json:
        return {"id": room.id, "type": room.kind, "title": room.title}

    def _status(self, room: ChatRoom, user_id: int) -> str:
        return room.members.get(user_id, "left")

    def _user(self, user_id: int) -> Json:
        return self.bot if user_id == self.bot["id"] else self.users[user_id]

    def _member(self, room: ChatRoom, user_id: int) -> Json:
        status = self._status(room, user_id)
        member: Json = {"status": status, "user": self._user(user_id)}
        if status == "administrator":
            member |= dict.fromkeys(
                (
                    "can_be_edited", "is_anonymous", "can_manage_chat", "can_delete_messages",
                    "can_manage_video_chats", "can_promote_members", "can_change_info",
                    "can_post_stories", "can_edit_stories", "can_delete_stories",
                    "can_send_welcome_messages",
                ),
                False,
            )  # fmt: skip
            member |= room.rights if user_id == self.bot["id"] else dict.fromkeys(RIGHTS, False)
        elif status == "creator":
            member["is_anonymous"] = False
        elif status == "kicked":
            member["until_date"] = 0
        return member

    def _set_status(
        self, room: ChatRoom, user_id: int, status: str, by: int,
        *, event: str = "chat_member", link: Json | None = None,
    ) -> None:  # fmt: skip
        old = self._member(room, user_id)
        room.members[user_id] = status
        self._member_update(event, room, by, old, user_id, link)

    def _member_update(
        self, event: str, room: ChatRoom, by: int, old: Json, user_id: int,
        link: Json | None = None,
    ) -> None:  # fmt: skip
        body: Json = {
            "chat": self._chat(room), "from": self._user(by), "date": self._now(),
            "old_chat_member": old, "new_chat_member": self._member(room, user_id),
        }  # fmt: skip
        if link:
            body["invite_link"] = self._link(link)
        self.push(event, body)

    def _link(self, link: Json) -> Json:
        return {key: value for key, value in link.items() if key != "chat"}

    # --- the methods of the Bot API ----------------------------------------------------------

    async def answer(self, method: str, data: Json) -> Any:
        handler: Callable[[Json], Any] | None = getattr(self, f"_on_{method.lower()}", None)
        if handler is None:
            raise ApiError(404, "Not Found: method not found")
        result = handler(data)
        return await result if isinstance(result, Awaitable) else result

    async def _on_getupdates(self, data: Json) -> list[Json]:
        offset = int(data.get("offset") or 0)
        if offset:
            self.updates = [item for item in self.updates if item[0] >= offset]
        self.updates = [
            item for item in self.updates if self.clock.now() - item[1] < timedelta(hours=24)
        ]
        if not self.updates and int(data.get("timeout") or 0):
            self._news.clear()
            try:
                async with asyncio.timeout(int(data["timeout"])):
                    await self._news.wait()
            except TimeoutError:
                return []
        page = self.updates[: int(data.get("limit") or 100)]
        self.delivered.extend(item for item in page if item not in self.delivered)
        return [item[2] for item in page]

    def _on_getme(self, data: Json) -> Json:
        return self.bot | {"can_join_groups": True, "can_read_all_group_messages": False}

    def _on_deletewebhook(self, data: Json) -> bool:
        return True

    def _on_setmycommands(self, data: Json) -> bool:
        return True

    def _reachable(self, data: Json) -> int:
        chat_id = int(data["chat_id"])
        if chat_id not in self.users:
            raise ApiError(400, "Bad Request: chat not found")
        if chat_id in self.blocked:
            raise ApiError(403, "Forbidden: bot was blocked by the user")
        return chat_id

    def _on_sendmessage(self, data: Json) -> Json:
        chat_id = self._reachable(data)
        message = self._message(chat_id, self.bot, text=data["text"])
        if data.get("reply_markup"):
            message["reply_markup"] = data["reply_markup"]
        self.messages[chat_id].append(message)
        return message

    def _on_editmessagetext(self, data: Json) -> Json:
        chat_id = self._reachable(data)
        for message in self.messages[chat_id]:
            if message["message_id"] == int(data["message_id"]):
                markup = data.get("reply_markup") or {"inline_keyboard": []}
                if message["text"] == data["text"] and message.get("reply_markup") == markup:
                    raise ApiError(400, "Bad Request: message is not modified")
                message |= {"text": data["text"], "reply_markup": markup}
                return message
        raise ApiError(400, "Bad Request: message to edit not found")

    def _on_answercallbackquery(self, data: Json) -> bool:
        self.callbacks[data["callback_query_id"]]["answer"] = data.get("text") or ""
        return True

    def _invoice(self, data: Json) -> Json:
        if data["currency"] != "XTR" or data.get("provider_token"):
            raise ApiError(400, "Bad Request: digital goods are sold for Stars")
        if len(data["prices"]) != 1:
            raise ApiError(400, "Bad Request: exactly one price is expected")
        if not 1 <= len(data["title"]) <= 32 or not 1 <= len(data["description"]) <= 255:
            raise ApiError(400, "Bad Request: wrong length of the title or the description")
        return {
            "title": data["title"], "payload": data["payload"],
            "stars": data["prices"][0]["amount"], "period": 0,
        }  # fmt: skip

    def _on_sendinvoice(self, data: Json) -> Json:
        chat_id = self._reachable(data)
        invoice = self._invoice(data)
        self.invoices[invoice["payload"]] = invoice
        message = self._message(chat_id, self.bot)
        self.messages[chat_id].append(
            message | {"invoice_payload": invoice["payload"], "invoice": invoice}
        )
        shown = {
            "title": invoice["title"], "description": data["description"], "start_parameter": "",
            "currency": "XTR", "total_amount": invoice["stars"],
        }  # fmt: skip
        return message | {"invoice": shown}

    def _on_createinvoicelink(self, data: Json) -> str:
        invoice = self._invoice(data)
        period = int(data.get("subscription_period") or 0)
        if period not in (0, PERIOD) or (period and invoice["stars"] > 10000):
            raise ApiError(400, "Bad Request: SUBSCRIPTION_PERIOD_INVALID")
        invoice["period"] = period
        url = f"https://t.me/${secrets.token_urlsafe(9)}"
        self.invoices[url] = invoice
        return url

    def _on_answerprecheckoutquery(self, data: Json) -> bool:
        checkout = self.checkouts[data["pre_checkout_query_id"]]
        checkout.ok = bool(data["ok"])
        checkout.error = data.get("error_message")
        if not checkout.ok and not checkout.error:
            raise ApiError(400, "Bad Request: error_message is required")
        return True

    def _on_refundstarpayment(self, data: Json) -> bool:
        charge_id = data["telegram_payment_charge_id"]
        paid = next((t for t in self.transactions if t["id"] == charge_id and "source" in t), None)
        if paid is None or paid["source"]["user"]["id"] != int(data["user_id"]):
            raise ApiError(400, "Bad Request: CHARGE_ID_INVALID")
        if any(t["id"] == charge_id and "receiver" in t for t in self.transactions):
            raise ApiError(400, "Bad Request: CHARGE_ALREADY_REFUNDED")
        self.give_back(charge_id)
        return True

    def give_back(self, charge_id: str, *, tell: bool = True) -> None:
        paid = next(t for t in self.transactions if t["id"] == charge_id and "source" in t)
        partner = paid["source"]
        self.transactions.append(
            {"id": charge_id, "amount": paid["amount"], "date": self._now(), "receiver": partner}
        )
        if tell:
            user_id = partner["user"]["id"]
            refund = {
                "currency": "XTR", "total_amount": paid["amount"],
                "invoice_payload": partner["invoice_payload"],
                "telegram_payment_charge_id": charge_id,
            }  # fmt: skip
            self.push(
                "message",
                self._message(user_id, self.users[user_id]) | {"refunded_payment": refund},
            )

    def _on_edituserstarsubscription(self, data: Json) -> bool:
        subscription = self.subscriptions.get(data["telegram_payment_charge_id"])
        if subscription is None or subscription["user"] != int(data["user_id"]):
            raise ApiError(400, "Bad Request: CHARGE_ID_INVALID")
        subscription["stopped_by_bot"] = bool(data["is_canceled"])
        if data["is_canceled"]:
            subscription["state"] = "canceled"
        return True

    def _on_getstartransactions(self, data: Json) -> Json:
        start = int(data.get("offset") or 0)
        return {"transactions": self.transactions[start : start + int(data.get("limit") or 100)]}

    def _managed(self, data: Json, right: str | None = None) -> ChatRoom:
        room = self.chats.get(int(data["chat_id"]))
        if room is None or self._status(room, self.bot["id"]) != "administrator":
            raise ApiError(400, "Bad Request: chat not found")
        if right and not room.rights[right]:
            raise ApiError(400, "Bad Request: not enough rights")
        return room

    def _on_createchatinvitelink(self, data: Json) -> Json:
        room = self._managed(data, "can_invite_users")
        if data.get("creates_join_request") and data.get("member_limit"):
            raise ApiError(400, "Bad Request: member_limit can't be specified")
        url = f"https://t.me/+{secrets.token_urlsafe(12)}"
        self.links[url] = {
            "invite_link": url, "creator": self.bot, "is_primary": False, "is_revoked": False,
            "creates_join_request": bool(data.get("creates_join_request")),
            "name": str(data.get("name", ""))[:32], "expire_date": int(data["expire_date"]),
            "chat": room.id,
        }  # fmt: skip
        return self._link(self.links[url])

    def _on_revokechatinvitelink(self, data: Json) -> Json:
        self._managed(data, "can_invite_users")
        link = self.links[data["invite_link"]]
        link["is_revoked"] = True
        return self._link(link)

    def _on_approvechatjoinrequest(self, data: Json) -> bool:
        room, user_id = self._managed(data, "can_invite_users"), int(data["user_id"])
        if self.is_in(room.id, user_id):
            raise ApiError(400, "Bad Request: USER_ALREADY_PARTICIPANT")
        link = self.requests.pop((room.id, user_id), None)
        if link is None:
            raise ApiError(400, "Bad Request: HIDE_REQUESTER_MISSING")
        self._set_status(room, user_id, "member", self.bot["id"], link=link)
        return True

    def _on_declinechatjoinrequest(self, data: Json) -> bool:
        room, user_id = self._managed(data, "can_invite_users"), int(data["user_id"])
        if self.requests.pop((room.id, user_id), None) is None:
            raise ApiError(400, "Bad Request: HIDE_REQUESTER_MISSING")
        return True

    def _on_getchatmember(self, data: Json) -> Json:
        room, user_id = self._managed(data), int(data["user_id"])
        if user_id not in room.members and user_id != self.bot["id"]:
            raise ApiError(400, "Bad Request: member not found")
        return self._member(room, user_id)

    def _on_getchatmembercount(self, data: Json) -> int:
        room = self._managed(data)
        return sum(self.is_in(room.id, user_id) for user_id in room.members)

    def _on_getchatadministrators(self, data: Json) -> list[Json]:
        room = self._managed(data)
        return [
            self._member(room, user_id)
            for user_id, status in room.members.items()
            if status in ("administrator", "creator")
        ]

    def _on_unbanchatmember(self, data: Json) -> bool:
        """As documented: afterwards the person is not a member and is free to join again."""
        room, user_id = self._managed(data, "can_restrict_members"), int(data["user_id"])
        status = self._status(room, user_id)
        if status in ("administrator", "creator"):
            raise ApiError(400, "Bad Request: user is an administrator of the chat")
        if status == "kicked" or (status == "member" and not data.get("only_if_banned")):
            self._set_status(room, user_id, "left", self.bot["id"])
        return True


def _decode(fields: Any) -> Json:
    data: Json = {}
    for name, value in fields.items():
        if name != "text" and (value[:1] in ("[", "{") or value in ("true", "false")):
            try:
                data[name] = json.loads(value)
                continue
            except ValueError:
                pass
        data[name] = value
    return data


def build_app(telegram: Telegram) -> web.Application:
    async def handle(request: web.Request) -> web.StreamResponse:
        if request.match_info["token"] != telegram.token:
            return web.json_response(
                {"ok": False, "error_code": 401, "description": "Unauthorized"}, status=401
            )
        method = request.match_info["method"]
        data = _decode(await request.post())
        name = method.lower()
        fault = next((f for f in telegram.faults if f.method.lower() == name and f.times), None)
        if fault:
            fault.times -= 1
        if method != "getUpdates":
            telegram.calls.append((method, data))
        await _pause(telegram, name, "before")
        try:
            if fault and fault.kind == "never_arrives":
                return _hang_up(request)
            if fault and fault.kind == "broken":
                raise ApiError(500, "Internal Server Error")
            if fault and fault.kind == "forbidden":
                raise ApiError(403, "Forbidden: not allowed")
            if fault and fault.kind == "flood":
                raise ApiError(
                    429, f"Too Many Requests: retry after {fault.retry_after}",
                    retry_after=fault.retry_after,
                )  # fmt: skip
            result = await telegram.answer(method, data)
        except ApiError as error:
            body: Json = {"ok": False, "error_code": error.code, "description": error.text}
            if error.parameters:
                body["parameters"] = error.parameters
            return web.json_response(body, status=error.code)
        await _pause(telegram, name, "after")
        if fault and fault.kind == "lose_reply":
            return _hang_up(request)
        return web.json_response({"ok": True, "result": result})

    app = web.Application()
    app.router.add_route("*", "/bot{token}/{method}", handle)
    return app


async def _pause(telegram: Telegram, name: str, when: When) -> None:
    for gate in telegram.gates:
        if gate.method.lower() == name and gate.when == when and not gate.reached.is_set():
            gate.reached.set()
            await gate.opened.wait()


def _hang_up(request: web.Request) -> web.Response:
    if request.transport is not None:
        request.transport.abort()
    return web.Response()
