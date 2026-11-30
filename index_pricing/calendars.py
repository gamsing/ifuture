from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

import pandas as pd


def third_friday(year: int, month: int) -> date:
    """CFFEX index futures last trading day is typically the 3rd Friday of the delivery month."""
    first = date(year, month, 1)
    # Monday=0 ... Sunday=6
    first_friday_offset = (4 - first.weekday()) % 7
    first_friday = first + timedelta(days=first_friday_offset)
    return first_friday + timedelta(days=14)  # third Friday


@dataclass(frozen=True)
class TradeCalendar:
    exchange: str
    df: pd.DataFrame  # expects columns: cal_date, is_open

    def is_open(self, d: date) -> bool:
        s = d.strftime("%Y%m%d")
        row = self.df[self.df["cal_date"] == s]
        if row.empty:
            return False
        return str(row["is_open"].iloc[0]) in ("1", "True", "true")

    def _open_days(self) -> pd.Series:
        mask = self.df["is_open"].astype(str).isin(["1", "True", "true"])
        return self.df.loc[mask, "cal_date"].astype(str)

    def covers(self, d: date) -> bool:
        """True when d falls inside the calendar window (open or not)."""
        s = d.strftime("%Y%m%d")
        if self.df.empty:
            return False
        cal = self.df["cal_date"].astype(str)
        return bool(cal.min() <= s <= cal.max())

    def previous_open(self, d: date) -> date:
        # Find the nearest open day on or before d within the calendar frame.
        s = d.strftime("%Y%m%d")
        if self.df[self.df["cal_date"].astype(str) <= s].empty:
            raise ValueError("Trade calendar window too small to resolve previous open day")
        open_days = self._open_days()
        open_days = open_days[open_days <= s]
        if open_days.empty:
            raise ValueError("No open days in trade calendar window")
        return datetime.strptime(str(open_days.max()), "%Y%m%d").date()

    def next_open(self, d: date) -> date:
        # Find the nearest open day on or after d within the calendar frame.
        s = d.strftime("%Y%m%d")
        if self.df[self.df["cal_date"].astype(str) >= s].empty:
            raise ValueError("Trade calendar window too small to resolve next open day")
        open_days = self._open_days()
        open_days = open_days[open_days >= s]
        if open_days.empty:
            raise ValueError("No open days in trade calendar window")
        return datetime.strptime(str(open_days.min()), "%Y%m%d").date()


def resolve_cffex_index_future_expiry(year: int, month: int, cal: TradeCalendar) -> date:
    """
    CFFEX index futures last trading / delivery day.

    Base rule: the 3rd Friday of the contract month.
    Adjustment: if that day is a statutory holiday (non-trading day), the
    exchange postpones to the *next* trading day (顺延), never an earlier one.

    Raises ValueError when ``cal`` does not cover the target date, so callers
    can decide whether to fall back to the unadjusted 3rd Friday.
    """
    target = third_friday(year, month)
    if not cal.covers(target):
        raise ValueError(f"Trade calendar does not cover {target.isoformat()}")
    if cal.is_open(target):
        return target
    return cal.next_open(target)
