"""
Contract-horizon dividend points and effective dividend yield.

Pure module: pandas in, dataclass out. No providers, no I/O, no network.

Given one index's as-of weights and cum prices plus point-in-time cash
dividend events, compute the index points that will drop out of the spot
index between ``asof`` and ``expiry`` and the continuous ``q_eff`` that, used
in the unchanged ``FV = S * exp((r - q) * T)``, reproduces discounting those
discrete dividends from each 除息日:

    S * exp((r - q_eff) * T) == (S - PV) * exp(r * T)
    q_eff = -ln(1 - PV / S) / T
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal, Optional

import numpy as np
import pandas as pd

from .analytics import TimeToMaturity

WeightUnit = Literal["fraction", "percent"]
Quality = Literal["ok", "incomplete", "non_positive_tenor"]
Bucket = Literal["confirmed", "predicted", "unscheduled", "excluded"]
Reason = Literal["ok", "out_of_window", "missing_price", "missing_weight", "ex_date_not_announced"]

EVENT_REQUIRED_COLUMNS: tuple[str, ...] = ("ts_code", "cash_div", "ann_date")
WEIGHT_REQUIRED_COLUMNS: tuple[str, ...] = ("ts_code", "weight")
PRICE_REQUIRED_COLUMNS: tuple[str, ...] = ("ts_code", "close")
SCHEDULE_COLUMNS: tuple[str, ...] = (
    "ts_code",
    "end_date",
    "cash_div",
    "ann_date",
    "ex_ann_date",
    "ex_date",
    "bucket",
    "reason",
    "weight",
    "close",
    "index_points",
    "pv_points",
    "inclusion_weight",
)
_STATUSES = ("confirmed", "predicted")
_WEIGHT_UNITS = ("fraction", "percent")


@dataclass(frozen=True)
class ContractDividendYield:
    asof: date
    expiry: date
    spot: float
    rate: float
    T: float
    weight_unit: WeightUnit
    confirmed_points: float
    confirmed_pv: float
    predicted_points: float
    predicted_pv: float
    unscheduled_points: float
    q_eff: Optional[float]
    quality: Quality
    n_confirmed: int
    n_predicted: int
    n_unscheduled: int
    n_lookahead_dropped: int
    schedule: pd.DataFrame


# ── parsing helpers ──────────────────────────────────────────────────────────


def _is_null(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _to_date(value: Any, column: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, pd.Timestamp):
        return date(int(value.year), int(value.month), int(value.day))
    text = str(value).strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"{column}: unparseable date {value!r} (expected date, YYYYMMDD or YYYY-MM-DD)")


def _parse_date_column(df: pd.DataFrame, column: str, *, required: bool) -> list[Optional[date]]:
    if column not in df.columns:
        if required:
            raise ValueError(f"{column}: required column missing")
        return [None] * len(df)
    out: list[Optional[date]] = []
    for value in df[column].tolist():
        if _is_null(value):
            if required:
                raise ValueError(f"{column}: null value not allowed")
            out.append(None)
        else:
            out.append(_to_date(value, column))
    return out


def _require_columns(df: pd.DataFrame, required: tuple[str, ...], frame: str) -> None:
    for column in required:
        if column not in df.columns:
            raise ValueError(f"{frame}.{column}: required column missing")


def _finite_positive(value: float) -> bool:
    return bool(np.isfinite(value)) and value > 0


# ── cross-section snapshots ──────────────────────────────────────────────────


def _snapshot(df: pd.DataFrame, frame: str, required: tuple[str, ...], asof: date) -> pd.DataFrame:
    """One as-of cross-section: drop trade_date > asof, keep only the max remaining date."""
    _require_columns(df, required, frame)
    out = df.copy().reset_index(drop=True)
    if "index_code" in out.columns:
        if out["index_code"].dropna().astype(str).nunique() > 1:
            raise ValueError(f"{frame}.index_code: mixed index codes in one frame")
    if "trade_date" in out.columns:
        dates = _parse_date_column(out, "trade_date", required=True)
        keep = [d is not None and d <= asof for d in dates]
        out = out[keep].reset_index(drop=True)
        kept_dates = [d for d, k in zip(dates, keep) if k and d is not None]
        if kept_dates:
            latest = max(kept_dates)
            out = out[[d == latest for d in kept_dates]].reset_index(drop=True)
    if out["ts_code"].map(_is_null).any():
        raise ValueError(f"{frame}.ts_code: null value not allowed")
    codes = out["ts_code"].astype(str).str.strip()
    if codes.duplicated().any():
        dup = sorted(set(codes[codes.duplicated()].tolist()))
        raise ValueError(f"{frame}.ts_code: duplicate codes in as-of cross-section: {dup}")
    out = out.assign(ts_code=codes)
    return out


def _weight_map(weights: pd.DataFrame, asof: date, weight_unit: WeightUnit) -> dict[str, float]:
    snap = _snapshot(weights, "weights", WEIGHT_REQUIRED_COLUMNS, asof)
    values = pd.to_numeric(snap["weight"], errors="coerce").astype(float)
    if not np.isfinite(values.to_numpy()).all():
        raise ValueError("weights.weight: non-finite or non-numeric weight")
    if weight_unit == "percent":
        values = values / 100.0
    if ((values < 0.0) | (values > 1.0)).any():
        raise ValueError(f"weights.weight: weight outside [0, 1] after '{weight_unit}' conversion")
    return {str(c): float(w) for c, w in zip(snap["ts_code"].tolist(), values.tolist())}


def _price_map(prices: pd.DataFrame, asof: date) -> dict[str, float]:
    snap = _snapshot(prices, "prices", PRICE_REQUIRED_COLUMNS, asof)
    values = pd.to_numeric(snap["close"], errors="coerce").astype(float)
    return {str(c): float(p) for c, p in zip(snap["ts_code"].tolist(), values.tolist())}


# ── events ───────────────────────────────────────────────────────────────────


def _prepare_events(events: pd.DataFrame, asof: date) -> tuple[pd.DataFrame, int]:
    """
    Parse ann_date first and drop lookahead rows before any other validation,
    then validate survivors and apply (ts_code, end_date) supersession.
    Returns (survivors in input order, n_lookahead_dropped).
    """
    _require_columns(events, EVENT_REQUIRED_COLUMNS, "events")
    ev = events.copy().reset_index(drop=True)
    ann = _parse_date_column(ev, "ann_date", required=True)
    keep = [a is not None and a <= asof for a in ann]
    n_lookahead = int(len(keep) - sum(keep))
    ev = ev[keep].reset_index(drop=True)
    ev["_ann"] = [a for a, k in zip(ann, keep) if k]
    if ev.empty:
        return ev, n_lookahead

    if ev["ts_code"].map(_is_null).any():
        raise ValueError("events.ts_code: null value not allowed")
    ev["ts_code"] = ev["ts_code"].astype(str).str.strip()

    cash = pd.to_numeric(ev["cash_div"], errors="coerce").astype(float)
    if not np.isfinite(cash.to_numpy()).all():
        raise ValueError("events.cash_div: non-finite or non-numeric cash dividend")
    if (cash < 0).any():
        raise ValueError("events.cash_div: negative cash dividend")
    ev["_cash"] = cash

    if "status" in ev.columns:
        status = ev["status"].map(lambda v: "confirmed" if _is_null(v) else str(v).strip().lower())
    else:
        status = pd.Series(["confirmed"] * len(ev), index=ev.index, dtype=object)
    bad = sorted(set(status[~status.isin(_STATUSES)].tolist()))
    if bad:
        raise ValueError(f"events.status: unknown status values {bad} (expected one of {list(_STATUSES)})")
    ev["_status"] = status

    if "inclusion_weight" in ev.columns:
        incl = ev["inclusion_weight"].map(lambda v: 1.0 if _is_null(v) else v)
        incl = pd.to_numeric(incl, errors="coerce").astype(float)
    else:
        incl = pd.Series([1.0] * len(ev), index=ev.index, dtype=float)
    if not np.isfinite(incl.to_numpy()).all() or ((incl <= 0.0) | (incl > 1.0)).any():
        raise ValueError("events.inclusion_weight: must lie in (0, 1]")
    if ((ev["_status"] == "confirmed") & (incl != 1.0)).any():
        raise ValueError("events.inclusion_weight: must be 1 for confirmed rows")
    ev["_incl"] = incl

    ev["_end"] = _parse_date_column(ev, "end_date", required=False)
    ev["_ex"] = _parse_date_column(ev, "ex_date", required=False)
    ev["_ex_ann"] = _parse_date_column(ev, "ex_ann_date", required=False)

    # Supersession: among rows with an end_date, latest ann_date per (ts_code, end_date) wins; ties -> last.
    winner: dict[tuple[str, date], int] = {}
    for idx, code, end, a in zip(ev.index.tolist(), ev["ts_code"].tolist(), ev["_end"].tolist(), ev["_ann"].tolist()):
        if end is None:
            continue
        key = (str(code), end)
        prev = winner.get(key)
        if prev is None or a >= ev.at[prev, "_ann"]:
            winner[key] = idx
    kept_idx = {idx for idx, end in zip(ev.index.tolist(), ev["_end"].tolist()) if end is None}
    kept_idx.update(winner.values())
    ev = ev.loc[sorted(kept_idx)].reset_index(drop=True)
    return ev, n_lookahead


# ── main entry point ─────────────────────────────────────────────────────────


def contract_dividend_yield(
    *,
    asof: date | str,
    expiry: date | str,
    spot: float,
    rate: float,
    weights: pd.DataFrame,
    prices: pd.DataFrame,
    events: pd.DataFrame,
    weight_unit: WeightUnit,
) -> ContractDividendYield:
    """
    Index dividend points inside (asof, expiry] and the matching continuous q_eff.

    Only *confirmed* dividends (ann_date <= asof and 除息日 published via
    ex_ann_date <= asof) enter q_eff. Predicted and unscheduled points are
    reported separately for display. A zero q_eff with quality "ok" is a real
    zero; "incomplete" means a confirmed in-window dividend could not be priced.
    """
    if weight_unit not in _WEIGHT_UNITS:
        raise ValueError(f"weight_unit: expected one of {list(_WEIGHT_UNITS)}, got {weight_unit!r}")
    spot_f = float(spot)
    if not _finite_positive(spot_f):
        raise ValueError("spot: must be finite and > 0")
    rate_f = float(rate)
    if not np.isfinite(rate_f):
        raise ValueError("rate: must be finite")
    asof_d = _to_date(asof, "asof")
    expiry_d = _to_date(expiry, "expiry")
    _, T = TimeToMaturity.compute_T(asof_d, expiry_d)

    weight_map = _weight_map(weights, asof_d, weight_unit)
    price_map = _price_map(prices, asof_d)
    ev, n_lookahead = _prepare_events(events, asof_d)

    rows: list[dict[str, Any]] = []
    # itertuples renames underscore-prefixed fields, so iterate as dicts.
    for r in ev.to_dict("records"):
        code = str(r["ts_code"])
        cash = float(r["_cash"])
        status = str(r["_status"])
        incl = float(r["_incl"])
        ex: Optional[date] = r["_ex"]
        ex_ann: Optional[date] = r["_ex_ann"]
        bucket: str
        reason: str
        ex_out: Optional[date] = ex

        if cash == 0.0:
            bucket, reason = "excluded", "ok"
        elif status == "predicted":
            if ex is None:
                bucket, reason = "excluded", "ex_date_not_announced"
            elif not (asof_d < ex <= expiry_d):
                bucket, reason = "excluded", "out_of_window"
            else:
                bucket, reason = "predicted", "ok"
        else:  # confirmed
            if ex_ann is None or ex_ann > asof_d:
                # Neither the 除息日 nor a future 实施公告日 may leave the function.
                bucket, reason, ex_out, ex_ann = "unscheduled", "ex_date_not_announced", None, None
            elif ex is None:
                raise ValueError(f"events.ex_date: null for confirmed row with published ex_ann_date (ts_code={code})")
            elif not (asof_d < ex <= expiry_d):
                bucket, reason = "excluded", "out_of_window"
            else:
                bucket, reason = "confirmed", "ok"

        weight = math.nan
        close = math.nan
        index_points = 0.0 if bucket == "excluded" else math.nan
        pv_points = 0.0 if bucket == "excluded" else math.nan

        if bucket != "excluded":
            w = weight_map.get(code)
            p = price_map.get(code)
            if w is None:
                reason = "missing_weight"
            elif p is None or not _finite_positive(p):
                reason = "missing_price"
                weight = w
            else:
                weight, close = w, p
                index_points = spot_f * w * cash / p
                if bucket == "predicted":
                    index_points *= incl
                if bucket == "unscheduled" or ex_out is None:
                    pv_points = math.nan
                else:
                    pv_points = index_points * math.exp(-rate_f * (ex_out - asof_d).days / 365.0)

        rows.append(
            {
                "ts_code": code,
                "end_date": r["_end"],
                "cash_div": cash,
                "ann_date": r["_ann"],
                "ex_ann_date": ex_ann,
                "ex_date": ex_out,
                "bucket": bucket,
                "reason": reason,
                "weight": weight,
                "close": close,
                "index_points": index_points,
                "pv_points": pv_points,
                "inclusion_weight": incl,
            }
        )

    schedule = pd.DataFrame(rows, columns=list(SCHEDULE_COLUMNS))

    def _sum(bucket: str, column: str) -> float:
        # Rows that could not be priced carry NaN and are skipped; unscheduled rows
        # keep reason "ex_date_not_announced" yet still carry points.
        if schedule.empty:
            return 0.0
        mask = schedule["bucket"] == bucket
        return float(schedule.loc[mask, column].astype(float).dropna().sum())

    def _count(bucket: str) -> int:
        return 0 if schedule.empty else int((schedule["bucket"] == bucket).sum())

    confirmed_points = _sum("confirmed", "index_points")
    confirmed_pv = _sum("confirmed", "pv_points")
    predicted_points = _sum("predicted", "index_points")
    predicted_pv = _sum("predicted", "pv_points")
    unscheduled_points = _sum("unscheduled", "index_points")

    incomplete = (
        not schedule.empty
        and bool(((schedule["bucket"] == "confirmed") & (schedule["reason"] != "ok")).any())
    )

    quality: Quality
    q_eff: Optional[float]
    if T <= 0.0:
        quality, q_eff = "non_positive_tenor", None
    elif confirmed_pv >= spot_f:
        raise ValueError("confirmed_pv >= spot: present value of confirmed dividends exceeds spot")
    elif incomplete:
        quality, q_eff = "incomplete", None
    else:
        quality = "ok"
        q_eff = -math.log(1.0 - confirmed_pv / spot_f) / T

    return ContractDividendYield(
        asof=asof_d,
        expiry=expiry_d,
        spot=spot_f,
        rate=rate_f,
        T=float(T),
        weight_unit=weight_unit,
        confirmed_points=confirmed_points,
        confirmed_pv=confirmed_pv,
        predicted_points=predicted_points,
        predicted_pv=predicted_pv,
        unscheduled_points=unscheduled_points,
        q_eff=q_eff,
        quality=quality,
        n_confirmed=_count("confirmed"),
        n_predicted=_count("predicted"),
        n_unscheduled=_count("unscheduled"),
        n_lookahead_dropped=n_lookahead,
        schedule=schedule,
    )
