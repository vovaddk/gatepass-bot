from datetime import UTC, datetime, timedelta
from itertools import pairwise
from random import Random

from hypothesis import given
from hypothesis import strategies as st

from gatepass.ledger import NO_ACCESS, Entry, spans, work_out

T0 = datetime(2027, 1, 1, tzinfo=UTC)
GRACE = timedelta(days=3)


def at(day: float) -> datetime:
    return T0 + timedelta(days=day)


def pay(entry_id: int, day: float, days: int | None = 30, **more: object) -> Entry:
    return Entry(
        entry_id, "payment", at(day), days=days, forever=days is None, charge_id=f"c{entry_id}",
        **more,  # type: ignore[arg-type]
    )  # fmt: skip


def refund(entry_id: int, day: float, of: int) -> Entry:
    return Entry(entry_id, "refund", at(day), charge_id=f"c{of}")


def test_nothing_gives_nothing() -> None:
    assert work_out([], GRACE) == NO_ACCESS
    assert not NO_ACCESS.allows(T0)


def test_days_add_up_and_grace_comes_last() -> None:
    access = work_out([pay(1, 0), pay(2, 10)], GRACE)
    assert access.until == at(60)
    assert access.leave_at == at(63)
    assert access.allows(at(62.9))
    assert not access.allows(at(63))
    assert not access.is_paid_up(at(61))


def test_after_a_gap_the_days_start_with_the_payment() -> None:
    assert work_out([pay(1, 0), pay(2, 32)], GRACE).until == at(62)


def test_a_refunded_payment_never_happened() -> None:
    assert work_out([pay(1, 0), refund(2, 5, of=1)], GRACE) == NO_ACCESS
    assert work_out([pay(1, 0), pay(2, 10), refund(3, 20, of=1)], GRACE).until == at(40)


def test_a_refund_known_before_its_payment() -> None:
    assert work_out([refund(1, 5, of=2), pay(2, 0)], GRACE) == NO_ACCESS


def test_for_life() -> None:
    access = work_out([pay(1, 0), pay(2, 10, None)], GRACE)
    assert access.forever
    assert access.allows(at(100_000))
    assert work_out([pay(1, 0), pay(2, 10, None), refund(3, 11, of=2)], GRACE).until == at(30)


def test_free_days_have_no_grace() -> None:
    access = work_out([Entry(1, "trial", at(0), days=7)], GRACE)
    assert access.leave_at == access.until == at(7)


def test_a_revoke_ends_access_at_once() -> None:
    access = work_out([pay(1, 0), Entry(2, "revoke", at(10), cuts_through=1)], GRACE)
    assert access.until == access.leave_at == at(10)


def test_a_revoke_also_ends_the_grace_days() -> None:
    access = work_out([pay(1, 0), Entry(2, "revoke", at(31), cuts_through=1)], GRACE)
    assert not access.allows(at(31))


def test_a_revoke_does_not_touch_a_payment_recorded_after_it() -> None:
    """Telegram cuts payment times to whole seconds, so this payment looks older."""
    entries = [pay(1, 0), Entry(2, "revoke", at(10), cuts_through=1), pay(3, 9.99999)]
    assert work_out(entries, GRACE).until == at(40)


def test_the_date_from_telegram_is_never_cut_short() -> None:
    assert work_out([pay(1, 0, paid_until=at(30.5))], GRACE).until == at(30.5)


histories = st.lists(
    st.tuples(st.floats(0, 400), st.one_of(st.none(), st.integers(1, 90)), st.booleans()),
    min_size=1,
    max_size=8,
)


def build(history: list[tuple[float, int | None, bool]]) -> list[Entry]:
    entries: list[Entry] = []
    for number, (day, days, is_refunded) in enumerate(history, start=1):
        entries.append(pay(number, day, days))
        if is_refunded:
            entries.append(refund(100 + number, day + 1, of=number))
    return entries


@given(histories, st.integers())
def test_the_order_of_recording_does_not_matter(
    history: list[tuple[float, int | None, bool]], seed: int
) -> None:
    entries = build(history)
    shuffled = entries.copy()
    Random(seed).shuffle(shuffled)
    assert work_out(entries, GRACE) == work_out(shuffled, GRACE)


@given(histories)
def test_refunding_everything_leaves_nothing(
    history: list[tuple[float, int | None, bool]],
) -> None:
    entries = build([(day, days, True) for day, days, _ in history])
    assert work_out(entries, GRACE) == NO_ACCESS


@given(histories, st.floats(0, 400), st.integers(1, 90))
def test_one_more_payment_never_shortens_access(
    history: list[tuple[float, int | None, bool]], day: float, days: int
) -> None:
    entries = build(history)
    before = work_out(entries, GRACE)
    after = work_out([*entries, pay(99, day, days)], GRACE)
    if before.forever:
        assert after.forever
    elif before.until is not None:
        assert after.until is not None
        assert after.until >= before.until


@given(histories)
def test_paid_time_is_never_longer_than_what_was_bought(
    history: list[tuple[float, int | None, bool]],
) -> None:
    kept = [(day, days or 1, gone) for day, days, gone in history]
    access = work_out(build(kept), GRACE)
    if access.until is not None:
        live = [(day, days) for day, days, gone in kept if not gone]
        assert access.until <= at(max(day for day, _ in live) + sum(days for _, days in live))


def revoke(entry_id: int, day: float, through: int) -> Entry:
    return Entry(entry_id, "revoke", at(day), cuts_through=through)


def test_ending_access_for_good_ends_it_now() -> None:
    access = work_out([pay(1, 0, None), revoke(2, 10, through=1)], GRACE)
    assert not access.forever
    assert access.until == at(10)
    assert not access.is_paid_up(at(10))


@given(histories, st.one_of(st.none(), st.tuples(st.integers(1, 8), st.floats(0, 50))))
def test_the_picture_agrees_with_the_sum(
    history: list[tuple[float, int | None, bool]], cut: tuple[int, float] | None
) -> None:
    """What the panel draws and what opens the door are told by the same entries."""
    entries = build(history)
    last = max(entry.happened_at for entry in entries)
    if cut is not None:
        last += timedelta(days=cut[1])
        entries.append(Entry(500, "revoke", last, cuts_through=cut[0]))
    access = work_out(entries, GRACE)
    told = spans(entries)
    for hours in (0, 1, 24, 700, 5000, 20000):
        moment = last + timedelta(hours=hours)
        covered = any(s.start <= moment and (s.end is None or moment < s.end) for s in told)
        assert covered == access.is_paid_up(moment)
    for before, after in pairwise(told):
        assert before.end is not None
        assert before.end <= after.start
