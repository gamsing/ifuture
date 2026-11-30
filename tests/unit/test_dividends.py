from __future__ import annotations

import json
import math
import subprocess
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from index_pricing.analytics import TimeToMaturity
from index_pricing.dividends import SCHEDULE_COLUMNS, ContractDividendYield, contract_dividend_yield

ROOT = Path(__file__).resolve().parents[2]
ASOF = date(2026, 5, 15)
EXPIRY = date(2026, 6, 19)  # 3rd Friday of June 2026
SPOT = 4000.0


def weights(rows: list[dict[str, object]]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def prices(rows: list[dict[str, object]]) -> pd.DataFrame:
    return pd.DataFrame(rows)


def events(rows: list[dict[str, object]]) -> pd.DataFrame:
    return pd.DataFrame(rows)


W = weights([{"ts_code": "A", "weight": 0.05}, {"ts_code": "B", "weight": 0.10}])
P = prices([{"ts_code": "A", "close": 10.0}, {"ts_code": "B", "close": 20.0}])
EV_A = {
    "ts_code": "A",
    "end_date": "20251231",
    "cash_div": 0.4,
    "ann_date": "20260420",
    "ex_ann_date": "20260510",
    "ex_date": "20260601",
}


def run(
    *,
    asof: date | str = ASOF,
    expiry: date | str = EXPIRY,
    spot: float = SPOT,
    rate: float = 0.0,
    w: pd.DataFrame = W,
    p: pd.DataFrame = P,
    ev: pd.DataFrame | None = None,
    weight_unit: str = "fraction",
) -> ContractDividendYield:
    if ev is None:
        ev = events([EV_A])
    return contract_dividend_yield(
        asof=asof,
        expiry=expiry,
        spot=spot,
        rate=rate,
        weights=w,
        prices=p,
        events=ev,
        weight_unit=weight_unit,  # type: ignore[arg-type]
    )


# ── AC 1: pure import ───────────────────────────────────────────────────────


def test_import_does_not_pull_providers_engine_or_vendors() -> None:
    code = r"""
import importlib.util, json, pathlib, sys, types
root = pathlib.Path(sys.argv[1])
pkg = types.ModuleType("index_pricing")
pkg.__path__ = [str(root / "index_pricing")]
sys.modules["index_pricing"] = pkg
spec = importlib.util.spec_from_file_location("index_pricing.dividends", root / "index_pricing" / "dividends.py")
mod = importlib.util.module_from_spec(spec)
sys.modules["index_pricing.dividends"] = mod
spec.loader.exec_module(mod)
forbidden = [m for m in ("tushare", "akshare", "index_pricing.providers", "index_pricing.engine") if m in sys.modules]
present = sorted(m for m in sys.modules if m.startswith("index_pricing."))
print(json.dumps({"forbidden": forbidden, "present": present}))
"""
    out = subprocess.run([sys.executable, "-c", code, str(ROOT)], capture_output=True, text=True, check=True)
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["forbidden"] == []
    assert result["present"] == [
        "index_pricing.analytics",
        "index_pricing.calendars",
        "index_pricing.dividends",
        "index_pricing.models",
    ]


# ── AC 2: result shape, T, no mutation ─────────────────────────────────────


def test_result_fields_and_T_and_inputs_untouched() -> None:
    w, p, ev = W.copy(), P.copy(), events([EV_A])
    w0, p0, ev0 = w.copy(), p.copy(), ev.copy()
    res = run(w=w, p=p, ev=ev)
    assert res.T == TimeToMaturity.compute_T(ASOF, EXPIRY)[1]
    assert res.asof == ASOF and res.expiry == EXPIRY and res.spot == SPOT and res.weight_unit == "fraction"
    for name in (
        "confirmed_points",
        "confirmed_pv",
        "predicted_points",
        "predicted_pv",
        "unscheduled_points",
        "q_eff",
        "quality",
        "n_confirmed",
        "n_predicted",
        "n_unscheduled",
        "n_lookahead_dropped",
        "schedule",
    ):
        assert hasattr(res, name)
    pd.testing.assert_frame_equal(w, w0)
    pd.testing.assert_frame_equal(p, p0)
    pd.testing.assert_frame_equal(ev, ev0)


# ── AC 3: index points ─────────────────────────────────────────────────────


def test_points_formula_percent_and_fraction_agree() -> None:
    frac = run()
    pct = run(w=weights([{"ts_code": "A", "weight": 5}, {"ts_code": "B", "weight": 10}]), weight_unit="percent")
    assert frac.confirmed_points == 8.0
    assert pct.confirmed_points == 8.0


def test_no_renormalisation_and_extra_columns_ignored() -> None:
    only_a = weights([{"ts_code": "A", "weight": 0.05}])
    assert run(w=only_a).confirmed_points == 8.0
    ev = events([{**EV_A, "cash_div_tax": 0.36}])
    p = P.assign(dv_ttm=[99.0, 99.0])
    assert run(ev=ev, p=p).confirmed_points == 8.0


def test_weight_unit_guard_and_schedule_weight_is_fraction() -> None:
    with pytest.raises(ValueError, match="weight_unit"):
        run(weight_unit="pct")
    res = run(w=weights([{"ts_code": "A", "weight": 0.8}]), weight_unit="percent")
    row = res.schedule.iloc[0]
    assert row["weight"] == 0.008
    assert SPOT * row["weight"] * row["cash_div"] / row["close"] == row["index_points"]


# ── AC 4: PV discounting and q_eff ─────────────────────────────────────────


def test_discount_and_fv_identity() -> None:
    res = run(rate=0.02)
    assert res.confirmed_points != res.confirmed_pv
    assert res.q_eff is not None
    lhs = SPOT * math.exp((0.02 - res.q_eff) * res.T)
    rhs = (SPOT - res.confirmed_pv) * math.exp(0.02 * res.T)
    assert lhs == pytest.approx(rhs, rel=1e-12)


def test_zero_rate_pv_equals_points_and_log_form() -> None:
    # weight 0.5, close 10, cash 1.0 -> 200 points = 0.05 of spot exactly
    w = weights([{"ts_code": "A", "weight": 0.5}])
    p = prices([{"ts_code": "A", "close": 10.0}])
    ev = events([{**EV_A, "cash_div": 1.0}])
    res = run(rate=0.0, w=w, p=p, ev=ev)
    assert res.confirmed_pv == res.confirmed_points == 200.0
    assert res.q_eff == -math.log(1 - 0.05) / res.T
    assert res.q_eff != 0.05 / res.T


# ── AC 5: window and event rules ───────────────────────────────────────────


@pytest.mark.parametrize(
    "ex_date, included",
    [("20260619", True), ("20260515", False), ("20260501", False), ("20260620", False), ("20260618", True)],
)
def test_window_is_asof_exclusive_expiry_inclusive(ex_date: str, included: bool) -> None:
    res = run(ev=events([{**EV_A, "ex_date": ex_date, "ex_ann_date": "20260501"}]))
    assert (res.confirmed_points == 8.0) is included
    assert (res.q_eff != 0.0) is included


def test_two_events_same_stock_different_end_date_both_count() -> None:
    ev = events([EV_A, {**EV_A, "end_date": "20260630", "ex_date": "20260610"}])
    assert run(ev=ev).confirmed_points == 16.0


def test_stock_dividend_columns_ignored_and_zero_cash_is_nothing() -> None:
    ev = events([{**EV_A, "stk_div": 0.5, "stk_bo_rate": 0.3}])
    assert run(ev=ev).confirmed_points == 8.0
    res = run(ev=events([{**EV_A, "cash_div": 0.0}]))
    assert res.confirmed_points == 0.0 and res.q_eff == 0.0 and res.quality == "ok"
    assert res.schedule.iloc[0]["bucket"] == "excluded"


# ── AC 6: lookahead and supersession ───────────────────────────────────────


def test_lookahead_row_dropped_before_validation() -> None:
    bad_future = {**EV_A, "ann_date": "20260601", "cash_div": -5, "status": "bogus", "ex_date": "not-a-date"}
    res = run(ev=events([EV_A, bad_future]))
    assert res.n_lookahead_dropped == 1
    assert len(res.schedule) == 1
    assert res.confirmed_points == 8.0


def test_unscheduled_hides_eventual_ex_date() -> None:
    for ex_ann in (None, "20260520"):
        ev = events([{**EV_A, "ex_ann_date": ex_ann}])
        res = run(ev=ev)
        row = res.schedule.iloc[0]
        assert row["bucket"] == "unscheduled" and row["reason"] == "ex_date_not_announced"
        assert row["ex_date"] is None
        assert row["ex_ann_date"] is None  # a future 实施公告日 must not leak either
        assert res.unscheduled_points == 8.0 and res.n_unscheduled == 1
        assert res.confirmed_points == 0.0 and res.q_eff == 0.0 and res.quality == "ok"


def test_supersession_rules() -> None:
    older = {**EV_A, "ann_date": "20260401", "cash_div": 0.2}
    newer = {**EV_A, "ann_date": "20260420", "cash_div": 0.4}
    future = {**EV_A, "ann_date": "20260601", "cash_div": 0.0}
    # eligible latest ann_date wins
    assert run(ev=events([older, newer])).confirmed_points == 8.0
    assert run(ev=events([newer, older])).confirmed_points == 8.0
    # a future revision cannot hide the eligible version
    assert run(ev=events([newer, future])).confirmed_points == 8.0
    # an eligible revision to zero wipes the DPS
    wiped = {**EV_A, "ann_date": "20260501", "cash_div": 0.0}
    res = run(ev=events([newer, wiped]))
    assert res.confirmed_points == 0.0 and len(res.schedule) == 1
    # null end_date rows are never merged
    a = {**EV_A, "end_date": None}
    res = run(ev=events([a, {**a, "ex_date": "20260610"}]))
    assert len(res.schedule) == 2 and res.confirmed_points == 16.0


def test_confirmed_with_published_but_null_ex_date_raises() -> None:
    with pytest.raises(ValueError, match="ex_date"):
        run(ev=events([{**EV_A, "ex_date": None}]))


# ── AC 7: predicted rows ───────────────────────────────────────────────────


def test_predicted_rows_stay_out_of_q_eff_and_scale() -> None:
    pred = {**EV_A, "ts_code": "B", "status": "predicted", "inclusion_weight": 0.5, "ex_ann_date": None}
    with_pred = run(rate=0.02, ev=events([EV_A, pred]))
    without = run(rate=0.02, ev=events([EV_A]))
    assert with_pred.q_eff == without.q_eff
    assert with_pred.confirmed_points == 8.0
    # B: 4000 * 0.10 * 0.4 / 20 = 8 points, times 0.5
    assert with_pred.predicted_points == 4.0
    assert with_pred.predicted_pv == pytest.approx(4.0 * math.exp(-0.02 * 17 / 365))
    assert with_pred.n_predicted == 1
    assert with_pred.schedule.loc[1, "ex_date"] == date(2026, 6, 1)


def test_predicted_validation() -> None:
    pred = {**EV_A, "status": "predicted"}
    with pytest.raises(ValueError, match="inclusion_weight"):
        run(ev=events([{**pred, "inclusion_weight": 0.0}]))
    with pytest.raises(ValueError, match="inclusion_weight"):
        run(ev=events([{**pred, "inclusion_weight": 1.5}]))
    with pytest.raises(ValueError, match="inclusion_weight"):
        run(ev=events([{**EV_A, "inclusion_weight": 0.5}]))
    res = run(ev=events([{**pred, "ex_date": None}]))
    assert res.predicted_points == 0.0 and res.n_predicted == 0


@pytest.mark.parametrize("ex_date", ["20260515", "20260501", "20260620"])
def test_predicted_out_of_window_contributes_nothing(ex_date: str) -> None:
    res = run(rate=0.02, ev=events([{**EV_A, "status": "predicted", "ex_date": ex_date}]))
    assert res.predicted_points == 0.0 and res.predicted_pv == 0.0
    row = res.schedule.iloc[0]
    assert row["bucket"] == "excluded" and row["reason"] == "out_of_window"


# ── AC 8: quality ──────────────────────────────────────────────────────────


def test_empty_events_is_real_zero() -> None:
    res = run(ev=events([]).reindex(columns=["ts_code", "cash_div", "ann_date"]))
    assert res.q_eff == 0.0 and res.quality == "ok"
    assert list(res.schedule.columns) == list(SCHEDULE_COLUMNS) and res.schedule.empty


@pytest.mark.parametrize("close", [0.0, -1.0, float("nan"), float("inf")])
def test_bad_price_on_confirmed_is_incomplete(close: float) -> None:
    p = prices([{"ts_code": "A", "close": close}, {"ts_code": "B", "close": 20.0}])
    ev = events([EV_A, {**EV_A, "ts_code": "B"}])
    res = run(p=p, ev=ev)
    assert res.quality == "incomplete" and res.q_eff is None
    assert res.confirmed_points == 8.0  # B still priced
    assert math.isfinite(res.confirmed_pv)
    assert res.n_confirmed == 2
    assert res.schedule.iloc[0]["reason"] == "missing_price"


def test_missing_weight_on_confirmed_is_incomplete() -> None:
    res = run(w=weights([{"ts_code": "B", "weight": 0.10}]))
    assert res.quality == "incomplete" and res.q_eff is None
    assert res.schedule.iloc[0]["reason"] == "missing_weight"


def test_missing_price_on_predicted_or_unscheduled_keeps_q_eff() -> None:
    p = prices([{"ts_code": "A", "close": 10.0}])
    ev = events(
        [
            EV_A,
            {**EV_A, "ts_code": "B", "status": "predicted"},
            {**EV_A, "ts_code": "B", "end_date": "20260630", "ex_ann_date": None},
        ]
    )
    res = run(p=p, ev=ev)
    assert res.quality == "ok" and res.q_eff is not None and res.q_eff > 0
    assert res.n_predicted == 1 and res.n_unscheduled == 1


def test_zero_tenor_and_pv_exceeding_spot() -> None:
    res = run(expiry=ASOF)
    assert res.quality == "non_positive_tenor" and res.q_eff is None
    huge = events([{**EV_A, "cash_div": 1e6}])
    with pytest.raises(ValueError, match="spot"):
        run(ev=huge)


def test_zero_cash_on_unpriced_name_keeps_quality_ok() -> None:
    ev = events([EV_A, {**EV_A, "ts_code": "Z", "cash_div": 0.0}])
    res = run(ev=ev)
    assert res.quality == "ok" and res.q_eff is not None and res.q_eff > 0


# ── AC 9: cross-sections and validation ────────────────────────────────────


def test_trade_date_cross_section() -> None:
    w = weights(
        [
            {"ts_code": "A", "weight": 0.01, "trade_date": "20260430"},
            {"ts_code": "A", "weight": 0.05, "trade_date": "20260515"},
            {"ts_code": "A", "weight": 0.50, "trade_date": "20260531"},
        ]
    )
    assert run(w=w).confirmed_points == 8.0


def test_name_missing_from_latest_cross_section_is_missing_not_resurrected() -> None:
    w = weights(
        [
            {"ts_code": "A", "weight": 0.05, "trade_date": "20260430"},
            {"ts_code": "B", "weight": 0.10, "trade_date": "20260430"},
            {"ts_code": "B", "weight": 0.10, "trade_date": "20260510"},
        ]
    )
    res = run(w=w)
    assert res.quality == "incomplete" and res.schedule.iloc[0]["reason"] == "missing_weight"


def test_all_rows_after_asof_gives_empty_basket_not_zero() -> None:
    w = weights([{"ts_code": "A", "weight": 0.05, "trade_date": "20260601"}])
    res = run(w=w)
    assert res.quality == "incomplete" and res.q_eff is None


def test_duplicates_mixed_index_and_bad_weights_raise() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        run(w=weights([{"ts_code": "A", "weight": 0.05}, {"ts_code": "A", "weight": 0.05}]))
    with pytest.raises(ValueError, match="index_code"):
        run(w=W.assign(index_code=["000905.SH", "000852.SH"]))
    with pytest.raises(ValueError, match="weight"):
        run(w=weights([{"ts_code": "A", "weight": 5}]), weight_unit="fraction")
    with pytest.raises(ValueError, match="weight"):
        run(w=weights([{"ts_code": "A", "weight": float("nan")}]))


def test_scalar_and_column_validation() -> None:
    with pytest.raises(ValueError, match="cash_div"):
        run(ev=events([{**EV_A, "cash_div": -0.1}]))
    for bad in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="spot"):
            run(spot=bad)
    with pytest.raises(ValueError, match="rate"):
        run(rate=float("nan"))
    with pytest.raises(ValueError, match="status"):
        run(ev=events([{**EV_A, "status": "maybe"}]))
    with pytest.raises(ValueError, match="ex_date"):
        run(ev=events([{**EV_A, "ex_date": "2026/06/01"}]))
    with pytest.raises(ValueError, match="ann_date"):
        run(ev=events([{**EV_A, "ann_date": None}]))


@pytest.mark.parametrize("column", ["ts_code", "cash_div", "ann_date"])
def test_missing_event_column_raises(column: str) -> None:
    with pytest.raises(ValueError, match=column):
        run(ev=events([EV_A]).drop(columns=[column]))


@pytest.mark.parametrize(
    "frame, column", [("weights", "ts_code"), ("weights", "weight"), ("prices", "ts_code"), ("prices", "close")]
)
def test_missing_weight_or_price_column_raises(frame: str, column: str) -> None:
    kwargs = {"w": W.drop(columns=[column])} if frame == "weights" else {"p": P.drop(columns=[column])}
    with pytest.raises(ValueError, match=f"{frame}.{column}"):
        run(**kwargs)  # type: ignore[arg-type]


def test_date_formats_accepted() -> None:
    a = run(
        asof="20260515",
        expiry="2026-06-19",
        ev=events([{**EV_A, "ex_date": date(2026, 6, 1), "ann_date": "2026-04-20"}]),
    )
    b = run()
    assert a.q_eff == b.q_eff and a.T == b.T


# ── AC 10: schedule ────────────────────────────────────────────────────────


def test_schedule_columns_buckets_and_counts() -> None:
    ev = events(
        [
            EV_A,  # confirmed / ok
            {**EV_A, "ts_code": "B", "ex_ann_date": None},  # unscheduled
            {**EV_A, "ts_code": "B", "end_date": "20260630", "status": "predicted"},  # predicted
            {**EV_A, "ts_code": "A", "end_date": "20260630", "ex_date": "20260701"},  # excluded / out_of_window
            {**EV_A, "ts_code": "Z", "end_date": "20260630"},  # confirmed / missing_weight
        ]
    )
    res = run(ev=ev)
    s = res.schedule
    assert list(s.columns) == list(SCHEDULE_COLUMNS)
    assert s["bucket"].tolist() == ["confirmed", "unscheduled", "predicted", "excluded", "confirmed"]
    assert s["reason"].tolist() == ["ok", "ex_date_not_announced", "ok", "out_of_window", "missing_weight"]
    assert res.n_confirmed == 2 and res.n_unscheduled == 1 and res.n_predicted == 1
    assert res.quality == "incomplete"


def test_null_ts_code_raises_everywhere() -> None:
    with pytest.raises(ValueError, match="events.ts_code"):
        run(ev=events([{**EV_A, "ts_code": None}]))
    with pytest.raises(ValueError, match="weights.ts_code"):
        run(w=weights([{"ts_code": None, "weight": 0.05}]))
    with pytest.raises(ValueError, match="prices.ts_code"):
        run(p=prices([{"ts_code": float("nan"), "close": 10.0}]))


# ── step 3: engine-facing pure helpers ──────────────────────────────────────


from index_pricing.dividends import (  # noqa: E402
    annualized_basis,
    asof_constituents,
    dividend_adjusted_annualized_basis,
    dividend_q_gap,
    resolve_discrete_dividend,
)

R_ASOF = date(2026, 5, 6)
R_EXPIRY = date(2026, 6, 19)
R_W = pd.DataFrame([{"ts_code": "600000.SH", "weight": 10.0}, {"ts_code": "600001.SH", "weight": 85.0}])
R_P = pd.DataFrame([{"ts_code": "600000.SH", "close": 20.0}, {"ts_code": "600001.SH", "close": 10.0}])
R_EV = pd.DataFrame(
    [
        {
            "ts_code": "600000.SH",
            "end_date": "20251231",
            "cash_div": 1.0,
            "ann_date": "20260420",
            "ex_ann_date": "20260504",
            "ex_date": "20260601",
            "status": "confirmed",
        }
    ]
)


def resolve(**kw: object) -> object:
    args: dict[str, object] = {
        "asof": R_ASOF,
        "expiry": R_EXPIRY,
        "spot": 4000.0,
        "rate": 0.0,
        "weights": R_W,
        "prices": R_P,
        "events": R_EV,
    }
    args.update(kw)
    return resolve_discrete_dividend(**args)  # type: ignore[arg-type]


def test_resolver_use_q_with_percent_weights_not_renormalised() -> None:
    dec = resolve()
    assert dec.action == "use_q" and dec.fallback_reason is None and dec.days_to_expiry == 44
    assert dec.result is not None and dec.result.confirmed_points == pytest.approx(20.0)
    assert dec.q == pytest.approx(-math.log(1 - 20.0 / 4000.0) / (44 / 365))


def test_resolver_order_tenor_first_reads_nothing() -> None:
    dec = resolve(expiry=R_ASOF, weights="not a frame", prices="x", events="y")
    assert dec.action == "non_positive_tenor" and dec.q == 0.0 and dec.result is None


@pytest.mark.parametrize(
    "kw, reason",
    [
        ({"weights": None}, "no_weights"),
        ({"weights": pd.DataFrame(columns=["ts_code", "weight"])}, "no_weights"),
        ({"weights": R_W.assign(trade_date="20260507")}, "no_weights"),
        ({"weights": R_W.assign(weight=[10.0, 79.99])}, "weight_sum"),
        ({"weights": R_W.assign(weight=[10.0, 100.01])}, "weight_sum"),
        ({"prices": None}, "no_closes"),
        ({"prices": pd.DataFrame(columns=["ts_code", "close"])}, "no_closes"),
        ({"prices": R_P.assign(trade_date="20260507")}, "no_closes"),
        ({"events": None}, "no_events"),
        ({"events": R_EV.iloc[0:0]}, "no_events"),
    ],
)
def test_resolver_fallback_reasons(kw: dict[str, object], reason: str) -> None:
    dec = resolve(**kw)
    assert dec.action == "fallback" and dec.fallback_reason == reason and dec.q is None and dec.result is None


def test_resolver_weight_sum_bounds_inclusive_and_order() -> None:
    assert resolve(weights=R_W.assign(weight=[10.0, 80.0])).action == "use_q"
    assert resolve(weights=R_W.assign(weight=[10.0, 100.0])).action == "use_q"
    # weight_sum beats no_closes; no_weights beats weight_sum
    assert resolve(weights=R_W.assign(weight=[1.0, 1.0]), prices=None).fallback_reason == "weight_sum"
    assert resolve(weights=None, prices=None, events=None).fallback_reason == "no_weights"
    assert resolve(prices=None, events=None).fallback_reason == "no_closes"


def test_resolver_incomplete_and_value_error_propagates() -> None:
    dec = resolve(prices=R_P.iloc[1:2])  # 600000 has no close
    assert dec.action == "incomplete" and dec.q is None and dec.result is not None
    with pytest.raises(ValueError, match="duplicate"):
        resolve(weights=pd.concat([R_W, R_W]))


def test_resolver_real_zero() -> None:
    dec = resolve(events=R_EV.assign(ex_date="20260701"))
    assert dec.action == "use_q" and dec.q == 0.0 and dec.result is not None and dec.result.quality == "ok"


def test_asof_constituents_latest_snapshot_only() -> None:
    w = pd.DataFrame(
        [
            {"ts_code": "A", "weight": 50.0, "trade_date": "20260331"},
            {"ts_code": "B", "weight": 50.0, "trade_date": "20260430"},
            {"ts_code": "C", "weight": 50.0, "trade_date": "20260531"},
        ]
    )
    assert asof_constituents(w, R_ASOF) == ["B"]
    assert asof_constituents(R_W, "20260506") == ["600000.SH", "600001.SH"]


def test_annualized_basis_helpers() -> None:
    assert annualized_basis(4000.0, 3980.0, 44) == pytest.approx((3980 - 4000) / 4000 * 365 / 44)
    assert dividend_adjusted_annualized_basis(4000.0, 3980.0, 44, 20.0) == pytest.approx(0.0, abs=1e-15)
    assert annualized_basis(4000.0, 3980.0, 0) is None and annualized_basis(0.0, 10.0, 10) is None
    assert dividend_adjusted_annualized_basis(4000.0, 3980.0, 0, 20.0) is None
    assert dividend_q_gap(0.01, 0.025) == pytest.approx(0.015) and dividend_q_gap(0.03, 0.025) < 0


def test_unpriced_codes_are_distinct_names() -> None:
    from index_pricing.dividends import unpriced_confirmed_codes

    rows = [{**R_EV.iloc[0].to_dict(), "ts_code": "600000.SH", "end_date": f"2025{m:02d}30"} for m in (3, 6, 9)] + [
        {**R_EV.iloc[0].to_dict(), "ts_code": "600001.SH"}
    ]
    res = contract_dividend_yield(
        asof=R_ASOF,
        expiry=R_EXPIRY,
        spot=4000.0,
        rate=0.0,
        weights=pd.DataFrame(columns=["ts_code", "weight"]).assign(ts_code=["600002.SH"], weight=[100.0]),
        prices=R_P,
        events=pd.DataFrame(rows),
        weight_unit="percent",
    )
    assert res.quality == "incomplete"
    assert unpriced_confirmed_codes(res, limit=1) == ["600000.SH"]
    assert unpriced_confirmed_codes(res) == ["600000.SH", "600001.SH"]
