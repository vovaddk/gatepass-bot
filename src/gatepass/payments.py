"""Money that came in and went back. Telegram's payment id makes every entry unique."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from gatepass.access import raise_attention, recompute, record
from gatepass.db import Conn, Row, journal
from gatepass.i18n import as_locale
from gatepass.ledger import Access
from gatepass.outbox import enqueue
from gatepass.say import Voice, plan_title
from gatepass.settle import settle

PERIOD_DAYS = 30
_PREFIX = "gp1:"


def payload_for(order_id: UUID) -> str:
    return f"{_PREFIX}{order_id.hex}"


def order_id_from(payload: str) -> UUID | None:
    if not payload.startswith(_PREFIX):
        return None
    try:
        return UUID(hex=payload.removeprefix(_PREFIX))
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class Payment:
    charge_id: str
    payload: str
    stars: int
    happened_at: datetime
    source: str
    paid_until: datetime | None = None
    starts_subscription: bool = False


async def record_payment(
    conn: Conn, now: datetime, voice: Voice, person: Row, payment: Payment
) -> bool:
    """Count one payment, exactly once. The caller holds the lock on the person."""
    order_id = order_id_from(payment.payload)
    order = await conn.fetchrow("select * from orders where id = $1", order_id)
    if order is None:
        await _unmatched(conn, now, voice, person, payment)
        return False
    renewal = order["recurring"] and await conn.fetchval(
        "select true from ledger where order_id = $1 and kind = 'payment' limit 1", order_id
    )
    entry_id = await record(
        conn, now, "payment",
        person_id=person["id"], plan_id=order["plan_id"], order_id=order_id,
        charge_id=payment.charge_id, stars=payment.stars,
        days=PERIOD_DAYS if renewal else order["days"], forever=order["days"] is None,
        paid_until=payment.paid_until, happened_at=payment.happened_at,
        source=payment.source, actor="telegram",
    )  # fmt: skip
    if order["recurring"]:
        # Also for a payment that is already in the ledger: the book of stars does not say that
        # a subscription began, and it may have been read before this news came.
        await _notice_second_subscription(conn, now, order, payment, known=entry_id is None)
    if entry_id is None:
        return False

    await conn.execute(
        "update orders set state = 'paid', paid_at = coalesce(paid_at, $2) where id = $1",
        order_id, payment.happened_at,
    )  # fmt: skip
    if order["promo_id"] is not None:
        await conn.execute("update people set promo_code = null where id = $1", person["id"])
    if payment.stars != order["stars"]:
        await raise_attention(
            conn, now, f"amount:{payment.charge_id}", "amount_differs",
            person_id=person["id"], paid=payment.stars, expected=order["stars"],
        )  # fmt: skip
    if order["recurring"]:
        await conn.execute(
            "insert into subscriptions (order_id, person_id, plan_id, first_charge_id, state,"
            " updated_at) values ($1, $2, $3, $4, 'active', $5)"
            " on conflict (order_id) do update set state = 'active',"
            " updated_at = excluded.updated_at",
            order_id, person["id"], order["plan_id"], payment.charge_id, now,
        )  # fmt: skip

    if await conn.fetchval(
        "select true from ledger where charge_id = $1 and kind = 'refund'", payment.charge_id
    ):
        # The news came in the wrong order: this money has already gone back.
        await stop_subscriptions(conn, now, person["id"], order["plan_id"])
    access = await recompute(conn, now, person["id"], order["plan_id"])
    await _thank(conn, now, voice, person, order["plan_id"], access, renewal=bool(renewal))
    if access.forever:
        await _stop_paying_for_what_is_owned(conn, now, voice, person, order["plan_id"])
    await settle(conn, now, person["id"], reason="payment", invite=True)
    return True


async def _notice_second_subscription(
    conn: Conn, now: datetime, order: Row, payment: Payment, *, known: bool
) -> None:
    """One link can be paid twice, and the book of stars does not say which payment is a start.

    Two payments within a day are two subscriptions, because a renewal takes a month. When they
    are the first two, both are starts. Later one of them may be a renewal: then ask a human,
    because a wrong guess would stop the wrong subscription.
    """
    if payment.starts_subscription:
        await _keep_newest_subscription(conn, now, order, payment.charge_id, known=known)
        return
    others = await conn.fetchrow(
        "select coalesce(bool_or(happened_at >= $3), false) as near,"
        " coalesce(bool_or(happened_at < $3), false) as earlier from ledger"
        " where order_id = $1 and kind = 'payment' and charge_id <> $2 and happened_at <= $4",
        order["id"], payment.charge_id,
        payment.happened_at - timedelta(days=1), payment.happened_at + timedelta(days=1),
    )  # fmt: skip
    if others is None or not others["near"]:
        return
    if not others["earlier"]:
        await _keep_newest_subscription(conn, now, order, payment.charge_id, known=known)
    elif not known:
        await raise_attention(
            conn, now, f"two:{order['id']}", "two_subscriptions",
            person_id=order["person_id"], charge_id=payment.charge_id,
        )  # fmt: skip


async def _keep_newest_subscription(
    conn: Conn, now: datetime, order: Row, charge_id: str, *, known: bool
) -> None:
    """One link was paid twice, so Telegram renews two subscriptions. Stop the older one."""
    current = await conn.fetchrow(
        "select first_charge_id, state from subscriptions where order_id = $1 for update",
        order["id"],
    )
    if current is None or current["first_charge_id"] == charge_id:
        return
    newest, older = await conn.fetch(
        "select charge_id from ledger where kind = 'payment' and charge_id = any($1)"
        " order by happened_at desc, id desc",
        [charge_id, current["first_charge_id"]],
    )
    await _stop(conn, now, order["person_id"], older["charge_id"])
    if known and current["state"] == "stopped":
        await _stop(conn, now, order["person_id"], newest["charge_id"])
    await conn.execute(
        "update subscriptions set first_charge_id = $2 where order_id = $1",
        order["id"], newest["charge_id"],
    )  # fmt: skip


async def _stop(conn: Conn, now: datetime, person_id: int, first_charge_id: str) -> None:
    key = f"stop:{first_charge_id}"
    added = await enqueue(
        conn, now, "stop_subscription", lane=f"person:{person_id}", person_id=person_id,
        key=key, data={"charge_id": first_charge_id},
    )  # fmt: skip
    if added is None:
        # Once is enough, but only if it worked.
        await conn.execute(
            "update outbox set state = 'waiting', attempts = 0, run_at = $2, error = null,"
            " closed_at = null where dedupe_key = $1 and state in ('failed', 'dropped')",
            key, now,
        )  # fmt: skip


async def _thank(
    conn: Conn, now: datetime, voice: Voice, person: Row, plan_id: int, access: Access,
    *, renewal: bool,
) -> None:  # fmt: skip
    plan = await conn.fetchrow("select * from plans where id = $1", plan_id)
    assert plan is not None  # noqa: S101 - a foreign key guarantees it
    title = plan_title(plan, as_locale(person["locale"]))
    if access.forever:
        await voice.tell(conn, now, person, "paid.forever", title=title)
    elif access.until is not None:
        await voice.tell(
            conn, now, person, "paid.renewed" if renewal else "paid",
            title=title, until=access.until,
        )  # fmt: skip


async def _unmatched(
    conn: Conn, now: datetime, voice: Voice, person: Row, payment: Payment
) -> None:
    known = await conn.fetchval(
        "select true from ledger where charge_id = $1 union all"
        " select true from attention where key = $2 limit 1",
        payment.charge_id, f"payment:{payment.charge_id}",
    )  # fmt: skip
    if known:
        return
    await raise_attention(
        conn, now, f"payment:{payment.charge_id}", "unmatched_payment",
        person_id=person["id"], charge_id=payment.charge_id, stars=payment.stars,
        payload=payment.payload[:128], happened_at=payment.happened_at.isoformat(),
    )  # fmt: skip
    await voice.tell_owners(
        conn, now, "owner.unmatched", stars=payment.stars, name=person["name"],
        dedupe=f"unmatched:{payment.charge_id}",
    )  # fmt: skip


async def assign_payment(
    conn: Conn, now: datetime, voice: Voice, person: Row, *,
    charge_id: str, stars: int, happened_at: datetime, plan: Row, actor: str,
) -> bool:  # fmt: skip
    """The owner says which plan an unmatched payment was for."""
    entry_id = await record(
        conn, now, "payment", person_id=person["id"], plan_id=plan["id"], charge_id=charge_id,
        stars=stars, days=plan["days"], forever=plan["days"] is None, happened_at=now,
        source="panel", actor=actor, note=f"paid {happened_at.isoformat()}",
    )  # fmt: skip
    if entry_id is None:
        return False
    access = await recompute(conn, now, person["id"], plan["id"])
    await _thank(conn, now, voice, person, plan["id"], access, renewal=False)
    await settle(conn, now, person["id"], reason="payment", invite=True)
    return True


async def ask_for_refund(
    conn: Conn, now: datetime, person_id: int, charge_id: str, *, actor: str, reason: str
) -> bool:
    """Start a refund. From this moment the plan lets nobody new in, see `may_enter`."""
    payment = await conn.fetchrow(
        "select plan_id, stars from ledger p where charge_id = $1 and kind = 'payment'"
        " and person_id = $2 and not exists (select from ledger r where r.kind = 'refund'"
        " and r.charge_id = p.charge_id)",
        charge_id, person_id,
    )  # fmt: skip
    if payment is None:
        return False
    started = await conn.fetchval(
        "insert into refunds (charge_id, person_id, plan_id, stars, state, requested_by,"
        " reason, created_at) values ($1, $2, $3, $4, 'asked', $5, $6, $7)"
        " on conflict (charge_id) do update set state = 'asked', error = null,"
        " requested_by = excluded.requested_by, reason = excluded.reason,"
        " created_at = excluded.created_at, settled_at = null"
        " where refunds.state = 'failed' returning true",
        charge_id, person_id, payment["plan_id"], payment["stars"], actor, reason, now,
    )  # fmt: skip
    if not started:
        return False
    await enqueue(
        conn, now, "refund", lane=f"person:{person_id}", person_id=person_id,
        data={"charge_id": charge_id, "stars": payment["stars"], "actor": actor},
    )  # fmt: skip
    await journal(
        conn, now, actor, "refund.asked", person_id=person_id, plan_id=payment["plan_id"],
        charge_id=charge_id, stars=payment["stars"], reason=reason,
    )  # fmt: skip
    return True


async def record_refund(
    conn: Conn, now: datetime, voice: Voice, person: Row, *,
    charge_id: str, stars: int, happened_at: datetime, source: str, actor: str,
    payload: str = "",
) -> bool:  # fmt: skip
    """Money went back. It may be news from Telegram before we know about the payment."""
    target = await conn.fetchrow(
        "select person_id, plan_id, order_id from ledger where charge_id = $1 and kind = 'payment'",
        charge_id,
    ) or await conn.fetchrow(
        "select person_id, plan_id, id as order_id from orders where id = $1",
        order_id_from(payload),
    )
    if target is None:
        await raise_attention(
            conn, now, f"refund:{charge_id}", "unmatched_refund",
            person_id=person["id"], charge_id=charge_id, stars=stars,
        )  # fmt: skip
        return False
    plan_id = target["plan_id"]
    entry_id = await record(
        conn, now, "refund", person_id=person["id"], plan_id=plan_id,
        order_id=target["order_id"], charge_id=charge_id, stars=-stars,
        happened_at=happened_at, source=source, actor=actor,
    )  # fmt: skip
    await conn.execute(
        "update refunds set state = 'done', settled_at = $2 where charge_id = $1"
        " and state <> 'done'",
        charge_id, now,
    )  # fmt: skip
    if entry_id is None:
        return False
    await stop_subscriptions(conn, now, person["id"], plan_id)
    await recompute(conn, now, person["id"], plan_id)
    await voice.tell(conn, now, person, "refunded", stars=stars)
    await settle(conn, now, person["id"], reason="refund")
    return True


async def stop_subscriptions(conn: Conn, now: datetime, person_id: int, plan_id: int) -> int:
    """Telegram must not go on charging for access that the bot has closed.

    A canceled one is stopped as well: the person could switch it on again, and Telegram's news
    names only the invoice. Returns how many were still going to renew.
    """
    rows = await conn.fetch(
        "with old as (select order_id, state from subscriptions where person_id = $1"
        " and plan_id = $2 and state <> 'stopped' for update)"
        " update subscriptions s set state = 'stopped', updated_at = $3 from old"
        " where s.order_id = old.order_id returning s.first_charge_id, old.state as was",
        person_id, plan_id, now,
    )  # fmt: skip
    for row in rows:
        await _stop(conn, now, person_id, row["first_charge_id"])
    return sum(row["was"] != "canceled" for row in rows)


async def _stop_paying_for_what_is_owned(
    conn: Conn, now: datetime, voice: Voice, person: Row, plan_id: int
) -> None:
    if await stop_subscriptions(conn, now, person["id"], plan_id):
        await voice.tell(conn, now, person, "paid.stopped_subscription")


async def subscription_changed(
    conn: Conn, now: datetime, voice: Voice, person: Row, payload: str, state: str
) -> None:
    """The person switched renewal off or on in Telegram, or a renewal did not go through."""
    if state not in ("canceled", "active", "failed"):
        return
    row = await conn.fetchrow(
        "update subscriptions s set state = $3, updated_at = $4 where order_id = $1"
        " and person_id = $2 and state <> $3 and state <> 'stopped' returning plan_id",
        order_id_from(payload), person["id"], state, now,
    )  # fmt: skip
    if row is None:
        return
    plan = await conn.fetchrow(
        "select p.*, a.until, a.leave_at, a.forever from plans p join access a"
        " on a.plan_id = p.id and a.person_id = $2 where p.id = $1",
        row["plan_id"], person["id"],
    )  # fmt: skip
    if plan is None or plan["forever"] or plan["until"] is None:
        return
    await voice.tell(
        conn, now, person, f"renewal.{state}",
        title=plan_title(plan, as_locale(person["locale"])),
        until=plan["until"], leave=plan["leave_at"],
    )  # fmt: skip
