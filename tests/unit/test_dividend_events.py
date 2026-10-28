from __future__ import annotations

import json
import logging
import math
import sqlite3
import subprocess
import sys
import types
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from index_pricing.analytics import TimeToMaturity
from index_pricing.dividend_events import (
    EVENT_COLUMNS,
    AkshareDividendEventProvider,
    LocalDividendEventProvider,
    TushareDividendEventProvider,
    normalize_akshare_fhps,
    normalize_akshare_fhps_detail,
    normalize_tushare_dividends,
    quarter_ends_between,
    sync_dividend_events,
    to_ts_code,
)
from index_pricing.dividends import contract_dividend_yield
from index_pricing.local_store import LocalMarketStore, LocalStoreConfig

ROOT = Path(__file__).resolve().parents[2]
ASOF = date(2026, 5, 15)
EXPIRY = date(2026, 6, 19)
SPOT = 4000.0
CODE = "600000.SH"


def ev(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "ts_code": CODE,
        "end_date": "20251231",
        "cash_div": 0.5,
        "ann_date": "20260420",
        "ex_ann_date": "20260510",
        "ex_date": "20260601",
        "status": "confirmed",
        "inclusion_weight": 1.0,
        "div_proc": "实施",
        "source": "tushare",
        "latest_ann_date": None,
    }
    row.update(overrides)
    return row


def frame(rows: list[dict[str, Any]]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def tushare_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "ts_code": CODE,
        "end_date": "20251231",
        "ann_date": "20260420",
        "div_proc": "实施",
        "stk_div": 0.0,
        "stk_bo_rate": 0.0,
        "stk_co_rate": 0.0,
        "cash_div": 0.5,
        "cash_div_tax": 0.45,
        "record_date": "20260529",
        "ex_date": "20260601",
        "pay_date": "20260601",
        "div_listdate": None,
        "imp_ann_date": "20260510",
    }
    row.update(overrides)
    return row


def ak_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "代码": "600000",
        "名称": "x",
        "送转股份-送转总比例": 0.0,
        "送转股份-送转比例": 0.0,
        "送转股份-转股比例": 0.0,
        "现金分红-现金分红比例": 5.0,
        "现金分红-股息率": 3.0,
        "预案公告日": date(2026, 4, 20),
        "股权登记日": date(2026, 5, 29),
        "除权除息日": date(2026, 6, 1),
        "方案进度": "预案",
        "最新公告日期": date(2026, 4, 20),
    }
    row.update(overrides)
    return row


@pytest.fixture
def store(tmp_path: Path) -> LocalMarketStore:
    return LocalMarketStore(LocalStoreConfig(db_path=tmp_path / "t.db"))


def table_rows(store: LocalMarketStore) -> list[dict[str, Any]]:
    with sqlite3.connect(store.cfg.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute("SELECT * FROM dividend_calendar ORDER BY ts_code, end_date, ann_date")]


# ── AC 1: schema ────────────────────────────────────────────────────────────


def test_table_created_on_open_and_existing_tables_untouched(tmp_path: Path) -> None:
    db = tmp_path / "t.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE daily_factors (trade_date TEXT, product TEXT, q REAL, PRIMARY KEY (trade_date, product))"
        )
        conn.execute("INSERT INTO daily_factors VALUES ('20260101', 'IF', 0.02)")
    LocalMarketStore(LocalStoreConfig(db_path=db))
    with sqlite3.connect(db) as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(dividend_calendar)")]
        pk = [r[1] for r in sorted(conn.execute("PRAGMA table_info(dividend_calendar)"), key=lambda r: r[5]) if r[5]]
        notnull = {r[1] for r in conn.execute("PRAGMA table_info(dividend_calendar)") if r[3]}
        idx = {r[1] for r in conn.execute("PRAGMA index_list(dividend_calendar)")}
        old = [r[1] for r in conn.execute("PRAGMA table_info(daily_factors)")]
        kept = conn.execute("SELECT q FROM daily_factors").fetchone()[0]
    assert cols == [
        "ts_code",
        "end_date",
        "ann_date",
        "ex_ann_date",
        "ex_date",
        "latest_ann_date",
        "cash_div",
        "div_proc",
        "status",
        "source",
        "updated_at",
    ]
    assert pk == ["ts_code", "end_date", "ann_date", "source"]
    assert {"ts_code", "end_date", "ann_date", "cash_div", "div_proc", "status", "source", "updated_at"} <= notnull
    assert "ex_ann_date" not in notnull and "ex_date" not in notnull and "latest_ann_date" not in notnull
    assert {"idx_dividend_calendar_code_end", "idx_dividend_calendar_ann"} <= idx
    assert "index_code" not in cols and "weight_in_index" not in cols
    assert old == ["trade_date", "product", "q"] and kept == 0.02


# ── AC 2 / 3: upsert ────────────────────────────────────────────────────────


def test_upsert_count_idempotent_and_conflict_update(store: LocalMarketStore) -> None:
    assert store.upsert_dividend_events(frame([ev()]), source="tushare") == 1
    assert store.upsert_dividend_events(frame([ev()]), source="tushare") == 1
    assert len(table_rows(store)) == 1
    store.upsert_dividend_events(frame([ev(ex_ann_date=None, cash_div=0.6, div_proc="预案")]), source="tushare")
    rows = table_rows(store)
    assert len(rows) == 1
    assert rows[0]["ex_ann_date"] is None and rows[0]["cash_div"] == 0.6 and rows[0]["div_proc"] == "预案"
    assert rows[0]["updated_at"]


def test_upsert_source_is_part_of_key_and_old_years_survive(store: LocalMarketStore) -> None:
    store.upsert_dividend_events(frame([ev(), ev(end_date="20241231", ann_date="20250420")]), source="tushare")
    store.upsert_dividend_events(frame([ev(cash_div=0.9, source="akshare")]), source="akshare")
    rows = table_rows(store)
    assert len(rows) == 3
    by = {(r["source"], r["end_date"]): r for r in rows}
    assert by[("tushare", "20251231")]["cash_div"] == 0.5
    assert by[("akshare", "20251231")]["cash_div"] == 0.9
    assert ("tushare", "20241231") in by
    # A later sync omitting 2024 leaves it in place.
    store.upsert_dividend_events(frame([ev()]), source="tushare")
    assert len(table_rows(store)) == 3


def test_upsert_empty_frame_writes_nothing(store: LocalMarketStore) -> None:
    assert store.upsert_dividend_events(pd.DataFrame(), source="tushare") == 0
    assert table_rows(store) == []


@pytest.mark.parametrize(
    "bad, column",
    [
        ({"ts_code": "600000"}, "ts_code"),
        ({"ts_code": "60000A.SH"}, "ts_code"),
        ({"ts_code": None}, "ts_code"),
        ({"end_date": None}, "end_date"),
        ({"ann_date": "2026/04/20"}, "ann_date"),
        ({"ex_date": "bad"}, "ex_date"),
        ({"cash_div": -0.1}, "cash_div"),
        ({"cash_div": float("inf")}, "cash_div"),
        ({"cash_div": "x"}, "cash_div"),
        ({"status": "proposed"}, "status"),
        ({"div_proc": None}, "div_proc"),
    ],
)
def test_upsert_validation_writes_nothing(store: LocalMarketStore, bad: dict[str, Any], column: str) -> None:
    rows = [ev(), ev(**{"end_date": "20241231", "ann_date": "20250420", **bad})]
    with pytest.raises(ValueError, match=column):
        store.upsert_dividend_events(frame(rows), source="tushare")
    assert table_rows(store) == []


def test_upsert_rejects_mismatched_source_column(store: LocalMarketStore) -> None:
    store.upsert_dividend_events(frame([ev()]), source="tushare")
    with pytest.raises(ValueError, match="source"):
        store.upsert_dividend_events(frame([ev(ex_ann_date=None)]), source="akshare")
    assert table_rows(store)[0]["ex_ann_date"] == "20260510"
    # A null or matching tag is fine.
    assert (
        store.upsert_dividend_events(
            frame([ev(source=None), ev(end_date="20241231", ann_date="20250420")]), source="tushare"
        )
        == 2
    )


def test_upsert_missing_required_column_raises(store: LocalMarketStore) -> None:
    df = frame([ev()]).drop(columns=["div_proc"])
    with pytest.raises(ValueError, match="div_proc"):
        store.upsert_dividend_events(df, source="tushare")


@pytest.mark.parametrize("source", ["", "tu share", " tushare", None, 3])
def test_bad_source_rejected(store: LocalMarketStore, source: Any) -> None:
    with pytest.raises(ValueError, match="source"):
        store.upsert_dividend_events(frame([ev()]), source=source)
    with pytest.raises(ValueError, match="source"):
        store.query_dividend_events(source=source)


def test_dates_accept_date_objects_and_dash_format_and_store_ymd(store: LocalMarketStore) -> None:
    row = ev(end_date=date(2025, 12, 31), ann_date="2026-04-20", ex_ann_date=pd.Timestamp("2026-05-10"), ex_date=None)
    store.upsert_dividend_events(frame([row]), source="tushare")
    r = table_rows(store)[0]
    assert (r["end_date"], r["ann_date"], r["ex_ann_date"], r["ex_date"]) == ("20251231", "20260420", "20260510", None)


# ── AC 4 / 5: query ─────────────────────────────────────────────────────────


def test_query_requires_source_keyword() -> None:
    with pytest.raises(TypeError):
        LocalMarketStore.query_dividend_events(MagicMock())  # type: ignore[call-arg]


def test_query_filters_order_and_columns(store: LocalMarketStore) -> None:
    rows = [
        ev(ts_code="000001.SZ", end_date="20251231", ann_date="20260301"),
        ev(ts_code="000001.SZ", end_date="20251231", ann_date="20260601"),
        ev(ts_code="000001.SZ", end_date="20241231", ann_date="20250301"),
        ev(ts_code="600000.SH", end_date="20250630", ann_date="20250801"),
    ]
    store.upsert_dividend_events(frame(rows), source="tushare")
    store.upsert_dividend_events(frame([ev(ts_code="000001.SZ", source="akshare")]), source="akshare")

    df = store.query_dividend_events(source="tushare")
    assert list(df.columns) == list(EVENT_COLUMNS)
    assert len(df) == 4
    assert df[["ts_code", "end_date", "ann_date"]].values.tolist() == [
        ["000001.SZ", date(2024, 12, 31), date(2025, 3, 1)],
        ["000001.SZ", date(2025, 12, 31), date(2026, 3, 1)],
        ["000001.SZ", date(2025, 12, 31), date(2026, 6, 1)],
        ["600000.SH", date(2025, 6, 30), date(2025, 8, 1)],
    ]
    assert (df["inclusion_weight"] == 1.0).all() and (df["source"] == "tushare").all()
    assert isinstance(df["ex_ann_date"].iloc[0], date)

    sub = store.query_dividend_events(source="tushare", ts_codes=["600000.SH"])
    assert sub["ts_code"].tolist() == ["600000.SH"]
    rng = store.query_dividend_events(source="tushare", end_date_from=date(2025, 1, 1), end_date_to="20251231")
    assert sorted(rng["end_date"].astype(str).tolist()) == ["2025-06-30", "2025-12-31", "2025-12-31"]
    assert store.query_dividend_events(source="tushare", ts_codes=[]).empty
    assert store.query_dividend_events(source="tushare", ts_codes=["000001.SZ"], end_date_from="20250101")[
        "end_date"
    ].tolist() == [
        date(2025, 12, 31),
        date(2025, 12, 31),
    ]


def test_query_empty_result_has_columns_not_none(store: LocalMarketStore) -> None:
    df = store.query_dividend_events(source="nothing")
    assert isinstance(df, pd.DataFrame) and df.empty and list(df.columns) == list(EVENT_COLUMNS)


def test_query_in_list_chunking(store: LocalMarketStore) -> None:
    codes = [f"{i:06d}.SZ" for i in range(1200)]
    store.upsert_dividend_events(frame([ev(ts_code=c) for c in codes]), source="tushare")
    df = store.query_dividend_events(source="tushare", ts_codes=codes)
    assert len(df) == 1200
    assert df["ts_code"].tolist() == sorted(codes)


# ── AC 6: round-trip into step 1 ────────────────────────────────────────────


W = frame([{"ts_code": CODE, "weight": 0.05}])
P = frame([{"ts_code": CODE, "close": 10.0}])
T = TimeToMaturity.compute_T(ASOF, EXPIRY)[1]


def run(store: LocalMarketStore) -> Any:
    events = LocalDividendEventProvider(store, source="tushare").get_dividend_events()
    return contract_dividend_yield(
        asof=ASOF, expiry=EXPIRY, spot=SPOT, rate=0.0, weights=W, prices=P, events=events, weight_unit="fraction"
    )


def test_roundtrip_implemented_row(store: LocalMarketStore) -> None:
    store.upsert_dividend_events(frame([ev()]), source="tushare")
    res = run(store)
    assert res.confirmed_points == pytest.approx(10.0) and res.confirmed_pv == pytest.approx(10.0)
    assert res.q_eff == pytest.approx(-math.log(1 - 10.0 / SPOT) / T)
    assert res.quality == "ok"


def test_roundtrip_proposed_row_hides_ex_date(store: LocalMarketStore) -> None:
    store.upsert_dividend_events(frame([ev(ex_ann_date=None, div_proc="预案")]), source="tushare")
    assert table_rows(store)[0]["ex_date"] == "20260601"  # the table still holds it
    res = run(store)
    assert res.q_eff == 0.0 and res.quality == "ok"
    assert res.unscheduled_points == pytest.approx(10.0)
    assert res.schedule["ex_date"].isna().all()


def test_roundtrip_future_revision_is_returned_and_dropped_by_step1(store: LocalMarketStore) -> None:
    store.upsert_dividend_events(frame([ev(), ev(ann_date="20260601", cash_div=0.6)]), source="tushare")
    events = LocalDividendEventProvider(store, source="tushare").get_dividend_events()
    assert len(events) == 2
    res = run(store)
    assert res.n_lookahead_dropped == 1 and res.confirmed_points == pytest.approx(10.0)


# ── AC 8: Tushare normalizer ────────────────────────────────────────────────


def norm_ts(rows: list[dict[str, Any]]) -> pd.DataFrame:
    return normalize_tushare_dividends(frame(rows))


def test_tushare_implemented_row() -> None:
    out = norm_ts([tushare_row()])
    assert list(out.columns) == list(EVENT_COLUMNS)
    r = out.iloc[0]
    assert r["ts_code"] == CODE and r["end_date"] == date(2025, 12, 31) and r["cash_div"] == 0.5
    assert (
        r["ann_date"] == date(2026, 4, 20)
        and r["ex_ann_date"] == date(2026, 5, 10)
        and r["ex_date"] == date(2026, 6, 1)
    )
    assert r["status"] == "confirmed" and r["inclusion_weight"] == 1.0 and r["source"] == "tushare"
    assert r["div_proc"] == "实施" and r["latest_ann_date"] is None


def test_tushare_cash_is_pre_tax_per_share_and_bonus_ignored() -> None:
    out = norm_ts([tushare_row(cash_div=0.5, cash_div_tax=0.2, stk_div=1.0, stk_bo_rate=0.5)])
    assert out["cash_div"].iloc[0] == 0.5


def test_tushare_same_day_proposal_and_implementation_is_valid() -> None:
    out = norm_ts([tushare_row(ann_date="20260510", imp_ann_date="20260510")])
    assert out["ex_ann_date"].iloc[0] == date(2026, 5, 10)


@pytest.mark.parametrize("override", [{"imp_ann_date": None}, {"ex_date": None}, {"imp_ann_date": "20260419"}])
def test_tushare_implemented_without_usable_pair_degrades_with_warning(
    caplog: pytest.LogCaptureFixture, override: dict[str, Any]
) -> None:
    with caplog.at_level(logging.WARNING, logger="index_pricing.dividend_events"):
        out = norm_ts([tushare_row(**override)])
    assert out["ex_ann_date"].iloc[0] is None and out["cash_div"].iloc[0] == 0.5
    assert out["ex_date"].iloc[0] == (None if override.get("ex_date", "x") is None else date(2026, 6, 1))
    assert any("实施" in rec.message for rec in caplog.records)
    # The degraded row is safe for step 1 (confirmed row with null ex_ann_date is "unscheduled", never raises).
    res = contract_dividend_yield(
        asof=ASOF, expiry=EXPIRY, spot=SPOT, rate=0.0, weights=W, prices=P, events=out, weight_unit="fraction"
    )
    assert res.q_eff == 0.0


@pytest.mark.parametrize("proc", ["预案", "股东大会预案", "股东大会通过"])
def test_tushare_proposal_rows(proc: str) -> None:
    out = norm_ts([tushare_row(div_proc=proc, imp_ann_date="20260510")])
    assert out["ex_ann_date"].iloc[0] is None and out["ex_date"].iloc[0] == date(2026, 6, 1)
    assert out["cash_div"].iloc[0] == 0.5 and out["div_proc"].iloc[0] == proc
    assert norm_ts([tushare_row(div_proc=proc, cash_div=None)]).empty
    assert norm_ts([tushare_row(div_proc=proc, cash_div=0.0)])["cash_div"].iloc[0] == 0.0


@pytest.mark.parametrize("proc", ["不分配", "未通过", "停止实施"])
def test_tushare_terminal_rows_zeroed(proc: str) -> None:
    out = norm_ts([tushare_row(div_proc=proc, cash_div=0.7)])
    r = out.iloc[0]
    assert r["cash_div"] == 0.0 and r["ex_ann_date"] is None and r["ex_date"] is None and r["div_proc"] == proc


def test_tushare_unknown_blank_and_missing_dates_skipped(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="index_pricing.dividend_events"):
        out = norm_ts(
            [
                tushare_row(div_proc=""),
                tushare_row(div_proc=None),
                tushare_row(div_proc="董事会否决"),
                tushare_row(ann_date=None),
                tushare_row(end_date=None),
                tushare_row(ts_code="000001.SZ"),
            ]
        )
    assert out["ts_code"].tolist() == ["000001.SZ"]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "董事会否决" in warnings[0].message
    assert sum(1 for r in caplog.records if r.levelno == logging.INFO and "skipped" in r.message) == 1


@pytest.mark.parametrize("proc", ["实施分配", "实施方案", "董事会预案", "决案"])
def test_tushare_rejects_eastmoney_stage_labels(caplog: pytest.LogCaptureFixture, proc: str) -> None:
    """Vendor label sets stay disjoint: an Eastmoney stage name on a Tushare frame never publishes imp_ann_date."""
    with caplog.at_level(logging.WARNING, logger="index_pricing.dividend_events"):
        out = norm_ts([tushare_row(div_proc=proc, imp_ann_date="20260510", ex_date="20260601")])
    assert out.empty
    assert any(proc in r.message for r in caplog.records if r.levelno == logging.WARNING)


def test_tushare_missing_column_and_empty() -> None:
    with pytest.raises(ValueError, match="imp_ann_date"):
        normalize_tushare_dividends(frame([tushare_row()]).drop(columns=["imp_ann_date"]))
    out = normalize_tushare_dividends(pd.DataFrame(columns=[*tushare_row().keys()]))
    assert out.empty and list(out.columns) == list(EVENT_COLUMNS)


# ── AC 9: TushareProvider.dividend ──────────────────────────────────────────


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


def test_provider_dividend_requires_selector(ts_provider: Any) -> None:
    with pytest.raises(ValueError, match="ts_code"):
        ts_provider.dividend(end_date="20251231")
    ts_provider.pro.dividend.assert_not_called()


def test_provider_dividend_schema_check_not_cached(ts_provider: Any) -> None:
    ts_provider.pro.dividend.return_value = pd.DataFrame({"ts_code": [CODE]})
    with pytest.raises(ValueError, match="schema"):
        ts_provider.dividend(ts_code=CODE)
    assert list(ts_provider.cache_dir.glob("*.pkl")) == []
    assert ts_provider.pro.dividend.call_count == 1


def test_provider_dividend_row_cap_not_cached(ts_provider: Any) -> None:
    ts_provider.pro.dividend.return_value = frame(
        [tushare_row(ann_date=f"2026{i // 28 + 1:02d}{i % 28 + 1:02d}") for i in range(2000)]
    )
    with pytest.raises(RuntimeError, match="2000"):
        ts_provider.dividend(ts_code=CODE)
    assert list(ts_provider.cache_dir.glob("*.pkl")) == []
    assert ts_provider.pro.dividend.call_count == 1


def test_provider_dividend_good_frame_is_cached(ts_provider: Any) -> None:
    ts_provider.pro.dividend.return_value = frame([tushare_row()])
    a = ts_provider.dividend(ts_code=CODE)
    b = ts_provider.dividend(ts_code=CODE)
    assert ts_provider.pro.dividend.call_count == 1
    ts_provider.pro.dividend.assert_called_once_with(ts_code=CODE)
    assert a.equals(b) and a is not b
    assert len(list(ts_provider.cache_dir.glob("*.pkl"))) == 1


# ── AC 10: TushareDividendEventProvider ─────────────────────────────────────


class FakeSource:
    def __init__(self, frames: dict[str, pd.DataFrame], fail: set[str] | None = None) -> None:
        self.frames = frames
        self.fail = fail or set()
        self.calls: list[dict[str, Any]] = []

    def dividend(self, **kwargs: Any) -> pd.DataFrame:
        self.calls.append(kwargs)
        key = kwargs.get("ts_code") or kwargs.get("ann_date")
        if key in self.fail:
            raise RuntimeError("vendor down")
        return self.frames[key]


def test_tushare_event_provider_per_code_and_local_end_filter() -> None:
    src = FakeSource(
        {
            CODE: frame([tushare_row(), tushare_row(end_date="20241231", ann_date="20250420")]),
            "000001.SZ": frame([tushare_row(ts_code="000001.SZ", end_date="20250630", ann_date="20250801")]),
        }
    )
    out = TushareDividendEventProvider(src).get_dividend_events(
        ts_codes=[CODE, "000001.SZ"], end_date_from=date(2025, 1, 1), end_date_to=date(2025, 12, 31)
    )
    assert [c["ts_code"] for c in src.calls] == [CODE, "000001.SZ"]
    assert sorted(zip(out["ts_code"], out["end_date"], strict=True)) == [
        ("000001.SZ", date(2025, 6, 30)),
        (CODE, date(2025, 12, 31)),
    ]


@pytest.mark.parametrize("codes", [None, []])
def test_tushare_event_provider_requires_codes(codes: Any) -> None:
    src = FakeSource({})
    with pytest.raises(ValueError, match="ts_codes"):
        TushareDividendEventProvider(src).get_dividend_events(ts_codes=codes)
    assert src.calls == []


def test_tushare_event_provider_one_failure_aborts() -> None:
    src = FakeSource({CODE: frame([tushare_row()])}, fail={"000001.SZ"})
    with pytest.raises(RuntimeError, match="vendor down"):
        TushareDividendEventProvider(src).get_dividend_events(ts_codes=[CODE, "000001.SZ"])


def test_tushare_event_provider_by_ann_date() -> None:
    src = FakeSource({"20260420": frame([tushare_row(), tushare_row(ts_code="000001.SZ")])})
    out = TushareDividendEventProvider(src).get_dividend_events_by_ann_date(date(2026, 4, 20))
    assert src.calls == [{"ann_date": "20260420"}] and len(out) == 2


# ── AC 11: AKShare normalizer ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "raw, expected",
    [
        (1, "000001.SZ"),
        ("1", "000001.SZ"),
        ("600000", "600000.SH"),
        (600000, "600000.SH"),
        ("920001", "920001.SH"),
        ("300750", "300750.SZ"),
        ("200001", "200001.SZ"),
        ("430047", "430047.BJ"),
        ("830799", "830799.BJ"),
        ("600000.sh", "600000.SH"),
        ("000001.SZ", "000001.SZ"),
        ("ABC", None),
        ("1234567", None),
        ("500000", None),
        (None, None),
        (float("nan"), None),
        ("", None),
        (np.int64(1), "000001.SZ"),
        (np.float64(1.0), "000001.SZ"),
        (1.0, "000001.SZ"),
        ("1.0", "000001.SZ"),
        (600000.0, "600000.SH"),
        (1.5, None),
        (-1.0, None),
        (True, None),
    ],
)
def test_to_ts_code(raw: Any, expected: str | None) -> None:
    assert to_ts_code(raw) == expected


def test_akshare_fhps_mapping() -> None:
    out = normalize_akshare_fhps(frame([ak_row()]), end_date="20251231")
    r = out.iloc[0]
    assert r["ts_code"] == CODE and r["end_date"] == date(2025, 12, 31)
    assert r["cash_div"] == 0.5  # 每10股派5元
    assert r["ann_date"] == date(2026, 4, 20) and r["ex_date"] == date(2026, 6, 1)
    assert r["ex_ann_date"] is None and r["latest_ann_date"] == date(2026, 4, 20)
    assert r["status"] == "confirmed" and r["source"] == "akshare" and r["div_proc"] == "预案"


def test_akshare_implemented_never_sets_ex_ann_date() -> None:
    out = normalize_akshare_fhps(
        frame([ak_row(方案进度="实施分配", 最新公告日期=date(2026, 5, 10))]), end_date="20251231"
    )
    assert out["ex_ann_date"].iloc[0] is None and out["latest_ann_date"].iloc[0] == date(2026, 5, 10)
    assert out["ex_date"].iloc[0] == date(2026, 6, 1) and out["cash_div"].iloc[0] == 0.5


def test_akshare_board_proposal_label_kept() -> None:
    raw = frame([ak_row(方案进度="董事会预案", 最新公告日期=date(2026, 4, 25), **{"现金分红-现金分红比例": 5.0})])
    out = normalize_akshare_fhps(raw, end_date="20251231")
    r = out.iloc[0]
    assert r["div_proc"] == "董事会预案" and r["status"] == "confirmed"
    assert r["cash_div"] == 0.5 and r["ex_date"] == date(2026, 6, 1)
    assert r["ex_ann_date"] is None and r["latest_ann_date"] == date(2026, 4, 25)
    blank = frame([ak_row(方案进度="董事会预案", **{"现金分红-现金分红比例": "--"})])
    assert normalize_akshare_fhps(blank, end_date="20251231").empty
    zero = frame([ak_row(方案进度="董事会预案", **{"现金分红-现金分红比例": 0})])
    assert normalize_akshare_fhps(zero, end_date="20251231")["cash_div"].iloc[0] == 0.0


def test_akshare_float64_code_column() -> None:
    raw = frame([ak_row(代码=1), ak_row(代码=600000), ak_row(代码=None)])
    assert str(raw["代码"].dtype) == "float64"
    out = normalize_akshare_fhps(raw, end_date="20251231")
    assert out["ts_code"].tolist() == ["000001.SZ", "600000.SH"]


def test_akshare_ann_date_fallback_and_skip() -> None:
    out = normalize_akshare_fhps(frame([ak_row(预案公告日=None, 最新公告日期=date(2026, 4, 25))]), end_date="20251231")
    assert out["ann_date"].iloc[0] == date(2026, 4, 25)
    assert normalize_akshare_fhps(frame([ak_row(预案公告日=None, 最新公告日期=None)]), end_date="20251231").empty


@pytest.mark.parametrize("blank", ["--", "—", "", None, float("nan")])
def test_akshare_blank_cash_skipped_on_non_terminal(blank: Any) -> None:
    assert normalize_akshare_fhps(frame([ak_row(**{"现金分红-现金分红比例": blank})]), end_date="20251231").empty


@pytest.mark.parametrize("proc", ["不分配", "未通过", "停止实施"])
def test_akshare_terminal_zeroed(proc: str) -> None:
    out = normalize_akshare_fhps(frame([ak_row(方案进度=proc, **{"现金分红-现金分红比例": "--"})]), end_date="20251231")
    r = out.iloc[0]
    assert r["cash_div"] == 0.0 and r["ex_date"] is None and r["ex_ann_date"] is None and r["div_proc"] == proc


def test_akshare_bad_code_and_unknown_progress_skipped(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="index_pricing.dividend_events"):
        out = normalize_akshare_fhps(
            frame([ak_row(代码="ABC"), ak_row(方案进度="董事会通过"), ak_row(代码=1)]), end_date="20251231"
        )
    assert out["ts_code"].tolist() == ["000001.SZ"]
    assert any("董事会通过" in r.message for r in caplog.records)


def test_akshare_missing_column_raises() -> None:
    with pytest.raises(ValueError, match="方案进度"):
        normalize_akshare_fhps(frame([ak_row()]).drop(columns=["方案进度"]), end_date="20251231")
    with pytest.raises(ValueError, match="代码"):
        normalize_akshare_fhps(frame([ak_row()]).drop(columns=["代码"]), end_date="20251231")


def test_akshare_detail_mapping() -> None:
    raw = frame([{**ak_row(), "报告期": date(2025, 12, 31)}, {**ak_row(), "报告期": date(2025, 6, 30)}]).drop(
        columns=["代码"]
    )
    assert "代码" not in raw.columns
    out = normalize_akshare_fhps_detail(raw, ts_code="600000")
    assert out["ts_code"].tolist() == [CODE, CODE]
    assert normalize_akshare_fhps_detail(raw, ts_code="600000.SH")["ts_code"].tolist() == [CODE, CODE]
    assert out["end_date"].tolist() == [date(2025, 12, 31), date(2025, 6, 30)]
    with pytest.raises(ValueError, match="报告期"):
        normalize_akshare_fhps_detail(raw.drop(columns=["报告期"]), ts_code="600000")


# ── AC 12: AkshareDividendEventProvider ─────────────────────────────────────


@pytest.fixture
def fake_ak(monkeypatch: pytest.MonkeyPatch) -> Any:
    calls: dict[str, list[Any]] = {"fhps": [], "detail": []}
    mod = types.ModuleType("akshare")

    def stock_fhps_em(date: str = "") -> pd.DataFrame:
        calls["fhps"].append(date)
        return frame([ak_row(), ak_row(代码="000001")])

    def stock_fhps_detail_em(symbol: str = "") -> pd.DataFrame:
        calls["detail"].append(symbol)
        return frame([{**ak_row(), "报告期": date(2025, 12, 31)}]).drop(columns=["代码"])

    mod.stock_fhps_em = stock_fhps_em  # type: ignore[attr-defined]
    mod.stock_fhps_detail_em = stock_fhps_detail_em  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "akshare", mod)
    return mod, calls


def test_quarter_ends_between() -> None:
    assert quarter_ends_between(date(2025, 1, 1), date(2025, 12, 31)) == [
        "20250331",
        "20250630",
        "20250930",
        "20251231",
    ]
    assert quarter_ends_between(date(2025, 4, 1), date(2026, 3, 31)) == ["20250630", "20250930", "20251231", "20260331"]
    assert quarter_ends_between(date(2025, 5, 1), date(2025, 6, 1)) == []


def test_akshare_provider_range_iterates_quarter_ends(fake_ak: Any) -> None:
    _, calls = fake_ak
    out = AkshareDividendEventProvider().get_dividend_events(
        end_date_from=date(2025, 1, 1), end_date_to=date(2025, 12, 31)
    )
    assert calls["fhps"] == ["20250331", "20250630", "20250930", "20251231"] and calls["detail"] == []
    assert len(out) == 8 and set(out["end_date"].astype(str)) == {
        "2025-03-31",
        "2025-06-30",
        "2025-09-30",
        "2025-12-31",
    }


def test_akshare_provider_single_non_quarter_date(fake_ak: Any) -> None:
    _, calls = fake_ak
    AkshareDividendEventProvider().get_dividend_events(end_date_from=date(2025, 5, 1), end_date_to=date(2025, 5, 1))
    assert calls["fhps"] == ["20250501"]


def test_akshare_provider_codes_only_uses_detail(fake_ak: Any) -> None:
    _, calls = fake_ak
    out = AkshareDividendEventProvider().get_dividend_events(ts_codes=["600000.SH", "000001.SZ"])
    assert calls["detail"] == ["600000", "000001"] and calls["fhps"] == []
    assert out["ts_code"].tolist() == ["600000.SH", "000001.SZ"]


def test_akshare_provider_both_set_filters(fake_ak: Any) -> None:
    _, calls = fake_ak
    out = AkshareDividendEventProvider().get_dividend_events(
        ts_codes=["000001.SZ"], end_date_from=date(2025, 10, 1), end_date_to=date(2025, 12, 31)
    )
    assert calls["fhps"] == ["20251231"] and calls["detail"] == []
    assert out["ts_code"].tolist() == ["000001.SZ"]


def test_akshare_provider_both_set_maps_bare_codes_and_rejects_unmappable(fake_ak: Any) -> None:
    out = AkshareDividendEventProvider().get_dividend_events(
        ts_codes=["000001"], end_date_from=date(2025, 12, 31), end_date_to=date(2025, 12, 31)
    )
    assert out["ts_code"].tolist() == ["000001.SZ"]
    with pytest.raises(ValueError, match="ts_codes"):
        AkshareDividendEventProvider().get_dividend_events(
            ts_codes=["ABC"], end_date_from=date(2025, 12, 31), end_date_to=date(2025, 12, 31)
        )
    with pytest.raises(ValueError, match="ts_codes"):
        AkshareDividendEventProvider().get_dividend_events(ts_codes=["ABC"])


def test_akshare_provider_requires_arguments(fake_ak: Any) -> None:
    with pytest.raises(ValueError):
        AkshareDividendEventProvider().get_dividend_events()
    with pytest.raises(ValueError):
        AkshareDividendEventProvider().get_dividend_events(end_date_from=date(2025, 1, 1))


def test_akshare_provider_none_and_exception_propagate(fake_ak: Any) -> None:
    mod, _ = fake_ak
    mod.stock_fhps_em = lambda date="": None
    with pytest.raises(ValueError, match="None"):
        AkshareDividendEventProvider().get_dividend_events(
            end_date_from=date(2025, 12, 31), end_date_to=date(2025, 12, 31)
        )

    def boom(date: str = "") -> pd.DataFrame:
        raise ConnectionError("offline")

    mod.stock_fhps_em = boom
    with pytest.raises(ConnectionError):
        AkshareDividendEventProvider().get_dividend_events(
            end_date_from=date(2025, 12, 31), end_date_to=date(2025, 12, 31)
        )


# ── AC 13: sync ─────────────────────────────────────────────────────────────


def test_sync_fetch_once_upsert_once_idempotent(store: LocalMarketStore) -> None:
    src = FakeSource({CODE: frame([tushare_row()])})
    provider = TushareDividendEventProvider(src)
    assert sync_dividend_events(provider, store, source="tushare", ts_codes=[CODE]) == 1
    assert sync_dividend_events(provider, store, source="tushare", ts_codes=[CODE]) == 1
    assert len(src.calls) == 2 and len(table_rows(store)) == 1


def test_sync_fetch_failure_leaves_store_unchanged(store: LocalMarketStore) -> None:
    provider = TushareDividendEventProvider(FakeSource({}, fail={CODE}))
    with pytest.raises(RuntimeError):
        sync_dividend_events(provider, store, source="tushare", ts_codes=[CODE])
    assert table_rows(store) == []


def test_sync_akshare_round_trip_is_unscheduled_in_step1(store: LocalMarketStore, fake_ak: Any) -> None:
    n = sync_dividend_events(
        AkshareDividendEventProvider(),
        store,
        source="akshare",
        end_date_from=date(2025, 12, 31),
        end_date_to=date(2025, 12, 31),
    )
    assert n == 2
    events = LocalDividendEventProvider(store, source="akshare").get_dividend_events(ts_codes=[CODE])
    res = contract_dividend_yield(
        asof=ASOF, expiry=EXPIRY, spot=SPOT, rate=0.0, weights=W, prices=P, events=events, weight_unit="fraction"
    )
    assert res.q_eff == 0.0 and res.unscheduled_points == pytest.approx(10.0)
    assert LocalDividendEventProvider(store, source="tushare").get_dividend_events().empty


# ── AC 14: import boundary ──────────────────────────────────────────────────


def test_package_import_does_not_load_akshare_or_dividend_events() -> None:
    code = """
import json, sys
sys.path.insert(0, sys.argv[1])
import index_pricing
print(json.dumps([m for m in ("akshare", "index_pricing.dividend_events") if m in sys.modules]))
"""
    out = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []


def test_dividend_events_module_import_boundary() -> None:
    code = """
import importlib.util, json, sys, types
root = sys.argv[1]
pkg = types.ModuleType("index_pricing"); pkg.__path__ = [root + "/index_pricing"]
sys.modules["index_pricing"] = pkg
path = root + "/index_pricing/dividend_events.py"
spec = importlib.util.spec_from_file_location("index_pricing.dividend_events", path)
mod = importlib.util.module_from_spec(spec); sys.modules[spec.name] = mod
spec.loader.exec_module(mod)
names = ("tushare", "akshare", "index_pricing.providers", "index_pricing.engine", "index_pricing.dividends")
forbidden = [m for m in names if m in sys.modules]
print(json.dumps(forbidden))
"""
    out = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, check=True)
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []
