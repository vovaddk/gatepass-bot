"""Who has access and until when, worked out from the ledger alone.

This module knows nothing about the database, the clock or Telegram. The same entries always
give the same answer, in whatever order they were recorded.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

Kind = Literal["payment", "refund", "trial", "grant", "revoke"]
Basis = Literal["payment", "trial", "grant"]

CREDITS: frozenset[str] = frozenset({"payment", "trial", "grant"})


@dataclass(frozen=True, slots=True)
class Entry:
    id: int
    kind: Kind
    happened_at: datetime
    days: int | None = None
    forever: bool = False
    charge_id: str | None = None
    paid_until: datetime | None = None
    cuts_through: int | None = None


@dataclass(frozen=True, slots=True)
class Access:
    """`until` is the paid time, `leave_at` adds the grace days after it."""

    until: datetime | None = None
    forever: bool = False
    leave_at: datetime | None = None
    basis: Basis | None = None

    def allows(self, now: datetime) -> bool:
        return self.forever or (self.leave_at is not None and now < self.leave_at)

    def is_paid_up(self, now: datetime) -> bool:
        return self.forever or (self.until is not None and now < self.until)


NO_ACCESS = Access()


def work_out(entries: Iterable[Entry], grace: timedelta) -> Access:
    """Add up the credits of one person for one plan.

    A refunded payment is left out as if it had never been made. A revoke ends exactly the
    entries that existed when it was recorded: Telegram gives payment times in whole seconds,
    so comparing times could make a revoke swallow a payment made just after it.
    """
    listed = list(entries)
    refunded = {entry.charge_id for entry in listed if entry.kind == "refund"}
    counted = [
        entry
        for entry in listed
        if entry.kind in CREDITS and not (entry.charge_id and entry.charge_id in refunded)
    ]
    revokes = sorted(
        (entry for entry in listed if entry.kind == "revoke"),
        key=lambda entry: (entry.cuts_through or 0, entry.id),
    )

    until: datetime | None = None
    basis: Basis | None = None
    left = counted
    for revoke in revokes:
        limit = revoke.cuts_through or 0
        covered = [c for c in left if c.id <= limit]
        until, forever, basis = _add_up(covered, until, basis)
        left = [c for c in left if c.id > limit]
        if forever or until is not None:
            cut = revoke.happened_at
            until = cut if forever or until is None else min(until, cut)
            basis = "grant"  # access that was cut short has no grace days
    until, forever, basis = _add_up(left, until, basis)

    if forever:
        return Access(forever=True, basis=basis)
    if until is None:
        return NO_ACCESS
    return Access(
        until=until,
        leave_at=until + grace if basis == "payment" else until,
        basis=basis,
    )


def _add_up(
    entries: Sequence[Entry], until: datetime | None, basis: Basis | None
) -> tuple[datetime | None, bool, Basis | None]:
    forever = False
    for credit in sorted(entries, key=lambda c: (c.happened_at, c.charge_id or "", c.id)):
        if credit.forever:
            forever = True
            basis = _basis(credit)
            continue
        if forever:
            continue
        start = credit.happened_at if until is None else max(until, credit.happened_at)
        until = start + timedelta(days=credit.days or 0)
        if credit.paid_until is not None:
            until = max(until, credit.paid_until)
        basis = _basis(credit)
    return until, forever, basis


def _basis(credit: Entry) -> Basis:
    if credit.kind == "payment":
        return "payment"
    return "trial" if credit.kind == "trial" else "grant"


@dataclass(frozen=True, slots=True)
class Span:
    """A stretch of time that one entry paid for or gave. `end` is None for access for good."""

    entry_id: int
    basis: Basis
    start: datetime
    end: datetime | None


def spans(entries: Iterable[Entry]) -> list[Span]:
    """The same sum as `work_out`, told as a story: which entry opened which days."""
    listed = list(entries)
    refunded = {entry.charge_id for entry in listed if entry.kind == "refund"}
    left = sorted(
        (e for e in listed if e.kind in CREDITS and not (e.charge_id and e.charge_id in refunded)),
        key=lambda c: (c.happened_at, c.charge_id or "", c.id),
    )
    revokes = sorted(
        (entry for entry in listed if entry.kind == "revoke"),
        key=lambda entry: (entry.cuts_through or 0, entry.id),
    )
    told: list[Span] = []
    until: datetime | None = None
    for revoke in [*revokes, None]:
        limit = None if revoke is None else revoke.cuts_through or 0
        covered = [c for c in left if limit is None or c.id <= limit]
        left = [c for c in left if limit is not None and c.id > limit]
        for credit in covered:
            if told and told[-1].end is None:
                break
            start = credit.happened_at if until is None else max(until, credit.happened_at)
            if credit.forever:
                told.append(Span(credit.id, _basis(credit), start, None))
                break
            until = start + timedelta(days=credit.days or 0)
            if credit.paid_until is not None:
                until = max(until, credit.paid_until)
            told.append(Span(credit.id, _basis(credit), start, until))
        if revoke is not None and told:
            cut = revoke.happened_at
            forever = told[-1].end is None
            told = [
                Span(s.entry_id, s.basis, s.start, cut if s.end is None else min(s.end, cut))
                for s in told
                if s.start < cut
            ]
            until = cut if forever or until is None else min(until, cut)
    return told
