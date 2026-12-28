"""The band: one person's days in one plan, drawn as a strip with a line for today."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from gatepass.ledger import Span

BACK = timedelta(days=60)
AHEAD = timedelta(days=30)


@dataclass(frozen=True, slots=True)
class Piece:
    x: str
    width: str
    kind: str


@dataclass(frozen=True, slots=True)
class Band:
    pieces: list[Piece]
    seams: list[str]  # where one entry ends and the next begins
    today: str
    goes_on: bool  # there are more days than fit


def draw(
    spans: Sequence[Span], leave_at: datetime | None, now: datetime,
    back: timedelta = BACK, ahead: timedelta = AHEAD,
) -> Band:  # fmt: skip
    start, whole = now - back, back + ahead

    def place(at: datetime) -> float:
        return min(1.0, max(0.0, (at - start) / whole)) * 100

    pieces: list[Piece] = []
    seams: list[str] = []

    def add(first: datetime, last: datetime, kind: str) -> None:
        left, right = place(first), place(last)
        if right - left > 0:
            if pieces and left > 0:
                seams.append(f"{left:.2f}%")
            pieces.append(Piece(f"{left:.2f}%", f"{right - left:.2f}%", kind))

    end = start + whole
    for span in spans:
        add(span.start, span.end or end, span.basis)
    last = spans[-1].end if spans else None
    if last is not None and leave_at is not None and leave_at > last:
        add(last, leave_at, "grace")
    goes_on = bool(spans) and (last is None or last > end)
    return Band(pieces, seams, f"{place(now):.2f}%", goes_on)
