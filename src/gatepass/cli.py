"""The command line: start the bot or the panel, manage accounts, look at the demo."""

import argparse
import asyncio
import contextlib
import getpass
import logging
import secrets
import signal
import sys
from collections.abc import Coroutine, Sequence
from typing import Any

from pydantic import ValidationError

from gatepass.config import Settings
from gatepass.db import connect, migrate


def read_password() -> str:
    """Ask twice, or read one line when the input is not a keyboard."""
    from gatepass.panel.auth import LONGEST_PASSWORD, SHORTEST_PASSWORD

    if sys.stdin.isatty():
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Once more: "):
            raise SystemExit("The passwords are different. Nothing was saved.")
    else:
        password = sys.stdin.readline().rstrip("\r\n")
    if not SHORTEST_PASSWORD <= len(password) <= LONGEST_PASSWORD:
        raise SystemExit(f"Use {SHORTEST_PASSWORD} to {LONGEST_PASSWORD} characters.")
    return password


async def _bot(settings: Settings) -> None:
    from gatepass.app import run_bot

    if not settings.bot_token.get_secret_value():
        raise SystemExit("GATEPASS_BOT_TOKEN is empty. Get a token from @BotFather.")
    if not settings.owner_ids:
        raise SystemExit("GATEPASS_OWNER_IDS is empty. Nobody could link a chat.")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for name in ("SIGINT", "SIGTERM"):
        signal.signal(getattr(signal, name), lambda *_: loop.call_soon_threadsafe(stop.set))
    await run_bot(settings, stop)


async def _migrate(settings: Settings) -> None:
    pool = await connect(settings.database_url.get_secret_value(), size=1)
    try:
        applied = await migrate(pool)
    finally:
        await pool.close()
    print("Applied:", ", ".join(applied) or "nothing new")


async def _account(settings: Settings, options: argparse.Namespace) -> None:
    from gatepass.clock import Clock
    from gatepass.i18n import as_locale
    from gatepass.panel import auth

    login = options.login.strip().lower()
    if not auth.LOGIN_FORM.fullmatch(login):
        raise SystemExit("A login has 2 to 40 small Latin letters, digits, dots, dashes, or _.")
    password_hash = await auth.hash_password(read_password())
    pool = await connect(settings.database_url.get_secret_value(), size=1)
    try:
        await migrate(pool)
        async with pool.acquire() as conn, conn.transaction():
            now = Clock().now()
            if options.action == "add":
                if not await auth.create_account(
                    conn, now, login, password_hash, options.role,
                    locale=as_locale(settings.default_locale), actor="console",
                ):  # fmt: skip
                    raise SystemExit(f"{login} already exists.")
            else:
                account = await conn.fetchval("select id from accounts where login = $1", login)
                if account is None:
                    raise SystemExit(f"There is no {login}.")
                await auth.change_account(
                    conn, now, account, actor="console", password_hash=password_hash
                )
    finally:
        await pool.close()
    print("Done.")


async def _demo(settings: Settings) -> None:
    from gatepass.demo import run_demo

    passwords = {login: secrets.token_urlsafe(12) for login in ("olena", "marko")}
    print(f"The panel opens at http://{settings.panel_host}:{settings.panel_port}")
    for login, role in (("olena", "owner"), ("marko", "manager")):
        print(f"  {role}: {login} / {passwords[login]}")
    print("Everyone in it is invented. Press Ctrl+C to stop.", flush=True)
    await run_demo(settings, passwords)


def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog="gatepass", description=__doc__)
    commands = top.add_subparsers(dest="command", required=True)
    commands.add_parser("bot", help="run the bot")
    commands.add_parser("panel", help="run the owner's panel")
    commands.add_parser("migrate", help="create or update the tables")
    commands.add_parser("demo", help="a made-up business in an empty database, without Telegram")
    account = commands.add_parser("account", help="accounts of the panel")
    actions = account.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="create an account; the password is read from the input")
    add.add_argument("login")
    add.add_argument("--role", choices=("owner", "manager"), default="owner")
    actions.add_parser("password", help="set a new password").add_argument("login")
    return top


def main(arguments: Sequence[str] | None = None) -> None:
    options = parser().parse_args(arguments)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # aiohttp and aiogram log addresses, and the address of a Telegram call holds the token.
    logging.getLogger("aiogram").setLevel(logging.WARNING)
    try:
        settings = Settings()
    except ValidationError as error:
        problems = "; ".join(
            f"GATEPASS_{'_'.join(map(str, e['loc'])).upper()}: {e['msg']}" for e in error.errors()
        )
        raise SystemExit(f"Wrong settings. {problems}") from None

    task: Coroutine[Any, Any, None]
    if options.command == "bot":
        task = _bot(settings)
    elif options.command == "panel":
        from gatepass.panel.app import run_panel

        task = run_panel(settings)
    elif options.command == "migrate":
        task = _migrate(settings)
    elif options.command == "demo":
        task = _demo(settings.model_copy(update={"panel_secure_cookie": False}))
    else:
        task = _account(settings, options)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(task)


if __name__ == "__main__":
    main()
