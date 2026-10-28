from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from index_pricing.analytics import ExpiryCalendar
from index_pricing.calendars import TradeCalendar, resolve_cffex_index_future_expiry, third_friday


def _calendar(start: date, end: date, holidays: set[date]) -> TradeCalendar:
    """Synthetic calendar: weekdays open unless listed as a holiday."""
    rows = []
    d = start
    while d <= end:
        is_open = d.weekday() < 5 and d not in holidays
        rows.append({"cal_date": d.strftime("%Y%m%d"), "is_open": 1 if is_open else 0})
        d += timedelta(days=1)
    return TradeCalendar(exchange="CFFEX", df=pd.DataFrame(rows))


def test_third_friday_known_values() -> None:
    assert third_friday(2026, 9) == date(2026, 9, 18)
    assert third_friday(2026, 2) == date(2026, 2, 20)
    assert ExpiryCalendar.get_cffex_expiry("2609") == date(2026, 9, 18)


def test_normal_month_keeps_third_friday() -> None:
    cal = _calendar(date(2026, 8, 1), date(2026, 10, 31), holidays=set())
    assert resolve_cffex_index_future_expiry(2026, 9, cal) == date(2026, 9, 18)
    assert ExpiryCalendar.get_cffex_expiry("2609", trade_calendar=cal) == date(2026, 9, 18)


def test_spring_festival_postpones_to_next_trading_day() -> None:
    # 2026 Spring Festival break: Feb 15 (Sun) - Feb 23 (Mon). 3rd Friday = Feb 20.
    holidays = {date(2026, 2, 15) + timedelta(days=i) for i in range(9)}
    cal = _calendar(date(2026, 1, 1), date(2026, 3, 31), holidays)
    expiry = resolve_cffex_index_future_expiry(2026, 2, cal)
    assert expiry == date(2026, 2, 24)
    assert expiry > third_friday(2026, 2), "CFFEX postpones (顺延); never moves expiry earlier"


def test_weekend_adjacent_holiday_skips_weekend() -> None:
    # Friday holiday glued to the weekend -> next open day is the following Monday.
    friday = third_friday(2026, 6)  # 2026-06-19 (Dragon Boat Festival observed)
    cal = _calendar(date(2026, 5, 1), date(2026, 7, 31), holidays={friday})
    assert resolve_cffex_index_future_expiry(2026, 6, cal) == friday + timedelta(days=3)


def test_holiday_bridge_over_monday() -> None:
    friday = third_friday(2026, 6)
    monday = friday + timedelta(days=3)
    cal = _calendar(date(2026, 5, 1), date(2026, 7, 31), holidays={friday, monday})
    assert resolve_cffex_index_future_expiry(2026, 6, cal) == monday + timedelta(days=1)


def test_calendar_not_covering_target_raises() -> None:
    cal = _calendar(date(2026, 1, 1), date(2026, 1, 31), holidays=set())
    with pytest.raises(ValueError):
        resolve_cffex_index_future_expiry(2026, 9, cal)


def test_previous_and_next_open() -> None:
    cal = _calendar(date(2026, 9, 1), date(2026, 9, 30), holidays={date(2026, 9, 18)})
    assert cal.next_open(date(2026, 9, 18)) == date(2026, 9, 21)
    assert cal.previous_open(date(2026, 9, 18)) == date(2026, 9, 17)
    assert cal.next_open(date(2026, 9, 19)) == date(2026, 9, 21)  # Saturday -> Monday
