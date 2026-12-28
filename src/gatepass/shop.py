"""Plans, codes, orders and the last check before Telegram takes the money."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from gatepass.access import raise_attention, recompute, record
from gatepass.db import Conn, Row
from gatepass.i18n import as_locale
from gatepass.outbox import enqueue
from gatepass.payments import PERIOD_DAYS, order_id_from, payload_for
from gatepass.say import Voice, plain, plan_title
from gatepass.settle import settle

ORDER_LIFE = timedelta(hours=1)
PROMO_HOLD = timedelta(minutes=15)  # between our yes and the news about the payment
MAX_QUESTIONS = 5  # one person must not bury the questions of all the others
RENEWAL_FROM = timedelta(days=PERIOD_DAYS - 2)  # since the last paid month began
RENEWAL_UNTIL = timedelta(days=PERIOD_DAYS + 7)
CHECKOUT_LIMIT = timedelta(seconds=9)  # Telegram waits for ten


@dataclass(frozen=True, slots=True)
class Quote:
    stars: int
    days: int | None
    promo: Row | None


async def on_sale(conn: Conn) -> list[Row]:
    """A plan is on sale when it opens at least one linked chat."""
    return await conn.fetch(
        "select p.* from plans p where p.active and exists (select from plan_chats pc"
        " join chats c on c.id = pc.chat_id where pc.plan_id = p.id and c.state = 'linked')"
        " order by p.position, p.id"
    )


async def find_plan(conn: Conn, plan_id: int) -> Row | None:
    return next((plan for plan in await on_sale(conn) if plan["id"] == plan_id), None)


async def chat_titles(conn: Conn, plan_id: int) -> list[str]:
    rows = await conn.fetch(
        "select c.title from plan_chats pc join chats c on c.id = pc.chat_id"
        " where pc.plan_id = $1 and c.state = 'linked' order by c.title, c.id",
        plan_id,
    )
    return [row["title"] for row in rows]


async def current_terms(conn: Conn) -> Row | None:
    return await conn.fetchrow("select * from terms order by version desc limit 1")


async def has_agreed(conn: Conn, person: Row) -> bool:
    terms = await current_terms(conn)
    return terms is None or person["terms_version"] == terms["version"]


async def find_promo(
    conn: Conn, now: datetime, person_id: int, code: str | None, *, order_id: UUID | None = None
) -> Row | None:
    """A code that this person could use now, for some plan.

    With an `order_id` the money is about to be taken: the code is locked, and another order
    of the same person that has just been let through counts as used.
    """
    if not code:
        return None
    if order_id is not None:
        await conn.execute("select from promos where code = $1 for update", code)
    promo = await conn.fetchrow("select * from promos where code = $1", code)
    if (
        promo is None
        or not promo["active"]
        or (promo["valid_until"] is not None and promo["valid_until"] <= now)
    ):
        return None
    used = await conn.fetchrow(
        "select count(*) filter (where person_id = $2 and (state = 'paid'"
        "   or ($4::uuid is not null and id <> $4 and promo_held_until > $3))) as mine,"
        " count(*) filter (where state = 'paid' or (promo_held_until > $3 and person_id <> $2))"
        " as taken from orders where promo_id = $1",
        promo["id"], person_id, now, order_id,
    )  # fmt: skip
    assert used is not None  # noqa: S101 - an aggregate always returns a row
    if used["mine"] or (promo["max_uses"] is not None and used["taken"] >= promo["max_uses"]):
        return None
    return promo


def fits(promo: Row, plan: Row) -> bool:
    if promo["plan_id"] not in (None, plan["id"]):
        return False
    if promo["effect"] == "percent":
        return not plan["recurring"]  # Telegram repeats the first price for ever
    return plan["days"] is not None


def quote(plan: Row, promo: Row | None) -> Quote:
    stars, days = plan["stars"], plan["days"]
    if promo is None or not fits(promo, plan):
        return Quote(stars, days, None)
    if promo["effect"] == "percent":
        return Quote(max(1, stars - stars * promo["amount"] // 100), days, promo)
    return Quote(stars, days + promo["amount"], promo)


async def open_order(conn: Conn, now: datetime, person: Row, plan: Row) -> None:
    """Write the order down and ask for an invoice. The price is fixed here."""
    promo = await find_promo(conn, now, person["id"], person["promo_code"])
    offer = quote(plan, promo)
    order_id = uuid4()
    await conn.execute(
        "insert into orders (id, person_id, plan_id, promo_id, stars, days, recurring, state,"
        " created_at, expires_at) values ($1, $2, $3, $4, $5, $6, $7, 'open', $8, $9)",
        order_id, person["id"], plan["id"], offer.promo["id"] if offer.promo else None,
        offer.stars, offer.days, plan["recurring"], now, now + ORDER_LIFE,
    )  # fmt: skip
    locale = as_locale(person["locale"])
    await enqueue(
        conn, now, "invoice", lane=f"person:{person['id']}", person_id=person["id"],
        data={
            "title": plan_title(plan, locale),
            "about": plan[f"about_{locale}"],
            "stars": offer.stars,
            "recurring": plan["recurring"],
            "payload": payload_for(order_id),
        },
    )  # fmt: skip


async def check_out(
    conn: Conn, now: datetime, person: Row, *,
    query_id: str, payload: str, stars: int, currency: str,
) -> str | None:  # fmt: skip
    """Say yes or no before Telegram takes the money. Returns the reason for a no."""
    problem = await _problem(conn, now, person, payload, stars, currency)
    await enqueue(
        conn, now, "answer_checkout", lane=f"checkout:{query_id}", urgent=True,
        key=f"checkout:{query_id}", deadline=now + CHECKOUT_LIMIT,
        data={
            "id": query_id,
            "refusal": plain(as_locale(person["locale"]), problem) if problem else None,
        },
    )  # fmt: skip
    return problem


async def _problem(
    conn: Conn, now: datetime, person: Row, payload: str, stars: int, currency: str
) -> str | None:
    order = await conn.fetchrow(
        "select o.*, s.state as subscription, a.forever as owned,"
        " (select max(l.happened_at) from ledger l where l.order_id = o.id"
        "   and l.kind = 'payment') as last_paid"
        " from orders o left join subscriptions s on s.order_id = o.id"
        " left join access a on a.person_id = o.person_id and a.plan_id = o.plan_id"
        " where o.id = $1",
        order_id_from(payload),
    )
    if order is None:
        return "checkout.unknown"
    if order["person_id"] != person["id"]:
        return "checkout.other"
    if currency != "XTR" or stars != order["stars"]:
        return "checkout.price"
    if order["owned"]:
        return "checkout.forever"
    if order["recurring"] and order["subscription"] in ("canceled", "stopped"):
        # Its link still works in Telegram. Paying there would start a new subscription with
        # the old price and the old terms, so it needs a new order like any other purchase.
        return "checkout.expired"
    if order["state"] == "paid":
        # The documentation does not say whether a renewal asks first. If it does, let it pass
        # when the last paid month is nearly over, and refuse a second payment before that.
        # Free days on top of it do not matter: Telegram counts its own thirty.
        last = order["last_paid"]
        if not order["recurring"] or last is None or now <= last + RENEWAL_FROM:
            return "checkout.paid"
        # Long after the end nothing is being renewed. The person canceled while the bot was off,
        # and Telegram keeps such news for one day only.
        return None if now <= last + RENEWAL_UNTIL else "checkout.expired"
    if now >= order["expires_at"]:
        return "checkout.expired"
    if await find_plan(conn, order["plan_id"]) is None:
        return "checkout.closed"
    if not await has_agreed(conn, person):
        return "checkout.terms"
    if order["promo_id"] is not None:
        code = await conn.fetchval("select code from promos where id = $1", order["promo_id"])
        if await find_promo(conn, now, person["id"], code, order_id=order["id"]) is None:
            held = await conn.fetchval(
                "select true from orders where promo_id = $1 and person_id = $2 and id <> $3"
                " and state = 'open' and promo_held_until > $4 limit 1",
                order["promo_id"], person["id"], order["id"], now,
            )  # fmt: skip
            return "checkout.promo.held" if held else "checkout.promo"
        await conn.execute(
            "update orders set promo_held_until = $2 where id = $1",
            order["id"], now + PROMO_HOLD,
        )  # fmt: skip
    return None


async def start_trial(conn: Conn, now: datetime, voice: Voice, person: Row, plan: Row) -> bool:
    if not await may_try(conn, person["id"], plan):
        return False
    entry_id = await record(
        conn, now, "trial", person_id=person["id"], plan_id=plan["id"],
        days=plan["trial_days"], source="bot", actor=f"tg:{person['id']}",
    )  # fmt: skip
    if entry_id is None:
        return False
    access = await recompute(conn, now, person["id"], plan["id"])
    await voice.tell(
        conn, now, person, "trial.started",
        title=plan_title(plan, as_locale(person["locale"])), until=access.until,
    )  # fmt: skip
    await settle(conn, now, person["id"], reason="trial", invite=True)
    return True


async def may_try(conn: Conn, person_id: int, plan: Row) -> bool:
    """Free days are for newcomers: once, and not after having had the plan."""
    if not plan["trial_days"]:
        return False
    had = await conn.fetchval(
        "select true from ledger where person_id = $1 and plan_id = $2 limit 1",
        person_id, plan["id"],
    )  # fmt: skip
    return not had


async def ask_support(conn: Conn, now: datetime, voice: Voice, person: Row, body: str) -> None:
    waiting = await conn.fetchval(
        "select count(*) from support where person_id = $1 and answered_at is null", person["id"]
    )
    if waiting >= MAX_QUESTIONS:
        await voice.tell(conn, now, person, "support.wait")
        return
    question_id = await conn.fetchval(
        "insert into support (person_id, body, created_at) values ($1, $2, $3) returning id",
        person["id"], body[:2000], now,
    )  # fmt: skip
    await raise_attention(
        conn, now, f"support:{question_id}", "support",
        person_id=person["id"], support_id=question_id,
    )  # fmt: skip
    await voice.tell(conn, now, person, "support.kept")
    await voice.tell_owners(conn, now, "owner.support", name=person["name"], body=body[:2000])
