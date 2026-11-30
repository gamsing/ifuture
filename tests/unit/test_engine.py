from __future__ import annotations

from datetime import date, timedelta

import pandas as pd

from index_pricing.calendars import TradeCalendar
from index_pricing.engine import (
    INDEX_REGISTRY,
    BatchRunner,
    EngineConfig,
    PricingEngine,
    discover_default_live_contract_months,
)
from index_pricing.models import IndexSpec


class _StaticMarket:
    def __init__(self, spot: float, fut: float) -> None:
        self.spot, self.fut, self.calls = spot, fut, []

    def get_spot_close(self, asof: date, spot_code: str) -> float:
        return self.spot

    def get_fut_close(self, asof: date, fut_code: str) -> float:
        self.calls.append(fut_code)
        return self.fut


class _StaticRate:
    def get_shibor_rate(self, asof: date, days_to_expiry: int) -> float:
        return 0.02


class _StaticDy:
    def __init__(self) -> None:
        self.expiries = []

    def get_dividend_yield(self, asof: date, index: IndexSpec, expiry_date: date) -> float:
        self.expiries.append(expiry_date)
        return 0.015


def _calendar(start: date, end: date, holidays: set[date]) -> TradeCalendar:
    rows = []
    d = start
    while d <= end:
        rows.append({"cal_date": d.strftime("%Y%m%d"), "is_open": int(d.weekday() < 5 and d not in holidays)})
        d += timedelta(days=1)
    return TradeCalendar(exchange="CFFEX", df=pd.DataFrame(rows))


def _engine(trade_calendar: TradeCalendar | None, dy: _StaticDy | None = None) -> PricingEngine:
    return PricingEngine(
        market_data=_StaticMarket(4000.0, 3980.0),
        rate_data=_StaticRate(),
        dy_provider=dy or _StaticDy(),
        cfg=EngineConfig(cache_dir=None),
        trade_calendar=trade_calendar,
    )


def test_without_calendar_falls_back_to_third_friday() -> None:
    assert _engine(None).resolve_expiry("2602", date(2026, 1, 15)) == date(2026, 2, 20)


def test_holiday_adjusted_expiry_flows_into_pricing() -> None:
    holidays = {date(2026, 2, 15) + timedelta(days=i) for i in range(9)}
    cal = _calendar(date(2026, 1, 1), date(2026, 3, 31), holidays)
    dy = _StaticDy()
    engine = _engine(cal, dy)
    asof = date(2026, 2, 10)

    assert engine.resolve_expiry("2602", asof) == date(2026, 2, 24)
    res = engine.price_contract(INDEX_REGISTRY["IC"], "2602", asof)
    # days_to_expiry must use the postponed date (14 days), not the 3rd Friday (10 days)
    assert round(res.inputs.T * 365) == 14
    assert dy.expiries == [date(2026, 2, 24)]


def test_calendar_not_covering_contract_falls_back() -> None:
    cal = _calendar(date(2026, 1, 1), date(2026, 1, 31), holidays=set())
    assert _engine(cal).resolve_expiry("2609", date(2026, 1, 15)) == date(2026, 9, 18)


def test_batch_runner_days_to_expiry_is_rounded() -> None:
    df = BatchRunner(_engine(None)).run({"IF": ["2609"]}, date(2026, 8, 19))
    assert int(df.loc[0, "Days_To_Expiry"]) == 30


# ── default contract months ─────────────────────────────────────────────────


def test_default_months_keep_spot_month_through_expiry_day() -> None:
    # 2026-11-20 is the 3rd Friday of November: the 2611 contract still trades that day.
    assert discover_default_live_contract_months(date(2026, 11, 2)) == ["2611", "2612", "2703", "2706"]
    assert discover_default_live_contract_months(date(2026, 11, 20)) == ["2611", "2612", "2703", "2706"]


def test_default_months_drop_expired_spot_month() -> None:
    assert discover_default_live_contract_months(date(2026, 11, 23)) == ["2612", "2701", "2703", "2706"]
    assert discover_default_live_contract_months(date(2026, 11, 30)) == ["2612", "2701", "2703", "2706"]
    # December roll into the next year
    assert discover_default_live_contract_months(date(2026, 12, 21)) == ["2701", "2702", "2703", "2706"]


def test_default_months_follow_holiday_adjusted_expiry() -> None:
    # Feb 2026: 3rd Friday is the 20th, postponed to the 24th over Spring Festival.
    assert discover_default_live_contract_months(date(2026, 2, 23))[0] == "2603"
    postponed = discover_default_live_contract_months(date(2026, 2, 23), lambda ym: date(2026, 2, 24))
    assert postponed[0] == "2602"


def test_engine_discovers_months_with_its_holiday_calendar() -> None:
    holidays = {date(2026, 2, 15) + timedelta(days=i) for i in range(9)}
    cal = _calendar(date(2026, 1, 1), date(2026, 3, 31), holidays)
    assert _engine(cal).discover_contract_months("IC", date(2026, 2, 23))[0] == "2602"
