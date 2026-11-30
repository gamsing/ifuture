from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from index_pricing.calendars import TradeCalendar
from index_pricing.dividends import resolve_discrete_dividend
from index_pricing.providers import TushareConstituentCloseProvider, TushareIndexWeightProvider

ASOF = date(2026, 5, 6)


class StubTs:
    def __init__(self, weights: pd.DataFrame | None = None, closes: dict[str, pd.DataFrame] | None = None) -> None:
        self.weights = weights if weights is not None else pd.DataFrame()
        self.closes = closes or {}
        self.weight_calls: list[tuple[str, str, str]] = []
        self.close_calls: list[str] = []

    def index_weights(self, index_code: str, start_date: str, end_date: str) -> pd.DataFrame:
        self.weight_calls.append((index_code, start_date, end_date))
        return self.weights.copy()

    def daily_closes(self, trade_date: str) -> pd.DataFrame:
        self.close_calls.append(trade_date)
        return self.closes.get(trade_date, pd.DataFrame(columns=["ts_code", "trade_date", "close"])).copy()


def calendar(holidays: set[date]) -> TradeCalendar:
    rows, d = [], date(2026, 1, 1)
    while d <= date(2026, 12, 31):
        rows.append({"cal_date": d.strftime("%Y%m%d"), "is_open": int(d.weekday() < 5 and d not in holidays)})
        d += timedelta(days=1)
    return TradeCalendar(exchange="CFFEX", df=pd.DataFrame(rows))


# ── AC 15: weights ──────────────────────────────────────────────────────────


def test_weight_window_and_rename() -> None:
    ts = StubTs(
        weights=pd.DataFrame(
            {"index_code": ["000300.SH"], "con_code": ["600000.SH"], "trade_date": ["20260430"], "weight": [1.2]}
        )
    )
    df = TushareIndexWeightProvider(ts).get_index_weights("000300.SH", ASOF)
    assert ts.weight_calls == [("000300.SH", "20260126", "20260506")]  # asof - 100 days .. asof
    assert "ts_code" in df.columns and df["ts_code"].tolist() == ["600000.SH"]


def test_weight_keeps_ts_code_when_present_and_rejects_conflict() -> None:
    same = pd.DataFrame(
        {"con_code": ["600000.SH"], "ts_code": ["600000.SH"], "weight": [1.0], "trade_date": ["20260430"]}
    )
    assert TushareIndexWeightProvider(StubTs(weights=same)).get_index_weights("000300.SH", ASOF)[
        "ts_code"
    ].tolist() == ["600000.SH"]
    diff = same.assign(con_code=["600001.SH"])
    with pytest.raises(ValueError, match="con_code"):
        TushareIndexWeightProvider(StubTs(weights=diff)).get_index_weights("000300.SH", ASOF)


def test_future_weight_snapshot_is_ignored_by_resolver() -> None:
    w = pd.DataFrame(
        [
            {"ts_code": "600000.SH", "weight": 100.0, "trade_date": "20260430"},
            {"ts_code": "600001.SH", "weight": 100.0, "trade_date": "20260531"},  # future snapshot, different name
        ]
    )
    p = pd.DataFrame([{"ts_code": "600000.SH", "close": 10.0}, {"ts_code": "600001.SH", "close": 10.0}])
    ev = pd.DataFrame(
        [
            {
                "ts_code": "600001.SH",
                "end_date": date(2025, 12, 31),
                "cash_div": 1.0,
                "ann_date": date(2026, 4, 1),
                "ex_ann_date": date(2026, 4, 2),
                "ex_date": date(2026, 6, 1),
                "status": "confirmed",
            }
        ]
    )
    dec = resolve_discrete_dividend(
        asof=ASOF, expiry=date(2026, 6, 19), spot=4000.0, rate=0.0, weights=w, prices=p, events=ev
    )
    # 600001 is not in the as-of basket: its dividend is a missing_weight row -> incomplete, not a priced point.
    assert dec.action == "incomplete"


# ── AC 16: closes ───────────────────────────────────────────────────────────


def frame(trade_date: str) -> pd.DataFrame:
    return pd.DataFrame([{"ts_code": "600000.SH", "trade_date": trade_date, "close": 10.0}])


def test_closes_with_calendar_uses_previous_open_session() -> None:
    # 2026-05-06 is a Wednesday; declare 05-04..05-06 holidays so the previous open day is Thu 04-30.
    cal = calendar({date(2026, 5, 4), date(2026, 5, 5), date(2026, 5, 6), date(2026, 5, 1)})
    ts = StubTs(closes={"20260430": frame("20260430")})
    df = TushareConstituentCloseProvider(ts, trade_calendar=cal).get_constituent_closes(ASOF)
    assert ts.close_calls == ["20260430"] and df["trade_date"].tolist() == ["20260430"]


def test_closes_with_calendar_stops_after_16_days() -> None:
    long_break = {date(2026, 4, 20) + timedelta(days=i) for i in range(17)}  # 04-20 .. 05-06 closed
    cal = calendar(long_break)
    ts = StubTs(closes={"20260417": frame("20260417")})
    df = TushareConstituentCloseProvider(ts, trade_calendar=lambda asof: cal).get_constituent_closes(ASOF)
    assert df.empty and list(df.columns) == ["ts_code", "trade_date", "close"] and ts.close_calls == []


def test_closes_without_calendar_walks_back_and_stops() -> None:
    ts = StubTs(closes={"20260504": frame("20260504")})
    df = TushareConstituentCloseProvider(ts).get_constituent_closes(ASOF)
    assert ts.close_calls == ["20260506", "20260505", "20260504"] and df["trade_date"].tolist() == ["20260504"]
    empty = StubTs()
    out = TushareConstituentCloseProvider(empty).get_constituent_closes(ASOF)
    assert out.empty and len(empty.close_calls) == 17


def test_closes_calendar_not_covering_asof_falls_back_to_walk() -> None:
    cal = TradeCalendar(exchange="CFFEX", df=pd.DataFrame([{"cal_date": "20250101", "is_open": 1}]))
    ts = StubTs(closes={"20260506": frame("20260506")})
    TushareConstituentCloseProvider(ts, trade_calendar=cal).get_constituent_closes(ASOF)
    assert ts.close_calls == ["20260506"]


# ── AC 2: TushareProvider.daily_closes ──────────────────────────────────────


@pytest.fixture
def ts_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from index_pricing.providers import TushareConfig, TushareProvider

    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    monkeypatch.delenv("TS_TOKEN", raising=False)
    monkeypatch.setattr("index_pricing.retry.time.sleep", lambda *_: None)
    with patch("tushare.pro_api") as pro_api:
        pro_api.return_value = MagicMock()
        provider = TushareProvider(TushareConfig(cache_dir=tmp_path / "cache"))
    provider.cache_dir = tmp_path / "cache"
    return provider


def test_daily_closes_good_frame_cached_and_no_adj(ts_provider: Any) -> None:
    ts_provider.pro.daily.return_value = pd.DataFrame(
        [{"ts_code": "600000.SH", "trade_date": "20260506", "open": 9.0, "close": 10.0, "vol": 1.0}]
    )
    a = ts_provider.daily_closes("20260506")
    b = ts_provider.daily_closes("20260506")
    ts_provider.pro.daily.assert_called_once_with(trade_date="20260506")
    assert list(a.columns) == ["ts_code", "trade_date", "close"] and a.equals(b) and a is not b
    assert len(list(ts_provider.cache_dir.glob("*.pkl"))) == 1


def test_daily_closes_none_and_schema_not_cached(ts_provider: Any) -> None:
    ts_provider.pro.daily.return_value = None
    with pytest.raises(ValueError, match="None"):
        ts_provider.daily_closes("20260506")
    ts_provider.pro.daily.return_value = pd.DataFrame({"ts_code": ["600000.SH"]})
    with pytest.raises(ValueError, match="schema"):
        ts_provider.daily_closes("20260506")
    assert ts_provider.pro.daily.call_count == 2
    assert list(ts_provider.cache_dir.glob("*.pkl")) == []


def test_daily_closes_empty_frame_is_not_disk_cached(ts_provider: Any) -> None:
    ts_provider.pro.daily.return_value = pd.DataFrame(columns=["ts_code", "trade_date", "close"])
    a = ts_provider.daily_closes("20260506")
    b = ts_provider.daily_closes("20260506")
    assert a.empty and b.empty
    assert ts_provider.pro.daily.call_count == 2
    assert list(ts_provider.cache_dir.glob("*.pkl")) == []
