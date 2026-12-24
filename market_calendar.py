"""NYSE full-day holidays and sessions, from the exchange's published rules.

Early closes (13:00 ET) count as 16:00, so a reading stays provisional a little longer on
those days. One-off closures aren't covered.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
MARKET_OPEN = time(9, 30)
MARKET_CLOSE = time(16, 0)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _easter(year: int) -> date:
    """Gregorian Easter (Meeus/Jones/Butcher)."""
    a, (b, c) = year % 19, divmod(year, 100)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def _observed(day: date) -> date:
    return day + timedelta(days={5: -1, 6: 1}.get(day.weekday(), 0))


@lru_cache
def holidays(year: int) -> frozenset[date]:
    may_31 = date(year, 5, 31)
    new_year = date(year, 1, 1)
    return frozenset({
        # A Saturday January 1 isn't moved to the Friday before.
        new_year if new_year.weekday() == 5 else _observed(new_year),
        _nth_weekday(year, 1, 0, 3),  # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),  # Presidents' Day
        _easter(year) - timedelta(days=2),  # Good Friday
        may_31 - timedelta(days=may_31.weekday()),  # Memorial Day
        _observed(date(year, 6, 19)),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _observed(date(year, 12, 25)),
    })


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in holidays(day.year)


def next_trading_day(day: date) -> date:
    day += timedelta(days=1)
    while not is_trading_day(day):
        day += timedelta(days=1)
    return day


def trading_days_after(day: date, end: date) -> int:
    """Trading days later than ``day``, up to and including ``end``."""
    return sum(is_trading_day(day + timedelta(days=n)) for n in range(1, (end - day).days + 1))


def in_session(now: datetime) -> bool:
    now = now.astimezone(ET)
    return is_trading_day(now.date()) and MARKET_OPEN <= now.time() < MARKET_CLOSE


def last_trading_day(now: datetime) -> date:
    """The newest session that has opened by ``now``."""
    now = now.astimezone(ET)
    day = now.date()
    if now.time() < MARKET_OPEN:
        day -= timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def last_completed_session(now: datetime) -> date:
    """The newest session that has closed by ``now``."""
    day = last_trading_day(now)
    if in_session(now):
        day -= timedelta(days=1)
        while not is_trading_day(day):
            day -= timedelta(days=1)
    return day
