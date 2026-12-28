"""A real browser in front of `gatepass demo`, started the way the README says."""

import asyncio
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
from playwright.sync_api import Browser, ConsoleMessage, Page, Playwright, sync_playwright

BROWSERS = os.environ.get("GATEPASS_TEST_BROWSERS", "chromium").split()


@dataclass(frozen=True)
class Demo:
    url: str
    owner: str
    manager: str
    database: str


def _run(url: str, command: str) -> None:
    async def run() -> None:
        conn = await asyncpg.connect(url)
        await conn.execute(command)
        await conn.close()

    # Playwright keeps a loop running in this thread, so this one needs a thread of its own.
    with ThreadPoolExecutor(1) as thread:
        thread.submit(asyncio.run, run()).result()


@pytest.fixture(scope="session")
def demo(server_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Demo]:
    name = f"gatepass_demo_{uuid4().hex[:12]}"
    _run(f"{server_url}/postgres", f"create database {name}")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    folder = tmp_path_factory.mktemp("demo")
    log = folder / "log.txt"
    settings = {
        "GATEPASS_DATABASE_URL": f"{server_url}/{name}",
        "GATEPASS_PANEL_PORT": str(port),
        "PYTHONUTF8": "1",
    }
    with log.open("wb") as output:
        process = subprocess.Popen(
            [sys.executable, "-m", "gatepass.cli", "demo"],
            cwd=folder, env=os.environ | settings, stdout=output, stderr=output,
        )  # fmt: skip
    try:
        url = f"http://127.0.0.1:{port}"
        _wait(process, f"{url}/healthz", log)
        told = log.read_text("utf-8")
        passwords = dict(re.findall(r"(owner|manager): \w+ / (\S+)", told))
        yield Demo(url, passwords["owner"], passwords["manager"], f"{server_url}/{name}")
    finally:
        process.terminate()
        process.wait(20)
        _run(f"{server_url}/postgres", f"drop database if exists {name} with (force)")


def _wait(process: subprocess.Popen[bytes], url: str, log: Path) -> None:
    for _ in range(600):
        if process.poll() is not None:
            break
        try:
            with urllib.request.urlopen(url, timeout=2):  # noqa: S310
                return
        except OSError:
            time.sleep(0.1)
    raise AssertionError(f"the demo did not start:\n{log.read_text('utf-8')}")


@pytest.fixture(scope="session")
def playwright() -> Iterator[Playwright]:
    with sync_playwright() as running:
        yield running


@pytest.fixture(scope="session", params=BROWSERS)
def browser(playwright: Playwright, request: pytest.FixtureRequest) -> Iterator[Browser]:
    opened = getattr(playwright, request.param).launch()
    yield opened
    opened.close()


class Desk:
    """One signed-in tab. Remembers everything the browser complained about."""

    def __init__(self, browser: Browser, demo: Demo, **options: object) -> None:
        self.demo = demo
        self.context = browser.new_context(base_url=demo.url, **options)  # type: ignore[arg-type]
        self.context.set_default_timeout(15_000)
        self.complaints: list[str] = []
        self.page: Page = self.context.new_page()
        self.page.on("console", self._listen)
        self.page.on("pageerror", lambda e: self.complaints.append(str(e)))

    def _listen(self, said: ConsoleMessage) -> None:
        # WebKit explains why shared memory is off. A panel without scripts has no use for it.
        if said.type in ("error", "warning") and "not cross-origin isolated" not in said.text:
            self.complaints.append(said.text)

    def enter(self, login: str = "olena") -> "Desk":
        self.page.goto("/login")
        self.page.get_by_label("Login").or_(self.page.get_by_label("Логін")).fill(login)
        password = self.demo.owner if login == "olena" else self.demo.manager
        self.page.locator("#password").fill(password)
        self.page.keyboard.press("Enter")
        self.page.wait_for_url(f"{self.demo.url}/")
        return self


@pytest.fixture
def desk(browser: Browser, demo: Demo) -> Iterator[Desk]:
    opened = Desk(browser, demo, locale="en", viewport={"width": 1280, "height": 900}).enter()
    yield opened
    opened.context.close()
    assert not opened.complaints, "\n".join(opened.complaints)


@pytest.fixture
def phone(browser: Browser, demo: Demo) -> Iterator[Desk]:
    opened = Desk(browser, demo, locale="en", viewport={"width": 360, "height": 740}).enter()
    yield opened
    opened.context.close()
    assert not opened.complaints, "\n".join(opened.complaints)
