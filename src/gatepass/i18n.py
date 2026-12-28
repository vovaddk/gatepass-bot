"""Texts in English and Ukrainian. Values put into a text are always HTML-escaped."""

import json
from datetime import date, datetime
from functools import cache
from html import escape
from pathlib import Path
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

type Locale = Literal["en", "uk"]

LOCALES: tuple[Locale, ...] = ("en", "uk")
FOLDER = Path(__file__).parent / "texts"

_MONTHS: dict[Locale, tuple[str, ...]] = {
    "en": ("January", "February", "March", "April", "May", "June", "July", "August",
           "September", "October", "November", "December"),
    "uk": ("січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня",
           "вересня", "жовтня", "листопада", "грудня"),
}  # fmt: skip


class Safe(str):
    """Text that is HTML already and must not be escaped again."""

    __slots__ = ()


def as_locale(value: str | None, fallback: Locale = "en") -> Locale:
    code = (value or "").split("-")[0].lower()
    return code if code in LOCALES else fallback


@cache
def catalog(area: str, locale: Locale) -> dict[str, Any]:
    text = (FOLDER / f"{area}.{locale}.json").read_text("utf-8")
    return cast("dict[str, Any]", json.loads(text))


def plural(locale: Locale, n: int) -> str:
    """The CLDR category of a whole number."""
    n = abs(n)
    if locale == "en":
        return "one" if n == 1 else "other"
    if n % 10 == 1 and n % 100 != 11:
        return "one"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "few"
    return "many"


def translate(area: str, locale: Locale, key: str, **values: Any) -> str:
    """Look a text up. A text with plural forms picks one by the value `n`."""
    text = catalog(area, locale)[key]
    if isinstance(text, dict):
        text = text[plural(locale, int(values["n"]))]
    if "stars" in values:
        values["stars_text"] = translate("bot", locale, "stars", n=values["stars"])
    safe = {
        name: value if isinstance(value, Safe) else escape(_plain(name, value, locale), quote=False)
        for name, value in values.items()
    }
    return cast("str", text).format_map(safe)


def grouped(value: int, locale: Locale) -> str:
    """9,000 and 35,000 in English. Ukrainian leaves four digits together: 9000 and 35 000."""
    if locale == "en":
        return f"{value:,}"
    return f"{value:,}".replace(",", "\u00a0") if abs(value) >= 10_000 else str(value)


def _plain(name: str, value: Any, locale: Locale) -> str:
    """Counts are written in groups. Ids stay as they are."""
    if name in ("n", "stars") and isinstance(value, int):
        return grouped(value, locale)
    return str(value)


def day(value: date, locale: Locale, *, year: bool = True) -> str:
    text = f"{value.day} {_MONTHS[locale][value.month - 1]}"
    return f"{text} {value.year}" if year else text


def moment(value: datetime, locale: Locale, zone: ZoneInfo) -> str:
    local = value.astimezone(zone)
    return f"{day(local, locale)}, {local:%H:%M}"
