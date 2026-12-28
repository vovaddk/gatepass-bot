"""Numbers for the owner. All of them are worked out from the ledger."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from gatepass.db import Conn, Row
from gatepass.ledger import Access, Entry, work_out

MONTH = timedelta(days=30)
STEPS = 6
NO_GRACE = timedelta(0)


@dataclass(frozen=True, slots=True)
class MonthOfMoney:
    first_day: date
    received: int
    returned: int
    payments: int


def _back(first_day: date, months: int) -> date:
    index = first_day.year * 12 + first_day.month - 1 - months
    return date(index // 12, index % 12 + 1, 1)


async def money_by_month(
    conn: Conn, now: datetime, zone: ZoneInfo, months: int = 12
) -> list[MonthOfMoney]:
    this = now.astimezone(zone).date().replace(day=1)
    start = _back(this, months - 1)
    rows = await conn.fetch(
        "select date_trunc('month', happened_at at time zone $1)::date as month,"
        " coalesce(sum(stars) filter (where kind = 'payment'), 0)::bigint as received,"
        " coalesce(-sum(stars) filter (where kind = 'refund'), 0)::bigint as returned,"
        " count(*) filter (where kind = 'payment') as payments"
        " from ledger where kind in ('payment', 'refund')"
        " and happened_at >= ($2::date::timestamp at time zone $1) group by 1",
        zone.key, start,
    )  # fmt: skip
    found = {row["month"]: row for row in rows}
    result = []
    for n in reversed(range(months)):
        month = _back(this, n)
        row = found.get(month)
        result.append(
            MonthOfMoney(month, row["received"], row["returned"], row["payments"])
            if row
            else MonthOfMoney(month, 0, 0, 0)
        )
    return result


async def right_now(conn: Conn, now: datetime) -> Row:
    """People, not passes: somebody with two plans is counted once, by the best of them."""
    row = await conn.fetchrow(
        "with best as (select person_id, min(case"
        "   when basis = 'payment' and (forever or until > $1) then 1"
        "   when basis = 'grant' then 2 when basis = 'trial' then 3 else 4 end) as rank"
        "   from access where forever or leave_at > $1 group by person_id)"
        " select count(*) as everyone, count(*) filter (where rank = 1) as paid,"
        " count(*) filter (where rank = 2) as granted, count(*) filter (where rank = 3) as trial,"
        " count(*) filter (where rank = 4) as grace,"
        " (select count(distinct person_id) from subscriptions where state = 'active') as renewing"
        " from best",
        now,
    )
    assert row is not None  # noqa: S101 - an aggregate always returns a row
    return row


@dataclass(frozen=True, slots=True)
class Cohort:
    """People who paid for the first time in one month.

    `kept[n]` is (people who still had paid access n+1 months after their first payment, people
    for whom that day has already come). A month here is 30 days.
    """

    first_day: date
    size: int
    kept: tuple[tuple[int, int], ...]


async def retention(conn: Conn, now: datetime, zone: ZoneInfo, cohorts: int = 6) -> list[Cohort]:
    first_month = _back(now.astimezone(zone).date().replace(day=1), cohorts - 1)
    rows = await conn.fetch(
        "with payers as (select person_id from ledger p where kind = 'payment'"
        "   and not exists (select from ledger r where r.kind = 'refund'"
        "     and r.charge_id = p.charge_id)"
        "   group by person_id having min(happened_at) >= ($1::date::timestamp at time zone $2))"
        " select person_id, plan_id, id, kind, happened_at, days, forever, charge_id, paid_until,"
        " cuts_through from ledger where person_id in (select person_id from payers)"
        " and kind in ('payment', 'refund', 'revoke') order by person_id, id",
        first_month, zone.key,
    )  # fmt: skip
    people: dict[int, dict[int, list[Entry]]] = defaultdict(lambda: defaultdict(list))
    for row in rows:
        values = dict(row)
        people[values.pop("person_id")][values.pop("plan_id")].append(Entry(**values))

    sizes: dict[date, int] = defaultdict(int)
    kept: dict[date, list[list[int]]] = defaultdict(lambda: [[0, 0] for _ in range(STEPS)])
    for plans in people.values():
        first = _first_payment(plans)
        month = first.astimezone(zone).date().replace(day=1)
        sizes[month] += 1
        for step in range(STEPS):
            # One day of patience: a renewal arrives at the end of a month, not before it.
            day = first + MONTH * (step + 1) + timedelta(days=1)
            if day > now:
                break
            kept[month][step][1] += 1
            kept[month][step][0] += any(paid_at(entries, day) for entries in plans.values())
    return [
        Cohort(month, sizes[month], tuple((a, b) for a, b in kept[month]))
        for month in (_back(first_month, -n) for n in range(cohorts))
        if sizes[month]
    ]


def _first_payment(plans: dict[int, list[Entry]]) -> datetime:
    returned = {e.charge_id for entries in plans.values() for e in entries if e.kind == "refund"}
    return min(
        entry.happened_at
        for entries in plans.values()
        for entry in entries
        if entry.kind == "payment" and entry.charge_id not in returned
    )


def paid_at(entries: list[Entry], day: datetime) -> bool:
    """Whether paid access was open on a day in the past. Refunded money never counts."""
    known = [e for e in entries if e.kind == "refund" or e.happened_at <= day]
    access: Access = work_out(known, NO_GRACE)
    return access.is_paid_up(day)


LEAVING = (
    "select a.person_id, a.plan_id, a.until, a.leave_at, a.basis, p.name, p.username,"
    " pl.name_en, pl.name_uk, (select s.state from subscriptions s"
    "   where s.person_id = a.person_id and s.plan_id = a.plan_id"
    "   order by s.updated_at desc limit 1) as subscription"
    " from access a join people p on p.id = a.person_id join plans pl on pl.id = a.plan_id"
)


async def leaving_soon(conn: Conn, now: datetime, days: int = 7, limit: int = 8) -> list[Row]:
    """Access that ends soon and will not renew by itself."""
    return await conn.fetch(
        f"select * from ({LEAVING} where not a.forever and a.until > $1"  # noqa: S608
        " and a.until < $2) soon where subscription is distinct from 'active'"
        " order by until, person_id limit $3",
        now, now + timedelta(days=days), limit,
    )  # fmt: skip


@dataclass(frozen=True, slots=True)
class DayAhead:
    day: date
    renewing: int
    ending: int


async def ending_by_day(
    conn: Conn, now: datetime, zone: ZoneInfo, days: int = 14
) -> list[DayAhead]:
    """How many passes run out on each of the next days, and how many of them renew."""
    today = now.astimezone(zone).date()
    rows = await conn.fetch(
        "select (a.until at time zone $2)::date as day, count(*) filter (where s.live) as renewing,"
        " count(*) filter (where s.live is null) as ending from access a"
        " left join lateral (select true as live from subscriptions s where s.state = 'active'"
        "   and s.person_id = a.person_id and s.plan_id = a.plan_id limit 1) s on true"
        " where not a.forever and a.until > $1 and (a.until at time zone $2)::date < $3 group by 1",
        now, zone.key, today + timedelta(days=days),
    )  # fmt: skip
    found = {row["day"]: row for row in rows}
    result = []
    for n in range(days):
        day = today + timedelta(days=n)
        row = found.get(day)
        result.append(DayAhead(day, row["renewing"] if row else 0, row["ending"] if row else 0))
    return result


async def why_people_left(conn: Conn, now: datetime, days: int = 30) -> dict[str, int]:
    """Access that ended in the last days and was not renewed, by what came last."""
    rows = await conn.fetch(
        "select case last.kind when 'refund' then 'refunded' when 'revoke' then 'revoked'"
        "   else case when a.basis = 'trial' then 'trial_over' when a.basis = 'grant'"
        "     then 'grant_over' when s.state = 'failed' then 'renewal_failed'"
        "     when s.state in ('canceled', 'stopped') then 'renewal_canceled'"
        "     else 'not_renewed' end end as reason, count(*) as people"
        " from access a"
        " cross join lateral (select kind, happened_at from ledger l where l.person_id ="
        "   a.person_id and l.plan_id = a.plan_id order by id desc limit 1) last"
        " left join lateral (select state from subscriptions s where s.person_id = a.person_id"
        "   and s.plan_id = a.plan_id order by updated_at desc limit 1) s on true"
        " where not a.forever and (a.leave_at is null or a.leave_at <= $1)"
        " and coalesce(a.leave_at, last.happened_at) > $2"
        " and not exists (select from access other where other.person_id = a.person_id"
        "   and (other.forever or other.leave_at > $1))"
        " group by 1 order by 2 desc, 1",
        now, now - timedelta(days=days),
    )  # fmt: skip
    return {row["reason"]: row["people"] for row in rows}
