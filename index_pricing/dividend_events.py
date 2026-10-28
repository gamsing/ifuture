"""
Dividend event data layer: vendor normalizers, providers and the sync helper.

Every provider returns a frame with ``EVENT_COLUMNS`` that is a valid ``events``
argument to ``index_pricing.dividends.contract_dividend_yield`` without renaming.
This module never imports ``tushare``, ``akshare``, ``.providers``, ``.engine``
or ``.dividends``; ``akshare`` is imported lazily inside the AKShare fetcher.
"""

from __future__ import annotations

import logging
import math
import numbers
import re
from collections.abc import Sequence
from datetime import date
from typing import Any, Protocol

import pandas as pd

from .interfaces import DividendEventProvider
from .local_store import (
    DIVIDEND_EVENT_COLUMNS,
    LocalMarketStore,
    is_null,
    parse_ymd,
    validate_source,
    ymd_to_date,
)

logger = logging.getLogger(__name__)

EVENT_COLUMNS: tuple[str, ...] = DIVIDEND_EVENT_COLUMNS
SOURCE_TUSHARE = "tushare"
SOURCE_AKSHARE = "akshare"

TUSHARE_RAW_COLUMNS: tuple[str, ...] = (
    "ts_code",
    "end_date",
    "ann_date",
    "div_proc",
    "cash_div",
    "ex_date",
    "imp_ann_date",
)
AKSHARE_CASH_COLUMN = "现金分红-现金分红比例"
AKSHARE_COMMON_COLUMNS: tuple[str, ...] = (AKSHARE_CASH_COLUMN, "预案公告日", "除权除息日", "方案进度", "最新公告日期")
AKSHARE_FHPS_CODE_COLUMN = "代码"
AKSHARE_DETAIL_PERIOD_COLUMN = "报告期"

# Progress-label classes, kept disjoint per vendor. Labels outside a vendor's sets are skipped,
# never defaulted. Only Tushare's exact "实施" may publish imp_ann_date as ex_ann_date; an Eastmoney
# stage name on a Tushare frame must not do that, because ex_ann_date is what moves q_eff.
TUSHARE_PROC_IMPLEMENTED: frozenset[str] = frozenset({"实施"})
TUSHARE_PROC_PROPOSED: frozenset[str] = frozenset({"预案", "股东大会预案", "股东大会通过"})
TUSHARE_PROC_TERMINAL: frozenset[str] = frozenset({"不分配", "未通过", "停止实施"})
AKSHARE_PROC_IMPLEMENTED: frozenset[str] = frozenset({"实施", "实施分配", "实施方案"})
AKSHARE_PROC_PROPOSED: frozenset[str] = frozenset({"预案", "董事会预案", "股东大会预案", "股东大会通过", "决案"})
AKSHARE_PROC_TERMINAL: frozenset[str] = frozenset({"不分配", "未通过", "停止实施"})
QUARTER_ENDS: tuple[str, ...] = ("0331", "0630", "0930", "1231")
_SAMPLE = 10
_FLOAT_CODE_RE = re.compile(r"^\d{1,6}\.0+$")


class _DividendSource(Protocol):
    def dividend(self, **kwargs: Any) -> pd.DataFrame: ...


# ── helpers ──────────────────────────────────────────────────────────────────


def _empty_events() -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype=object) for c in EVENT_COLUMNS})


def _finish(rows: list[dict[str, Any]]) -> pd.DataFrame:
    """Stamp status / inclusion_weight, convert dates to datetime.date, order columns."""
    if not rows:
        return _empty_events()
    df = pd.DataFrame(rows)
    df["status"] = "confirmed"
    df["inclusion_weight"] = 1.0
    for col in ("end_date", "ann_date", "ex_ann_date", "ex_date", "latest_ann_date"):
        df[col] = [ymd_to_date(v) for v in df[col].tolist()]
    extra = [c for c in df.columns if c not in EVENT_COLUMNS]
    return df[[*EVENT_COLUMNS, *extra]].reset_index(drop=True)


def _require(df: pd.DataFrame, columns: Sequence[str], frame: str) -> None:
    for column in columns:
        if column not in df.columns:
            raise ValueError(f"{frame}.{column}: required column missing")


def _cash(value: Any, column: str) -> float | None:
    if is_null(value):
        return None
    try:
        cash = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{column}: non-numeric value {value!r}") from exc
    if cash != cash:  # NaN after float()
        return None
    return cash


def _log_skips(frame: str, skipped: dict[str, list[str]], unknown_labels: set[str]) -> None:
    if unknown_labels:
        sample = sorted(skipped.get("unknown_proc", []))[:_SAMPLE]
        logger.warning(
            "%s: skipped rows with unknown progress labels %s (sample ts_codes: %s)",
            frame,
            sorted(unknown_labels),
            sample,
        )
    total = sum(len(v) for v in skipped.values())
    if total:
        logger.info("%s: skipped %d rows: %s", frame, total, {k: len(v) for k, v in skipped.items() if v})


def to_ts_code(code: object) -> str | None:
    """Eastmoney 6-digit code (possibly an int) -> ######.SH/SZ/BJ; None when it cannot be mapped."""
    if is_null(code):
        return None
    if isinstance(code, bool):
        return None
    if isinstance(code, numbers.Integral):  # int, numpy integers
        text = f"{int(code):06d}"
    elif isinstance(code, numbers.Real):  # float / numpy floats: a float64 column once one cell is missing
        value = float(code)
        if not math.isfinite(value) or value != int(value) or value < 0:
            return None
        text = f"{int(value):06d}"
    else:
        text = str(code).strip()
        if _FLOAT_CODE_RE.match(text):  # "1.0" from a float column rendered as text
            text = text.split(".", 1)[0]
    upper = text.upper()
    if len(upper) == 9 and upper[6] == "." and upper[:6].isdigit() and upper[7:] in ("SH", "SZ", "BJ"):
        return upper
    if text.isdigit() and len(text) <= 6:
        text = text.zfill(6)
    if len(text) != 6 or not text.isdigit():
        return None
    head = text[0]
    if head in "69":
        return f"{text}.SH"
    if head in "023":
        return f"{text}.SZ"
    if head in "48":
        return f"{text}.BJ"
    return None


def _map_ts_code(code: object) -> str:
    mapped = to_ts_code(code)
    if mapped is None:
        raise ValueError(f"ts_codes: cannot map {code!r} to ######.SH/SZ/BJ")
    return mapped


def _filter_end_date(df: pd.DataFrame, end_date_from: date | None, end_date_to: date | None) -> pd.DataFrame:
    if df.empty or (end_date_from is None and end_date_to is None):
        return df
    ends = df["end_date"].tolist()
    keep = [
        e is not None and (end_date_from is None or e >= end_date_from) and (end_date_to is None or e <= end_date_to)
        for e in ends
    ]
    return df[keep].reset_index(drop=True)


# ── Tushare ──────────────────────────────────────────────────────────────────


def normalize_tushare_dividends(raw: pd.DataFrame) -> pd.DataFrame:
    """Pure mapping of ``pro.dividend`` rows to EVENT_COLUMNS. See AC 8 of the step-2 needs."""
    _require(raw, TUSHARE_RAW_COLUMNS, "tushare.dividend")
    rows: list[dict[str, Any]] = []
    skipped: dict[str, list[str]] = {"blank_proc": [], "unknown_proc": [], "missing_date": [], "null_cash": []}
    unknown: set[str] = set()
    degraded: list[str] = []
    for r in raw.to_dict("records"):
        code = "" if is_null(r["ts_code"]) else str(r["ts_code"]).strip()
        proc = "" if is_null(r["div_proc"]) else str(r["div_proc"]).strip()
        if not proc:
            skipped["blank_proc"].append(code)
            continue
        if (
            proc not in TUSHARE_PROC_IMPLEMENTED
            and proc not in TUSHARE_PROC_PROPOSED
            and proc not in TUSHARE_PROC_TERMINAL
        ):
            skipped["unknown_proc"].append(code)
            unknown.add(proc)
            continue
        end = parse_ymd(r["end_date"], "tushare.dividend.end_date", required=False)
        ann = parse_ymd(r["ann_date"], "tushare.dividend.ann_date", required=False)
        if end is None or ann is None:
            skipped["missing_date"].append(code)
            continue
        ex = parse_ymd(r["ex_date"], "tushare.dividend.ex_date", required=False)
        imp = parse_ymd(r["imp_ann_date"], "tushare.dividend.imp_ann_date", required=False)
        cash = _cash(r["cash_div"], "tushare.dividend.cash_div")
        ex_ann: str | None = None
        if proc in TUSHARE_PROC_TERMINAL:
            cash = 0.0
            ex = None
        else:
            if cash is None:
                skipped["null_cash"].append(code)
                continue
            if proc in TUSHARE_PROC_IMPLEMENTED:
                if imp is not None and ex is not None and imp >= ann:
                    ex_ann = imp
                else:
                    degraded.append(code)
        rows.append(
            {
                "ts_code": code,
                "end_date": end,
                "cash_div": cash,
                "ann_date": ann,
                "ex_ann_date": ex_ann,
                "ex_date": ex,
                "div_proc": proc,
                "source": SOURCE_TUSHARE,
                "latest_ann_date": None,
            }
        )
    if degraded:
        logger.warning(
            "tushare.dividend: %d 实施 rows without a usable imp_ann_date/ex_date pair; "
            "stored with null ex_ann_date (sample: %s)",
            len(degraded),
            degraded[:_SAMPLE],
        )
    _log_skips("tushare.dividend", skipped, unknown)
    return _finish(rows)


class TushareDividendEventProvider(DividendEventProvider):
    """One ``dividend(ts_code=...)`` call per constituent, normalized and filtered locally."""

    def __init__(self, source: _DividendSource) -> None:
        self._source = source

    def get_dividend_events(
        self,
        *,
        ts_codes: Sequence[str] | None = None,
        end_date_from: date | None = None,
        end_date_to: date | None = None,
    ) -> pd.DataFrame:
        if not ts_codes:
            raise ValueError("ts_codes: at least one code is required (no market-wide dividend scan)")
        frames = [self._source.dividend(ts_code=str(code)) for code in ts_codes]
        raw = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=list(TUSHARE_RAW_COLUMNS))
        return _filter_end_date(normalize_tushare_dividends(raw), end_date_from, end_date_to)

    def get_dividend_events_by_ann_date(self, ann_date: date | str) -> pd.DataFrame:
        """Daily increment: every announcement published on one day."""
        ymd = parse_ymd(ann_date, "ann_date", required=True)
        return normalize_tushare_dividends(self._source.dividend(ann_date=ymd))


# ── AKShare ──────────────────────────────────────────────────────────────────


def _normalize_akshare(raw: pd.DataFrame, *, frame: str, code_of: Any, end_date_of: Any) -> pd.DataFrame:
    _require(raw, AKSHARE_COMMON_COLUMNS, frame)
    rows: list[dict[str, Any]] = []
    skipped: dict[str, list[str]] = {"bad_code": [], "unknown_proc": [], "missing_date": [], "blank_cash": []}
    unknown: set[str] = set()
    for r in raw.to_dict("records"):
        code = to_ts_code(code_of(r))
        if code is None:
            skipped["bad_code"].append(str(code_of(r)))
            continue
        proc = "" if is_null(r["方案进度"]) else str(r["方案进度"]).strip()
        if (
            proc not in AKSHARE_PROC_IMPLEMENTED
            and proc not in AKSHARE_PROC_PROPOSED
            and proc not in AKSHARE_PROC_TERMINAL
        ):
            skipped["unknown_proc"].append(code)
            unknown.add(proc)
            continue
        end = parse_ymd(end_date_of(r), f"{frame}.end_date", required=False)
        latest = parse_ymd(r["最新公告日期"], f"{frame}.最新公告日期", required=False)
        ann = parse_ymd(r["预案公告日"], f"{frame}.预案公告日", required=False) or latest
        if end is None or ann is None:
            skipped["missing_date"].append(code)
            continue
        cash = _cash(r[AKSHARE_CASH_COLUMN], f"{frame}.{AKSHARE_CASH_COLUMN}")
        ex = parse_ymd(r["除权除息日"], f"{frame}.除权除息日", required=False)
        if proc in AKSHARE_PROC_TERMINAL:
            cash = 0.0
            ex = None
        else:
            if cash is None:
                skipped["blank_cash"].append(code)
                continue
            cash = cash / 10.0  # Eastmoney publishes 每10股派X元
        rows.append(
            {
                "ts_code": code,
                "end_date": end,
                "cash_div": cash,
                "ann_date": ann,
                "ex_ann_date": None,  # AKShare has no 实施公告日; 最新公告日期 is not one.
                "ex_date": ex,
                "div_proc": proc,
                "source": SOURCE_AKSHARE,
                "latest_ann_date": latest,
            }
        )
    _log_skips(frame, skipped, unknown)
    return _finish(rows)


def normalize_akshare_fhps(raw: pd.DataFrame, *, end_date: date | str) -> pd.DataFrame:
    """``ak.stock_fhps_em(date=...)`` rows; ``end_date`` is the report period the caller requested."""
    _require(raw, (AKSHARE_FHPS_CODE_COLUMN,), "akshare.stock_fhps_em")
    period = parse_ymd(end_date, "end_date", required=True)
    return _normalize_akshare(
        raw,
        frame="akshare.stock_fhps_em",
        code_of=lambda r: r[AKSHARE_FHPS_CODE_COLUMN],
        end_date_of=lambda r: period,
    )


def normalize_akshare_fhps_detail(raw: pd.DataFrame, *, ts_code: str) -> pd.DataFrame:
    """``ak.stock_fhps_detail_em(symbol=...)`` rows for one stock; ``end_date`` is 报告期."""
    _require(raw, (AKSHARE_DETAIL_PERIOD_COLUMN,), "akshare.stock_fhps_detail_em")
    code = to_ts_code(ts_code)
    if code is None:
        raise ValueError(f"ts_code: cannot map {ts_code!r} to ######.SH/SZ/BJ")
    return _normalize_akshare(
        raw,
        frame="akshare.stock_fhps_detail_em",
        code_of=lambda r: code,
        end_date_of=lambda r: r[AKSHARE_DETAIL_PERIOD_COLUMN],
    )


def quarter_ends_between(start: date, end: date) -> list[str]:
    """YYYYMMDD quarter-end report periods with start <= d <= end (inclusive)."""
    out: list[str] = []
    for year in range(start.year, end.year + 1):
        for mmdd in QUARTER_ENDS:
            d = date(year, int(mmdd[:2]), int(mmdd[2:]))
            if start <= d <= end:
                out.append(d.strftime("%Y%m%d"))
    return out


class AkshareDividendEventProvider(DividendEventProvider):
    """Free path. No token, no disk cache. ``akshare`` is imported only when fetching."""

    @staticmethod
    def _fetch_fhps(period: str) -> pd.DataFrame:
        import akshare as ak  # lazy: keep import of this module vendor-free

        df = ak.stock_fhps_em(date=period)
        if df is None:
            raise ValueError(f"akshare.stock_fhps_em({period}): vendor returned None")
        return df

    @staticmethod
    def _fetch_detail(symbol: str) -> pd.DataFrame:
        import akshare as ak  # lazy: keep import of this module vendor-free

        df = ak.stock_fhps_detail_em(symbol=symbol)
        if df is None:
            raise ValueError(f"akshare.stock_fhps_detail_em({symbol}): vendor returned None")
        return df

    def get_dividend_events(
        self,
        *,
        ts_codes: Sequence[str] | None = None,
        end_date_from: date | None = None,
        end_date_to: date | None = None,
    ) -> pd.DataFrame:
        has_range = end_date_from is not None or end_date_to is not None
        if not has_range and not ts_codes:
            raise ValueError("akshare: pass ts_codes and/or an end_date range (no market-wide default)")
        if has_range:
            if end_date_from is None or end_date_to is None:
                raise ValueError("akshare: end_date_from and end_date_to must both be set")
            if end_date_from > end_date_to:
                raise ValueError("akshare: end_date_from is after end_date_to")
            periods = quarter_ends_between(end_date_from, end_date_to)
            if not periods and end_date_from == end_date_to:
                periods = [end_date_from.strftime("%Y%m%d")]
            frames = [normalize_akshare_fhps(self._fetch_fhps(p), end_date=p) for p in periods]
            df = pd.concat(frames, ignore_index=True) if frames else _empty_events()
            if ts_codes:
                wanted = {_map_ts_code(c) for c in ts_codes}
                df = df[df["ts_code"].isin(wanted)].reset_index(drop=True)
            return df
        assert ts_codes is not None
        frames = []
        for code in ts_codes:
            mapped = _map_ts_code(code)
            frames.append(normalize_akshare_fhps_detail(self._fetch_detail(mapped[:6]), ts_code=mapped))
        df = pd.concat(frames, ignore_index=True) if frames else _empty_events()
        return df.reset_index(drop=True)


# ── local store ──────────────────────────────────────────────────────────────


class LocalDividendEventProvider(DividendEventProvider):
    def __init__(self, store: LocalMarketStore, *, source: str) -> None:
        self._store = store
        self._source = validate_source(source)

    def get_dividend_events(
        self,
        *,
        ts_codes: Sequence[str] | None = None,
        end_date_from: date | None = None,
        end_date_to: date | None = None,
    ) -> pd.DataFrame:
        return self._store.query_dividend_events(
            source=self._source, ts_codes=ts_codes, end_date_from=end_date_from, end_date_to=end_date_to
        )


def sync_dividend_events(
    provider: DividendEventProvider,
    store: LocalMarketStore,
    *,
    source: str,
    ts_codes: Sequence[str] | None = None,
    end_date_from: date | None = None,
    end_date_to: date | None = None,
) -> int:
    """Fetch once (outside the store lock), upsert once. A fetch error leaves the store unchanged."""
    source = validate_source(source)
    frame = provider.get_dividend_events(ts_codes=ts_codes, end_date_from=end_date_from, end_date_to=end_date_to)
    return store.upsert_dividend_events(frame, source=source)
