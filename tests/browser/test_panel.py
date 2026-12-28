"""What only a browser can tell: layout, contrast, the keyboard and the focus."""

import re
from itertools import product

import pytest
from axe_playwright_python.sync_playwright import Axe
from playwright.sync_api import Browser, Locator, expect

from tests.browser.conftest import Demo, Desk

PATHS = ["/", "/people", "/support", "/payments", "/plans", "/plans/new", "/codes", "/chats",
         "/removals", "/journal", "/terms", "/team", "/nowhere"]  # fmt: skip
AXE = {"runOnly": ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa", "best-practice"]}


@pytest.mark.parametrize(
    ("lang", "theme", "width"),
    list(product(["en", "uk"], ["light", "dark"], [1280, 360])),
)
def test_every_page(browser: Browser, demo: Demo, lang: str, theme: str, width: int) -> None:
    """No page breaks the rules of accessibility or needs scrolling sideways."""
    size = {"width": width, "height": 800}
    desk = Desk(browser, demo, viewport=size, color_scheme=theme, locale=lang)
    page = desk.page
    wrong: list[str] = []
    try:
        page.goto("/login")
        wrong += look(desk, "/login")
        desk.enter()
        if page.locator("html").get_attribute("lang") != lang:
            if width < 700:
                page.get_by_role("button", name=re.compile("Menu|Меню")).click()
            page.locator(f'button[name="lang"][value="{lang}"]').click()
        expect(page.locator("html")).to_have_attribute("lang", lang)
        person = page.locator(".plain a").first.get_attribute("href")
        assert person
        for path in [*PATHS, person, "/plans/1"]:
            page.goto(path)
            closed = page.locator("main details:not([open]) > summary")
            for _ in range(min(3, closed.count())):
                closed.first.click()
            wrong += look(desk, path)
    finally:
        page.context.request.post(
            f"{demo.url}/look", form={"lang": "en", "back": "/"}, headers={"origin": demo.url}
        )
        desk.context.close()
    wrong += [complaint for complaint in desk.complaints if "404" not in complaint]
    assert not wrong, "\n".join(wrong)


def look(desk: Desk, path: str) -> list[str]:
    wider = desk.page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    wrong = [f"{path} is {wider}px too wide"] if wider > 0 else []
    found = Axe().run(desk.page, options=AXE)
    if found.violations_count:
        wrong.append(f"{path}\n{found.generate_report()}")
    return wrong


def reach(link: Locator, *, presses: int) -> None:
    """Safari passes links by unless its owner switches that on, and a test cannot."""
    browser = link.page.context.browser
    if browser and browser.browser_type.name == "webkit":
        link.focus()
    else:
        for _ in range(presses):
            link.page.keyboard.press("Tab")
    expect(link).to_be_focused()


def test_the_keyboard_is_enough(phone: Desk) -> None:
    page = phone.page
    skip = page.get_by_role("link", name="Skip to the content")
    reach(skip, presses=1)
    expect(skip).to_be_in_viewport()
    page.keyboard.press("Enter")
    expect(page.locator("main")).to_be_focused()

    menu = page.get_by_role("button", name=re.compile("Menu"))
    menu.focus()
    page.keyboard.press("Enter")
    expect(page.locator("#menu")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.locator("#menu")).to_be_hidden()
    expect(menu).to_be_focused()
    page.keyboard.press("Enter")
    reach(page.get_by_role("link", name="People"), presses=2)
    page.keyboard.press("Enter")
    expect(page.get_by_role("heading", level=1)).to_have_text("People")


def test_a_mistake_in_a_form_is_where_the_focus_goes(desk: Desk) -> None:
    page = desk.page
    page.goto("/people?show=ended")
    page.locator(".people a").first.click()
    form = page.locator('form[action$="/grant"]')
    form.get_by_label("Number of days").fill("9999")
    form.get_by_label("Reason").fill("A present")
    form.get_by_role("button", name="Give access").click()
    days = form.get_by_label("Number of days")
    expect(days).to_be_focused()
    expect(days).to_have_attribute("aria-invalid", "true")
    expect(days).to_have_accessible_description(re.compile("whole number"))
    expect(page).to_have_title(re.compile("^Error"))
    expect(form.get_by_label("Reason")).to_have_value("A present")
    desk.complaints.clear()  # the browser reports the answer 422 as an error

    days.fill("10")
    form.get_by_role("button", name="Give access").click()
    expect(page.get_by_role("status")).to_contain_text("Access is given")
    expect(page.locator(".s-until").first).to_be_visible()
    expect(page.locator(".log")).to_contain_text("A present")


def test_a_refund_takes_two_steps_and_reaches_the_bot(desk: Desk) -> None:
    page = desk.page
    page.goto("/payments?kind=payment")
    page.locator("tbody a").nth(30).click()
    row = page.locator(".rows > li").filter(has=page.locator(".k-payment")).first
    expect(row.get_by_role("button", name=re.compile("Return"))).to_be_hidden()
    row.get_by_text("Refund", exact=True).click()
    row.get_by_label("Reason").fill("Changed their mind")
    row.get_by_role("button", name=re.compile("Return")).click()
    expect(page.get_by_role("status")).to_contain_text("handed to Telegram")
    # The bot in the same demo talks to the stand-in and brings the money back.
    address = page.url.split("?")[0]
    for _ in range(40):
        page.goto(address)
        if page.locator(".k-refund").count():
            break
        page.wait_for_timeout(500)
    expect(page.locator(".k-refund").first).to_be_visible()


def test_the_theme_stays(desk: Desk) -> None:
    page = desk.page
    ground = "getComputedStyle(document.body).backgroundColor"
    light = page.evaluate(ground)
    page.get_by_role("button", name="Dark").click()
    expect(page.get_by_role("button", name="Dark")).to_have_attribute("aria-pressed", "true")
    dark = page.evaluate(ground)
    assert light != dark
    page.goto("/people")
    assert page.evaluate(ground) == dark
    expect(page.get_by_role("button", name="Dark")).to_have_attribute("aria-pressed", "true")


def test_a_manager_sees_no_buttons_that_do_not_work(browser: Browser, demo: Demo) -> None:
    desk = Desk(browser, demo, locale="en").enter("marko")
    page = desk.page
    page.goto("/removals")
    expect(page.get_by_text("Only an owner can decide this.")).to_be_visible()
    expect(page.get_by_role("button", name=re.compile("Remove"))).to_have_count(0)
    page.goto("/plans/1")
    expect(page.get_by_label("Price in Stars")).to_be_disabled()
    desk.context.close()


def test_the_crowd_is_kept(desk: Desk) -> None:
    page = desk.page
    page.goto("/")
    page.get_by_role("link", name="Look and decide").first.click()
    page.get_by_role("button", name="Keep them for 7 days").click()
    expect(page.get_by_role("status")).to_contain_text("Nobody will be removed")
    expect(page.get_by_text("No removals are waiting")).to_be_visible()
