from datetime import UTC, datetime, timedelta


class Clock:
    """The only place that asks the computer for the time."""

    def now(self) -> datetime:
        return datetime.now(UTC)


class ManualClock(Clock):
    """A clock that stands still until it is moved. For tests and the demo."""

    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def move(self, **step: float) -> datetime:
        self._now += timedelta(**step)
        return self._now
