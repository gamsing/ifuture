from __future__ import annotations

import calendar
import math
from dataclasses import dataclass
from datetime import date
from typing import Optional

from .calendars import TradeCalendar, resolve_cffex_index_future_expiry
from .models import PricingInputs, PricingResult

# Contracts this close to expiry (calendar days) produce annualized figures that
# are dominated by tick noise; UIs should flag them rather than hide them.
NEAR_EXPIRY_DAYS = 2


def parse_year_month(year_month: str) -> tuple[int, int]:
    """'2609' -> (2026, 9)."""
    ym = year_month.strip()
    if len(ym) != 4 or not ym.isdigit():
        raise ValueError(f"Unsupported year_month: {year_month!r} (expected YYMM like '2609')")
    return 2000 + int(ym[:2]), int(ym[2:])


class ExpiryCalendar:
    @staticmethod
    def get_cffex_expiry(year_month: str, trade_calendar: Optional[TradeCalendar] = None) -> date:
        """
        CFFEX index futures expiry for a YYMM contract.

        Without a trade calendar this is the unadjusted 3rd Friday. With one, a
        3rd Friday that falls on a holiday is postponed to the next trading day,
        matching exchange rules.
        """
        year, month = parse_year_month(year_month)
        if trade_calendar is not None:
            return resolve_cffex_index_future_expiry(year, month, trade_calendar)
        c = calendar.monthcalendar(year, month)
        fridays = [week[4] for week in c if week[4] != 0]
        return date(year, month, fridays[2])


class TimeToMaturity:
    @staticmethod
    def compute_T(asof_date: date, expiry_date: date) -> tuple[int, float]:
        """Returns (calendar_days, annualized_T)."""
        days = (expiry_date - asof_date).days
        days = max(days, 0)
        return days, days / 365.0


@dataclass(frozen=True)
class CostOfCarryPricer:
    def price(self, inputs: PricingInputs, threshold: float = 0.005) -> PricingResult:
        S, F, r, q, T = inputs.S, inputs.F, inputs.r, inputs.q, inputs.T

        # On the delivery day T == 0 and FV collapses to S; the basis (F - S)
        # is still real, so keep reporting it instead of forcing it to zero.
        # Implied rates divide by T and are undefined there, so echo inputs.
        T_eff = max(T, 0.0)
        FV = S * math.exp((r - q) * T_eff)
        dev = (F - FV) / FV if FV != 0 else 0.0

        signal = 0
        if dev > threshold:
            signal = -1
        elif dev < -threshold:
            signal = 1

        can_imply = T_eff > 0 and F > 0 and S > 0
        implied_q = r - math.log(F / S) / T_eff if can_imply else q
        implied_r = q + math.log(F / S) / T_eff if can_imply else r

        return PricingResult(
            FV=float(FV),
            deviation=float(dev),
            signal=int(signal),
            inputs=inputs,
            implied_q=float(implied_q),
            implied_r=float(implied_r),
        )
