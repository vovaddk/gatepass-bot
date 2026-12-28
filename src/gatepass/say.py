"""Messages to people, written as jobs."""

from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from gatepass.db import Conn, Row
from gatepass.i18n import Locale, as_locale, moment, translate
from gatepass.outbox import enqueue

type Button = dict[str, str]
type Keyboard = list[list[Button]]


def text(locale: Locale, key: str, **values: Any) -> str:
    return translate("bot", locale, key, **values)


def button(locale: Locale, key: str, action: str, **values: Any) -> Button:
    """`action` is callback data. Labels are plain text, so nothing is escaped twice."""
    return {"text": plain(locale, key, **values), "callback_data": action}


def plain(locale: Locale, key: str, **values: Any) -> str:
    """The same text for places where Telegram does not read HTML."""
    from html import unescape

    return unescape(text(locale, key, **values))


def plan_title(plan: Row, locale: Locale) -> str:
    return str(plan[f"name_{locale}"])


class Voice:
    """Knows the owners and the time zone, and speaks to people in their language."""

    def __init__(self, owners: tuple[int, ...], zone: ZoneInfo, default_locale: str = "en") -> None:
        self.owners = owners
        self.zone = zone
        self.default_locale = as_locale(default_locale)

    def when(self, value: datetime, locale: Locale) -> str:
        return moment(value, locale, self.zone)

    async def tell(
        self,
        conn: Conn,
        now: datetime,
        person: Row,
        key: str,
        *,
        keyboard: Keyboard | None = None,
        dedupe: str | None = None,
        **values: Any,
    ) -> None:
        locale = as_locale(person["locale"])
        shown = {
            name: self.when(value, locale) if isinstance(value, datetime) else value
            for name, value in values.items()
        }
        await self.send(
            conn, now, person["id"], text(locale, key, **shown), keyboard=keyboard, dedupe=dedupe
        )

    async def send(
        self,
        conn: Conn,
        now: datetime,
        person_id: int,
        body: str,
        *,
        keyboard: Keyboard | None = None,
        dedupe: str | None = None,
        urgent: bool = False,
    ) -> None:
        await enqueue(
            conn, now, "message",
            lane=f"person:{person_id}", person_id=person_id, urgent=urgent, key=dedupe,
            data={"to": person_id, "text": body, "keyboard": keyboard},
        )  # fmt: skip

    async def tell_owners(
        self,
        conn: Conn,
        now: datetime,
        key: str,
        *,
        dedupe: str | None = None,
        delay: timedelta = timedelta(0),
        **values: Any,
    ) -> None:
        for owner in self.owners:
            locale = as_locale(
                await conn.fetchval("select locale from people where id = $1", owner),
                self.default_locale,
            )
            await enqueue(
                conn, now, "message",
                lane=f"owner:{owner}", delay=delay,
                key=f"{dedupe}:{owner}" if dedupe else None,
                data={"to": owner, "text": text(locale, key, **values), "keyboard": None},
            )  # fmt: skip
