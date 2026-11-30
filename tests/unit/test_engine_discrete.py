from __future__ import annotations

import logging
import math
import threading
import time
from datetime import date, timedelta
from typing import Any
from unittest.mock import patch

import pandas as pd
import pytest

from index_pricing.analytics import CostOfCarryPricer, TimeToMaturity
from index_pricing.calendars import TradeCalendar
from index_pricing.dividends import DiscreteDividendError
from index_pricing.engine import DIVIDEND_COLUMNS, INDEX_REGISTRY, BatchRunner, EngineConfig, LiveMonitor, PricingEngine
from index_pricing.models import IndexSpec, PricingInputs

ASOF = date(2026, 5, 6)
EXPIRY = date(2026, 6, 19)  # IF2606, 44 calendar days
DAYS = (EXPIRY - ASOF).days
S, F, R = 4000.0, 3980.0, 0.02
IF = INDEX_REGISTRY["IF"]


class StaticMarket:
    def __init__(self, spot: float = S, fut: float = F) -> None:
        self.spot, self.fut = spot, fut

    def get_spot_close(self, asof: date, spot_code: str) -> float:
        return self.spot

    def get_fut_close(self, asof: date, fut_code: str) -> float:
        return self.fut


class StaticRate:
    def get_shibor_rate(self, asof: date, days_to_expiry: int) -> float:
        return R


class SpyDy:
    """Fallback yield provider. `forbid=True` fails the test if the engine calls it."""

    def __init__(self, q: float = 0.0123, forbid: bool = False, raise_exc: Exception | None = None) -> None:
        self.q, self.forbid, self.raise_exc, self.calls = q, forbid, raise_exc, []

    def get_dividend_yield(self, asof: date, index: IndexSpec, expiry_date: date) -> float:
        self.calls.append((asof, index.product, expiry_date))
        if self.forbid:
            pytest.fail("fallback dy_provider must not be called here")
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.q


class StubWeights:
    def __init__(
        self, frames: dict[str, pd.DataFrame | None] | pd.DataFrame | None, raise_exc: Exception | None = None
    ) -> None:
        self.frames, self.raise_exc, self.calls = frames, raise_exc, []

    def get_index_weights(self, index_code: str, asof: date) -> pd.DataFrame:
        self.calls.append((index_code, asof))
        if self.raise_exc is not None:
            raise self.raise_exc
        if isinstance(self.frames, dict):
            return self.frames[index_code]
        return self.frames


class StubCloses:
    def __init__(self, frame: pd.DataFrame | None) -> None:
        self.frame, self.calls = frame, []

    def get_constituent_closes(self, asof: date) -> pd.DataFrame:
        self.calls.append(asof)
        return self.frame


class StubEvents:
    """Applies the end_date filter like the real store so the window assertions are meaningful."""

    def __init__(self, frame: pd.DataFrame, apply_filter: bool = True) -> None:
        self.frame, self.apply_filter, self.calls = frame, apply_filter, []

    def get_dividend_events(self, *, ts_codes=None, end_date_from=None, end_date_to=None) -> pd.DataFrame:
        self.calls.append(
            {"ts_codes": list(ts_codes or []), "end_date_from": end_date_from, "end_date_to": end_date_to}
        )
        df = self.frame
        if self.apply_filter and not df.empty:
            wanted = set(ts_codes or [])
            keep = [
                (end_date_from is None or e >= end_date_from)
                and (end_date_to is None or e <= end_date_to)
                and (not wanted or c in wanted)
                for c, e in zip(df["ts_code"].tolist(), df["end_date"].tolist(), strict=True)
            ]
            df = df[keep].reset_index(drop=True)
        return df


def weights(rows: list[tuple[str, float]], trade_date: date | None = date(2026, 4, 30)) -> pd.DataFrame:
    df = pd.DataFrame([{"index_code": "000300.SH", "con_code": c, "ts_code": c, "weight": w} for c, w in rows])
    if trade_date is not None:
        df["trade_date"] = trade_date.strftime("%Y%m%d")
    return df


def closes(rows: list[tuple[str, float]], trade_date: date = ASOF) -> pd.DataFrame:
    return pd.DataFrame([{"ts_code": c, "trade_date": trade_date.strftime("%Y%m%d"), "close": p} for c, p in rows])


def event(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "ts_code": "600000.SH",
        "end_date": date(2025, 12, 31),
        "cash_div": 1.0,
        "ann_date": date(2026, 4, 20),
        "ex_ann_date": date(2026, 5, 4),
        "ex_date": date(2026, 6, 1),
        "status": "confirmed",
        "inclusion_weight": 1.0,
        "div_proc": "实施",
        "source": "tushare",
        "latest_ann_date": None,
    }
    row.update(overrides)
    return row


def events(rows: list[dict[str, Any]]) -> pd.DataFrame:
    cols = list(event().keys())
    return pd.DataFrame(rows, columns=cols)


W = weights([("600000.SH", 10.0), ("600001.SH", 85.0)])  # sum 95: inside [90, 110], not renormalised
P = closes([("600000.SH", 20.0), ("600001.SH", 10.0)])
EV = events([event()])
POINTS = S * 0.10 * 1.0 / 20.0  # 20


def calendar() -> TradeCalendar:
    rows, d = [], date(2026, 1, 1)
    while d <= date(2026, 12, 31):
        rows.append({"cal_date": d.strftime("%Y%m%d"), "is_open": int(d.weekday() < 5)})
        d += timedelta(days=1)
    return TradeCalendar(exchange="CFFEX", df=pd.DataFrame(rows))


def engine(
    *,
    w: Any = W,
    p: Any = P,
    ev: Any = EV,
    dy: SpyDy | None = None,
    mode: str = "discrete",
    cfg: EngineConfig | None = None,
    market: StaticMarket | None = None,
) -> PricingEngine:
    return PricingEngine(
        market_data=market or StaticMarket(),
        rate_data=StaticRate(),
        dy_provider=dy or SpyDy(forbid=True),
        cfg=cfg or EngineConfig(cache_dir=None),
        dividend_mode=mode,
        trade_calendar=calendar(),
        dividend_events=ev if (ev is None or isinstance(ev, StubEvents)) else StubEvents(ev),
        index_weights=w if (w is None or isinstance(w, StubWeights)) else StubWeights(w),
        constituent_closes=p if (p is None or isinstance(p, StubCloses)) else StubCloses(p),
    )


# ── AC 1 / 3: modes and construction ───────────────────────────────────────


def test_unknown_mode_message_names_discrete() -> None:
    with pytest.raises(ValueError, match="discrete"):
        engine(mode="bogus")


@pytest.mark.parametrize("mode", ["discrete", " Discrete ", "constituent", "index"])
def test_injected_engine_never_touches_tushare_or_sqlite(mode: str) -> None:
    with (
        patch("index_pricing.engine.TushareProvider", side_effect=AssertionError("TushareProvider built")),
        patch("index_pricing.local_store.LocalMarketStore", side_effect=AssertionError("LocalMarketStore built")),
    ):
        e = engine(mode=mode, dy=SpyDy(q=0.015))
    assert e.is_discrete == (mode.strip().lower() == "discrete")
    assert e.price_contract(IF, "2606", ASOF).FV > 0


# ── AC 5: the numbers ───────────────────────────────────────────────────────


def test_ac5_numbers_and_no_renormalisation() -> None:
    e = engine()
    res = e.price_contract(IF, "2606", ASOF)
    d = res.dividends
    assert d is not None and d.action == "use_q" and d.quality == "ok"
    assert d.div_points == pytest.approx(POINTS)  # 20, not 20 * 100/95
    days, T = TimeToMaturity.compute_T(ASOF, EXPIRY)
    assert days == 44
    assert d.ann_basis == pytest.approx((F - S) / S * 365 / 44)
    assert d.ann_basis_dvadj == pytest.approx(0.0, abs=1e-12)
    q_eff = res.inputs.q
    assert d.q_disc == q_eff and q_eff > 0
    assert res.FV == pytest.approx(S * math.exp((R - q_eff) * T))
    ref = CostOfCarryPricer().price(PricingInputs(ASOF, S, F, R, q_eff, T), threshold=0.005)
    assert (res.FV, res.deviation, res.signal, res.implied_q) == (ref.FV, ref.deviation, ref.signal, ref.implied_q)
    assert e.index_weights.calls == [("000300.SH", ASOF)]  # type: ignore[union-attr]
    assert d.q_gap == pytest.approx(res.implied_q - q_eff)


def test_spot_and_rate_passed_to_dividend_function_are_the_pricing_inputs() -> None:
    seen: dict[str, float] = {}
    import index_pricing.engine as eng

    real = eng.resolve_discrete_dividend

    def spy(**kw: Any):
        seen["spot"], seen["rate"] = kw["spot"], kw["rate"]
        return real(**kw)

    with patch.object(eng, "resolve_discrete_dividend", side_effect=spy):
        engine(market=StaticMarket(spot=4123.4, fut=4100.0)).price_contract(IF, "2606", ASOF)
    assert seen == {"spot": 4123.4, "rate": R}


# ── AC 6: real zero vs missing ──────────────────────────────────────────────


def test_out_of_window_confirmed_rows_are_a_real_zero() -> None:
    ev = events([event(ex_date=date(2026, 7, 1)), event(ts_code="600001.SH", ex_date=date(2026, 4, 1))])
    res = engine(ev=ev).price_contract(IF, "2606", ASOF)
    _, T = TimeToMaturity.compute_T(ASOF, EXPIRY)
    assert res.inputs.q == 0.0 and res.dividends is not None
    assert res.dividends.action == "use_q" and res.dividends.quality == "ok" and res.dividends.q_disc == 0.0
    assert res.FV == pytest.approx(S * math.exp(R * T))
    assert res.dividends.div_points == 0.0


def test_empty_event_frame_is_fallback_not_zero(caplog: pytest.LogCaptureFixture) -> None:
    dy = SpyDy(q=0.0123)
    with caplog.at_level(logging.WARNING, logger="index_pricing.engine"):
        res = engine(ev=events([]), dy=dy).price_contract(IF, "2606", ASOF)
    assert res.inputs.q == 0.0123 and len(dy.calls) == 1
    assert res.dividends is not None and res.dividends.fallback_reason == "no_events"
    assert any("no_events" in r.message and "IF2606" in r.message and "2026-05-06" in r.message for r in caplog.records)


def test_no_event_provider_is_fallback_with_its_own_reason(caplog: pytest.LogCaptureFixture) -> None:
    dy = SpyDy(q=0.0123)
    with caplog.at_level(logging.WARNING, logger="index_pricing.engine"):
        res = engine(ev=None, dy=dy).price_contract(IF, "2606", ASOF)
    assert res.inputs.q == 0.0123 and len(dy.calls) == 1
    assert res.dividends is not None and res.dividends.fallback_reason == "no_event_provider"
    assert any("no_event_provider" in r.message for r in caplog.records)


# ── AC 7: fallback reasons ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "kw, reason",
    [
        ({"w": None}, "no_weights"),
        ({"w": weights([])}, "no_weights"),
        ({"w": weights([("600000.SH", 10.0)], trade_date=date(2026, 5, 7))}, "no_weights"),  # only a future snapshot
        ({"w": weights([("600000.SH", 10.0), ("600001.SH", 79.9)])}, "weight_sum"),
        ({"w": weights([("600000.SH", 60.0), ("600001.SH", 50.1)])}, "weight_sum"),
        ({"p": None}, "no_closes"),
        ({"p": closes([])}, "no_closes"),
        ({"ev": events([])}, "no_events"),
    ],
)
def test_fallback_reasons(caplog: pytest.LogCaptureFixture, kw: dict[str, Any], reason: str) -> None:
    dy = SpyDy(q=0.0123)
    with caplog.at_level(logging.WARNING, logger="index_pricing.engine"):
        res = engine(dy=dy, **kw).price_contract(IF, "2606", ASOF)
    d = res.dividends
    assert d is not None and d.action == "fallback" and d.quality == "fallback_dv_ttm" and d.fallback_reason == reason
    assert len(dy.calls) == 1 and res.inputs.q == 0.0123
    assert d.q_disc is None and d.div_points is None and d.div_points_predicted is None
    assert d.div_points_unscheduled is None and d.ann_basis_dvadj is None and d.q_gap is None
    assert d.ann_basis == pytest.approx((F - S) / S * 365 / DAYS)
    assert any(reason in r.message and "IF2606" in r.message and "2026-05-06" in r.message for r in caplog.records)
    assert not any("ts_code" in r.message for r in caplog.records)  # no raw frame in the log


def test_weight_sum_bounds_inclusive() -> None:
    for total in (90.0, 110.0):
        w = weights([("600000.SH", 10.0), ("600001.SH", total - 10.0)])
        res = engine(w=w).price_contract(IF, "2606", ASOF)
        assert res.dividends is not None and res.dividends.action == "use_q"


def test_provider_exceptions_propagate_not_fallback() -> None:
    dy = SpyDy(forbid=True)
    with pytest.raises(RuntimeError, match="weights down"):
        engine(w=StubWeights(None, raise_exc=RuntimeError("weights down")), dy=dy).price_contract(IF, "2606", ASOF)
    with pytest.raises(RuntimeError, match="dy down"):
        engine(ev=events([]), dy=SpyDy(raise_exc=RuntimeError("dy down"))).price_contract(IF, "2606", ASOF)


# ── AC 8: incomplete raises ─────────────────────────────────────────────────


def test_incomplete_raises_discrete_dividend_error() -> None:
    # A provider that ignores ts_codes hands back a 分红 for a name outside the as-of basket.
    ev = StubEvents(events([event(), event(ts_code="600002.SH", cash_div=0.3)]), apply_filter=False)
    w = weights([("600000.SH", 10.0), ("600001.SH", 85.0)])
    with pytest.raises(DiscreteDividendError, match="IF2606") as info:
        engine(w=w, ev=ev).price_contract(IF, "2606", ASOF)
    assert "2026-05-06" in str(info.value) and "600002.SH" in str(info.value)
    assert isinstance(info.value, ValueError)


def test_incomplete_on_missing_close_and_batch_propagates() -> None:
    p = closes([("600001.SH", 10.0)])  # 600000 has no close
    e = engine(p=p)
    with pytest.raises(DiscreteDividendError, match="600000.SH"):
        BatchRunner(e).run({"IF": ["2606"]}, ASOF)


def test_live_monitor_error_row_has_dividend_columns() -> None:
    e = engine(p=closes([("600001.SH", 10.0)]))
    df = LiveMonitor(e, products=["IF"]).run_snapshot(ASOF)
    assert "Error" in df.columns and df["Error"].notna().any()
    err = df[df["Error"].notna()].iloc[0]
    assert "DiscreteDividendError" in err["Error"] or "600000.SH" in err["Error"]
    for c in DIVIDEND_COLUMNS:
        assert c in df.columns and pd.isna(err[c])


# ── AC 9: point in time and query window ────────────────────────────────────


def test_future_announcement_changes_nothing() -> None:
    base = engine().price_contract(IF, "2606", ASOF)
    ev = events(
        [event(), event(ts_code="600001.SH", cash_div=0.5, ann_date=date(2026, 5, 7), ex_date=date(2026, 6, 10))]
    )
    res = engine(ev=ev).price_contract(IF, "2606", ASOF)
    assert res.inputs.q == base.inputs.q and res.FV == base.FV
    assert res.dividends is not None and base.dividends is not None
    assert res.dividends.div_points == base.dividends.div_points and res.dividends.n_lookahead_dropped == 1


def test_event_query_is_constituents_and_wide_end_date_window() -> None:
    stub = StubEvents(
        events(
            [event(end_date=date(2024, 6, 30)), event(ts_code="600001.SH", end_date=date(2025, 12, 31), cash_div=0.0)]
        )
    )
    e = engine(ev=stub)
    res = e.price_contract(IF, "2606", ASOF)
    assert stub.calls == [
        {"ts_codes": ["600000.SH", "600001.SH"], "end_date_from": ASOF - timedelta(days=800), "end_date_to": EXPIRY}
    ]
    assert res.dividends is not None and res.dividends.div_points == pytest.approx(
        POINTS
    )  # prior-year end_date still priced


def test_future_weight_snapshot_leaves_points_unchanged() -> None:
    base = engine().price_contract(IF, "2606", ASOF)
    later = weights([("600000.SH", 40.0), ("600001.SH", 60.0)], trade_date=date(2026, 5, 31))
    res = engine(w=pd.concat([W, later], ignore_index=True)).price_contract(IF, "2606", ASOF)
    assert res.dividends is not None and base.dividends is not None
    assert res.dividends.div_points == base.dividends.div_points == pytest.approx(POINTS)
    assert res.inputs.q == base.inputs.q


def test_name_only_in_future_snapshot_is_not_queried_so_not_incomplete() -> None:
    later = weights([("600000.SH", 10.0), ("600001.SH", 60.0), ("600002.SH", 30.0)], trade_date=date(2026, 5, 31))
    ev = StubEvents(events([event(), event(ts_code="600002.SH", cash_div=0.5)]))
    res = engine(w=pd.concat([W, later], ignore_index=True), ev=ev).price_contract(IF, "2606", ASOF)
    assert ev.calls[0]["ts_codes"] == ["600000.SH", "600001.SH"]
    assert res.dividends is not None and res.dividends.action == "use_q"
    assert res.dividends.div_points == pytest.approx(POINTS)


def test_future_only_close_frame_is_no_closes_and_events_not_fetched() -> None:
    se = StubEvents(EV)
    dy = SpyDy(q=0.01)
    res = engine(
        p=closes([("600000.SH", 20.0), ("600001.SH", 10.0)], trade_date=date(2026, 5, 7)), ev=se, dy=dy
    ).price_contract(IF, "2606", ASOF)
    assert res.dividends is not None and res.dividends.fallback_reason == "no_closes"
    assert se.calls == [] and len(dy.calls) == 1


def test_weight_sum_miss_does_not_fetch_closes() -> None:
    sp = StubCloses(P)
    engine(w=weights([("600000.SH", 10.0), ("600001.SH", 10.0)]), p=sp, dy=SpyDy(q=0.01)).price_contract(
        IF, "2606", ASOF
    )
    assert sp.calls == []


def test_null_ex_date_proposal_still_arrives_as_unscheduled() -> None:
    ev = events([event(ex_ann_date=None, ex_date=None, div_proc="预案")])
    res = engine(ev=ev).price_contract(IF, "2606", ASOF)
    d = res.dividends
    assert d is not None and d.action == "use_q" and d.q_disc == 0.0
    assert d.div_points == 0.0 and d.div_points_unscheduled == pytest.approx(POINTS)


# ── AC 10: predicted / unscheduled stay out of q and dvadj ──────────────────


def test_predicted_and_unscheduled_points_do_not_enter_q_or_dvadj() -> None:
    base = engine().price_contract(IF, "2606", ASOF)
    ev = events(
        [
            event(),
            event(
                ts_code="600001.SH",
                cash_div=0.1,
                status="predicted",
                inclusion_weight=0.5,
                ex_date=date(2026, 6, 5),
                ex_ann_date=None,
            ),
            event(ts_code="600001.SH", end_date=date(2025, 6, 30), cash_div=0.2, ex_ann_date=None, ex_date=None),
        ]
    )
    res = engine(ev=ev).price_contract(IF, "2606", ASOF)
    d, b = res.dividends, base.dividends
    assert d is not None and b is not None
    assert res.inputs.q == base.inputs.q and d.ann_basis_dvadj == b.ann_basis_dvadj == pytest.approx(0.0, abs=1e-12)
    assert d.div_points == pytest.approx(POINTS)
    assert d.div_points_predicted == pytest.approx(S * 0.85 * 0.1 / 10.0 * 0.5)
    assert d.div_points_unscheduled == pytest.approx(S * 0.85 * 0.2 / 10.0)


# ── AC 11: non-positive tenor ───────────────────────────────────────────────


def test_expiry_day_prices_with_zero_q_and_no_fetch() -> None:
    e = engine()
    res = e.price_contract(IF, "2606", EXPIRY)
    assert res.inputs.q == 0.0 and res.FV == pytest.approx(S)
    d = res.dividends
    assert d is not None and d.action == "non_positive_tenor" and d.quality == "non_positive_tenor"
    assert d.q_disc is None and d.ann_basis is None and d.ann_basis_dvadj is None and d.div_points is None
    assert e.index_weights.calls == [] and e.constituent_closes.calls == [] and e.dividend_events.calls == []  # type: ignore[union-attr]


# ── AC 12: q_gap ────────────────────────────────────────────────────────────


def test_q_gap_warning_threshold(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="index_pricing.engine"):
        res = engine(cfg=EngineConfig(cache_dir=None, q_gap_warn=1e-9)).price_contract(IF, "2606", ASOF)
    d = res.dividends
    assert d is not None and d.q_gap == pytest.approx(res.implied_q - res.inputs.q)
    gap_logs = [r for r in caplog.records if "gap" in r.message]
    assert len(gap_logs) == 1 and "IF2606" in gap_logs[0].message and "implied_q" in gap_logs[0].message
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="index_pricing.engine"):
        engine(cfg=EngineConfig(cache_dir=None, q_gap_warn=10.0)).price_contract(IF, "2606", ASOF)
    assert not [r for r in caplog.records if "gap" in r.message]


# ── AC 13: output columns ───────────────────────────────────────────────────


def test_batch_and_live_columns_order_and_rounding() -> None:
    e = engine()
    bdf = BatchRunner(e).run({"IF": ["2606"]}, ASOF)
    assert list(bdf.columns)[-8:] == list(DIVIDEND_COLUMNS)
    assert list(bdf.columns)[:13] == [
        "Date",
        "Product",
        "Contract",
        "Days_To_Expiry",
        "Spot_Close",
        "Fut_Close",
        "r",
        "q",
        "FV",
        "Deviation(%)",
        "Signal",
        "Implied_q",
        "Implied_r",
    ]
    row = bdf.iloc[0]
    assert row["q_disc"] == row["q"] == round(e.price_contract(IF, "2606", ASOF).inputs.q, 6)
    assert row["div_points"] == 20.0 and row["dividend_quality"] == "ok"
    assert row["ann_basis"] == round((F - S) / S * 365 / 44, 6) and row["ann_basis_dvadj"] == 0.0
    ldf = LiveMonitor(e, products=["IF"]).run_snapshot(ASOF)
    assert [c for c in ldf.columns if c in DIVIDEND_COLUMNS] == list(DIVIDEND_COLUMNS)
    assert ldf.iloc[0]["div_points"] == 20.0


def test_non_discrete_mode_has_columns_with_ann_basis_only() -> None:
    e = engine(mode="constituent", dy=SpyDy(q=0.015))
    bdf = BatchRunner(e).run({"IF": ["2606"]}, ASOF)
    row = bdf.iloc[0]
    assert row["ann_basis"] == round((F - S) / S * 365 / 44, 6)
    for c in DIVIDEND_COLUMNS:
        if c != "ann_basis":
            assert row[c] is None
    assert e.price_contract(IF, "2606", ASOF).dividends is None


def test_fallback_row_has_nulls_but_ann_basis() -> None:
    bdf = BatchRunner(engine(ev=events([]), dy=SpyDy(q=0.0123))).run({"IF": ["2606"]}, ASOF)
    row = bdf.iloc[0]
    assert row["q"] == 0.0123 and row["q_disc"] is None and row["dividend_quality"] == "fallback_dv_ttm"
    assert row["ann_basis"] is not None and row["ann_basis_dvadj"] is None


# ── AC 16: memos ────────────────────────────────────────────────────────────


def test_closes_shared_across_products_and_memos_per_key() -> None:
    wmap = {
        "000016.SH": weights([("600000.SH", 50.0), ("600001.SH", 50.0)]),
        "000300.SH": W,
        "000905.SH": weights([("600000.SH", 50.0), ("600001.SH", 50.0)]),
        "000852.SH": weights([("600000.SH", 50.0), ("600001.SH", 50.0)]),
    }
    sw, sp, se = StubWeights(wmap), StubCloses(P), StubEvents(EV)
    e = engine(w=sw, p=sp, ev=se)
    for prod in ("IH", "IF", "IC", "IM"):
        e.price_contract(INDEX_REGISTRY[prod], "2606", ASOF)
        e.price_contract(INDEX_REGISTRY[prod], "2609", ASOF)
    assert sp.calls == [ASOF]
    assert len(sw.calls) == 4 and {c[0] for c in sw.calls} == set(wmap)
    assert len(se.calls) == 8  # per (index, asof, expiry)
    e.price_contract(IF, "2606", ASOF)
    assert sp.calls == [ASOF] and len(sw.calls) == 4 and len(se.calls) == 8


def test_concurrent_pricing_fetches_closes_once() -> None:
    class SlowCloses:
        def __init__(self) -> None:
            self.calls: list[date] = []

        def get_constituent_closes(self, asof: date) -> pd.DataFrame:
            self.calls.append(asof)
            time.sleep(0.2)
            return P

    sp = SlowCloses()
    e = engine()
    e.constituent_closes = sp
    errors: list[BaseException] = []

    def work(prod: str) -> None:
        try:
            e.price_contract(INDEX_REGISTRY[prod], "2606", ASOF)
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    wmap = {k: W for k in ("000016.SH", "000300.SH", "000905.SH", "000852.SH")}
    e.index_weights = StubWeights(wmap)
    threads = [threading.Thread(target=work, args=(prod,)) for prod in ("IH", "IF", "IC", "IM")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and sp.calls == [ASOF]


def test_no_event_provider_label_only_at_the_events_gate(caplog: pytest.LogCaptureFixture) -> None:
    dy = SpyDy(q=0.0123)
    with caplog.at_level(logging.WARNING, logger="index_pricing.engine"):
        res = engine(w=weights([]), ev=None, dy=dy).price_contract(IF, "2606", ASOF)
    assert res.dividends is not None and res.dividends.fallback_reason == "no_weights"
    assert any("no_weights" in r.message for r in caplog.records)
    assert not any("no_event_provider" in r.message for r in caplog.records)
    # With a real event provider, an earlier miss never reaches it.
    se = StubEvents(EV)
    engine(w=weights([]), ev=se, dy=SpyDy(q=0.01)).price_contract(IF, "2606", ASOF)
    engine(p=closes([]), ev=se, dy=SpyDy(q=0.01)).price_contract(IF, "2606", ASOF)
    assert se.calls == []


def test_empty_frame_memoised_but_exception_not() -> None:
    sw = StubWeights(weights([]))
    e = engine(w=sw, dy=SpyDy(q=0.01))
    e.price_contract(IF, "2606", ASOF)
    e.price_contract(IF, "2609", ASOF)
    assert len(sw.calls) == 1
    bad = StubWeights(None, raise_exc=RuntimeError("down"))
    e2 = engine(w=bad, dy=SpyDy(q=0.01))
    for _ in range(2):
        with pytest.raises(RuntimeError):
            e2.price_contract(IF, "2606", ASOF)
    assert len(bad.calls) == 2
