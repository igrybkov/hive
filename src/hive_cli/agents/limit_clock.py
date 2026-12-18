"""Usage-limit reset times written as wall-clock text, shared by the agent
runners: a 12- or 24-hour clock, its next occurrence, a month-day date, and
the zone the text names (none: this host's)."""

from __future__ import annotations

from datetime import datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MONTHS = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)


def zone(name: str | None, local: tzinfo | None, now: float) -> tzinfo | None:
    """The zone `name` names; no name: `local`, else this host's zone;
    an unknown name: None."""
    if not name:
        return local or datetime.fromtimestamp(now).astimezone().tzinfo
    try:
        return ZoneInfo(name.strip())
    except ZoneInfoNotFoundError, ValueError:
        return None


def clock12(hour: str, minute: str | None, half: str) -> tuple[int, int] | None:
    """12-hour clock to (hour, minute); None when out of range."""
    h, m = int(hour), int(minute or 0)
    if not 1 <= h <= 12 or m > 59:
        return None
    return h % 12 + (12 if half.lower() == "pm" else 0), m


def clock24(hour: str, minute: str) -> tuple[int, int] | None:
    """24-hour clock to (hour, minute); None when out of range."""
    h, m = int(hour), int(minute)
    if h > 23 or m > 59:
        return None
    return h, m


def next_clock(base: datetime, clock: tuple[int, int]) -> float:
    """The next time the wall clock shows `clock`, strictly after `base`."""
    at = base.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)
    if at <= base:
        at += timedelta(days=1)  # wall-clock arithmetic: DST stays right
    return at.timestamp()


def on_date(
    base: datetime,
    clock: tuple[int, int],
    month: str,
    day: str,
    year: str | None = None,
) -> float | None:
    """`month day` at `clock`. No year: this year or, once that has passed,
    the next. A stated year is taken as is."""
    key = month[:3].lower()
    if key not in MONTHS:
        return None
    try:
        at = base.replace(
            year=int(year) if year else base.year,
            month=MONTHS.index(key) + 1,
            day=int(day),
            hour=clock[0],
            minute=clock[1],
            second=0,
            microsecond=0,
        )
        if at <= base and year is None:
            at = at.replace(year=at.year + 1)
    except ValueError:
        return None
    return at.timestamp()
