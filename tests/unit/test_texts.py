import json
import re
from datetime import UTC, datetime
from string import Formatter
from zoneinfo import ZoneInfo

import pytest

from gatepass.i18n import FOLDER, as_locale, catalog, grouped, moment, plural, translate

AREAS = sorted({path.name.split(".")[0] for path in FOLDER.glob("*.json")})


def forms(value: str | dict[str, str]) -> list[str]:
    return list(value.values()) if isinstance(value, dict) else [value]


def fields(value: str | dict[str, str]) -> set[str]:
    return {name for form in forms(value) for _, name, _, _ in Formatter().parse(form) if name}


@pytest.mark.parametrize("area", AREAS)
def test_both_languages_say_the_same_things(area: str) -> None:
    english, ukrainian = catalog(area, "en"), catalog(area, "uk")
    assert english.keys() == ukrainian.keys()
    for key in english:
        assert fields(english[key]) == fields(ukrainian[key]), key
        if isinstance(english[key], dict):
            assert set(english[key]) == {"one", "other"}, key
            assert set(ukrainian[key]) == {"one", "few", "many"}, key


@pytest.mark.parametrize("area", AREAS)
@pytest.mark.parametrize("locale", ["en", "uk"])
def test_no_key_is_written_twice(area: str, locale: str) -> None:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        names = [name for name, _ in pairs]
        assert len(names) == len(set(names)), {n for n in names if names.count(n) > 1}
        return dict(pairs)

    text = (FOLDER / f"{area}.{locale}.json").read_text("utf-8")
    json.loads(text, object_pairs_hook=unique)


def test_ukrainian_texts_are_in_ukrainian() -> None:
    for area in AREAS:
        for key, value in catalog(area, "uk").items():
            for form in forms(value):
                bare = re.sub(r"\{\w+\}|<[^>]+>|/\w+|[^\w]", "", form)
                assert not re.search(r"[ыэъёЫЭЪЁ]", bare), key


@pytest.mark.parametrize(
    ("n", "form"),
    [(0, "many"), (1, "one"), (2, "few"), (4, "few"), (5, "many"), (11, "many"), (12, "many"),
     (14, "many"), (21, "one"), (22, "few"), (25, "many"), (111, "many"), (121, "one")],
)  # fmt: skip
def test_ukrainian_plurals(n: int, form: str) -> None:
    assert plural("uk", n) == form


def test_numbers_in_groups() -> None:
    assert [grouped(n, "en") for n in (999, 9000, 35000)] == ["999", "9,000", "35,000"]
    assert [grouped(n, "uk") for n in (999, 9000, 35000)] == ["999", "9000", "35\u00a0000"]


def test_values_cannot_bring_markup_in() -> None:
    assert "<b>x</b>" not in translate("bot", "en", "hello", name="<b>x</b>")
    assert "&lt;b&gt;x" in translate("bot", "en", "hello", name="<b>x</b>")


def test_dates_and_languages() -> None:
    when = datetime(2027, 3, 1, 22, 30, tzinfo=UTC)
    assert moment(when, "en", ZoneInfo("Europe/Kyiv")) == "2 March 2027, 00:30"
    assert moment(when, "uk", ZoneInfo("Europe/Kyiv")) == "2 березня 2027, 00:30"
    assert as_locale("uk-UA") == "uk"
    assert as_locale("pl", "en") == "en"


def test_the_panel_asks_only_for_texts_that_exist() -> None:
    """Every key written out in a template, and every key that is put together there."""
    keys = set(catalog("panel", "en"))
    used: set[str] = set()
    beginnings: set[str] = set()
    for path in (FOLDER.parent / "panel" / "templates").glob("*.html"):
        source = path.read_text("utf-8")
        used |= set(re.findall(r"""\bt\(["']([\w.]+)["'][,)]""", source))
        beginnings |= set(re.findall(r"""\bt\(\(?["']([\w.]+[._])["'] ~""", source))
        for pair in re.findall(
            r"""\bt\(["']([\w.]+)["'] if [^)]+? else ["']([\w.]+)["']""", source
        ):
            used |= set(pair)
    assert used - keys == set()
    assert beginnings, "the pattern above no longer finds anything"
    orphans = {k for k in keys - used if not k.startswith(tuple(beginnings))}
    assert orphans <= {"stars", "matter.support"} | {
        k for k in keys if k.startswith(("ok.", "wrong."))
    }


def test_every_answer_of_the_panel_has_a_text() -> None:
    keys = set(catalog("panel", "en"))
    for path in (FOLDER.parent / "panel").glob("*.py"):
        source = path.read_text("utf-8")
        for done in re.findall(r'site\.go\([^,()]+, "(\w+)"\)', source):
            assert f"ok.{done}" in keys, done
        for problem in re.findall(r'\.fail\([\w"]+, "(\w+)"\)', source):
            assert f"wrong.{problem}" in keys, problem
