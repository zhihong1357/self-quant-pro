"""Pure stdlib frozen trading calendars with zero I/O or third-party dependencies.

Single source of truth shared by `sqp.research.calendar` (PIT risk-free loader) and
`sqp.research.model` (pure-math unified portfolio engine) so cross-universe market
closure handling stays bit-for-bit aligned with Gate E1 frozen calendars.
"""

from __future__ import annotations

import functools
import math
from datetime import date, timedelta

ALLOWED_CALENDAR_IDS = frozenset({"crypto_utc_daily", "nyse_trading_days"})
ALLOWED_FREQUENCIES = frozenset({"daily", "weekly", "monthly"})

# Official NYSE full-day extraordinary closures since U2 inception (1993-01-29).
# Sources: NYSE historical holiday/closure announcements (1994–2025).
NYSE_EXTRAORDINARY_CLOSURES: frozenset[date] = frozenset(
    {
        date(1994, 4, 27),  # National Day of Mourning: President Richard Nixon
        date(2001, 9, 11),  # September 11 attacks
        date(2001, 9, 12),
        date(2001, 9, 13),
        date(2001, 9, 14),
        date(2004, 6, 11),  # National Day of Mourning: President Ronald Reagan
        date(2007, 1, 2),  # National Day of Mourning: President Gerald Ford
        date(2012, 10, 29),  # Hurricane Sandy
        date(2012, 10, 30),
        date(2018, 12, 5),  # National Day of Mourning: President George H. W. Bush
        date(2025, 1, 9),  # National Day of Mourning: President Jimmy Carter
    }
)


def _gregorian_easter(year: int) -> date:
    """Anonymous Gregorian algorithm (Meeus/Jones/Butcher) for Easter Sunday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _observed_nyse(d: date) -> date:
    if d.weekday() == 5:  # Saturday -> Friday
        return d - timedelta(days=1)
    if d.weekday() == 6:  # Sunday -> Monday
        return d + timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


@functools.lru_cache(maxsize=64)
def nyse_holidays(year: int) -> frozenset[date]:
    """Full-day NYSE market closures in `year` (NYSE Rule 7.2 + extraordinary closures)."""
    holidays: set[date] = set()
    # New Year's Day: if Sunday -> observed Monday Jan 2; if Saturday -> NOT observed on Dec 31
    # (NYSE Rule 7.2: Saturday holiday not observed on Friday when Dec 31 ends the year).
    ny = date(year, 1, 1)
    if ny.weekday() == 6:
        holidays.add(date(year, 1, 2))
    elif ny.weekday() < 5:
        holidays.add(ny)
    # Martin Luther King Jr. Day: 3rd Monday of January, first observed by NYSE in 1998.
    if year >= 1998:
        holidays.add(_nth_weekday(year, 1, 0, 3))
    # Washington's Birthday / Presidents' Day: 3rd Monday of February.
    holidays.add(_nth_weekday(year, 2, 0, 3))
    # Good Friday: Friday before Easter Sunday.
    holidays.add(_gregorian_easter(year) - timedelta(days=2))
    # Memorial Day: last Monday of May.
    holidays.add(_last_weekday(year, 5, 0))
    # Juneteenth National Independence Day: June 19 observed, starting 2022.
    if year >= 2022:
        holidays.add(_observed_nyse(date(year, 6, 19)))
    # Independence Day: July 4 observed.
    holidays.add(_observed_nyse(date(year, 7, 4)))
    # Labor Day: 1st Monday of September.
    holidays.add(_nth_weekday(year, 9, 0, 1))
    # Thanksgiving Day: 4th Thursday of November.
    holidays.add(_nth_weekday(year, 11, 3, 4))
    # Christmas Day: December 25 observed.
    holidays.add(_observed_nyse(date(year, 12, 25)))
    for extra in NYSE_EXTRAORDINARY_CLOSURES:
        if extra.year == year:
            holidays.add(extra)
    return frozenset(holidays)


def is_trading_day(calendar_id: str, d: date) -> bool:
    if calendar_id == "crypto_utc_daily":
        return True
    if calendar_id == "nyse_trading_days":
        return d.weekday() < 5 and d not in nyse_holidays(d.year)
    raise ValueError(f"未知的冻结交易日历标识：{calendar_id!r}")


def canonical_periods_per_year(calendar_id: str, frequency: str) -> float:
    if calendar_id not in ALLOWED_CALENDAR_IDS:
        raise ValueError(f"未知的冻结交易日历标识：{calendar_id!r}")
    if frequency == "daily":
        return 365.0 if calendar_id == "crypto_utc_daily" else 252.0
    if frequency == "weekly":
        return 52.0
    if frequency == "monthly":
        return 12.0
    raise ValueError(f"不支持的评估频率：{frequency!r}（仅允许 daily/weekly/monthly）")


def infer_frequency(calendar_id: str, periods_per_year: float) -> str:
    """Map canonical `periods_per_year` to `daily`/`weekly`/`monthly`, failing closed otherwise."""
    if calendar_id not in ALLOWED_CALENDAR_IDS:
        raise ValueError(f"未知的冻结交易日历标识：{calendar_id!r}")
    for freq in ("daily", "weekly", "monthly"):
        if math.isclose(
            periods_per_year,
            canonical_periods_per_year(calendar_id, freq),
            rel_tol=0.0,
            abs_tol=1e-9,
        ):
            return freq
    daily_ppy = canonical_periods_per_year(calendar_id, "daily")
    raise ValueError(
        f"periods_per_year ({periods_per_year:g}) 与日历 {calendar_id} 的标准频率不匹配"
        f"（仅允许日频 {daily_ppy:g}、周频 52、月频 12）"
    )


@functools.lru_cache(maxsize=64)
def expected_segment_dates(
    calendar_id: str,
    start: date,
    end: date,
    frequency: str = "daily",
) -> tuple[date, ...]:
    """Return the exact frozen trading dates in `[start, end]` at `frequency`."""
    if calendar_id not in ALLOWED_CALENDAR_IDS:
        raise ValueError(f"未知的冻结交易日历标识：{calendar_id!r}")
    if frequency not in ALLOWED_FREQUENCIES:
        raise ValueError(f"不支持的评估频率：{frequency!r}")
    if type(start) is not date or type(end) is not date or start > end:
        raise ValueError(f"非法日期区间：[{start!r}, {end!r}]")

    daily: list[date] = []
    cur = start
    while cur <= end:
        if is_trading_day(calendar_id, cur):
            daily.append(cur)
        cur += timedelta(days=1)

    if frequency == "daily":
        return tuple(daily)
    if frequency == "weekly":
        by_week: dict[tuple[int, int], date] = {}
        for d in daily:
            iso = d.isocalendar()
            by_week[(iso.year, iso.week)] = d
        return tuple(by_week[k] for k in sorted(by_week))
    # monthly
    by_month: dict[tuple[int, int], date] = {}
    for d in daily:
        by_month[(d.year, d.month)] = d
    return tuple(by_month[k] for k in sorted(by_month))


def previous_period_end_date(calendar_id: str, start: date, frequency: str = "daily") -> date:
    """Return the exact prior period-end trading date strictly before `start` (for period-0 RF)."""
    if calendar_id not in ALLOWED_CALENDAR_IDS:
        raise ValueError(f"未知的冻结交易日历标识：{calendar_id!r}")
    if frequency not in ALLOWED_FREQUENCIES:
        raise ValueError(f"不支持的评估频率：{frequency!r}")
    cur = start - timedelta(days=1)
    while not is_trading_day(calendar_id, cur):
        cur -= timedelta(days=1)
    return cur
