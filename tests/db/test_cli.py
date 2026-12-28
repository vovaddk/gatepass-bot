"""The commands from the README, run the way a person runs them."""

import asyncio
import io
from pathlib import Path
from typing import Any

import asyncpg
import pytest

from gatepass.cli import main
from gatepass.panel import auth


@pytest.fixture
def ready(database_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    monkeypatch.chdir(tmp_path)  # a `.env` of the developer must not leak in
    monkeypatch.setenv("GATEPASS_DATABASE_URL", database_url)
    ask(database_url, "delete from accounts")
    return database_url


def ask(url: str, query: str, *args: Any) -> Any:
    async def run() -> Any:
        conn = await asyncpg.connect(url)
        try:
            return await conn.fetchval(query, *args)
        finally:
            await conn.close()

    return asyncio.run(run())


def test_accounts(ready: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("a long password\n"))
    main(["account", "add", "Olena"])
    stored = ask(ready, "select password_hash from accounts where login = 'olena'")
    assert "a long password" not in stored
    assert asyncio.run(auth.verify(stored, "a long password"))
    monkeypatch.setattr("sys.stdin", io.StringIO("another password\n"))
    main(["account", "password", "olena"])
    stored = ask(ready, "select password_hash from accounts where login = 'olena'")
    assert asyncio.run(auth.verify(stored, "another password"))


@pytest.mark.parametrize(
    ("arguments", "typed", "message"),
    [(["account", "add", "olena"], "short\n", "12 to 200"),
     (["account", "add", "o l"], "a long password\n", "small Latin"),
     (["account", "password", "nobody"], "a long password\n", "There is no nobody"),
     (["bot"], "", "GATEPASS_BOT_TOKEN is empty")],
)  # fmt: skip
def test_mistakes_are_explained(
    ready: str, monkeypatch: pytest.MonkeyPatch, arguments: list[str], typed: str, message: str
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    with pytest.raises(SystemExit, match=message):
        main(arguments)
    assert ask(ready, "select count(*) from accounts") == 0


def test_wrong_settings_do_not_show_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GATEPASS_DATABASE_URL", "postgresql://me:secret@nowhere/db")
    monkeypatch.setenv("GATEPASS_PANEL_PORT", "http")
    with pytest.raises(SystemExit) as problem:
        main(["migrate"])
    assert "GATEPASS_PANEL_PORT" in str(problem.value)
    assert "secret" not in str(problem.value)
    monkeypatch.delenv("GATEPASS_DATABASE_URL")
    monkeypatch.delenv("GATEPASS_PANEL_PORT")
    with pytest.raises(SystemExit, match="GATEPASS_DATABASE_URL"):
        main(["migrate"])
