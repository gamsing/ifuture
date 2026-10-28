from __future__ import annotations

import math
import re
import sqlite3
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.interpolate import interp1d

from .interfaces import DividendYieldProvider, RateProvider
from .models import IndexSpec

SHIBOR_NODE_COLS = ["on", "1w", "2w", "1m", "3m", "6m", "9m", "1y"]
SHIBOR_NODES = np.array([1, 7, 14, 30, 90, 180, 270, 360], dtype=float)


def _ymd(d: date | str) -> str:
    if isinstance(d, str):
        return d
    return d.strftime("%Y%m%d")


# Per-stock cash dividend events (one row per vendor announcement).
# TODO(maintainer): CLAUDE.md §4.3 sketches dividend_calendar keyed by
# (ex_date, ts_code, index_code) with weight_in_index; that shape freezes a
# stale weight onto a shared event. This table keys on the announcement and
# leaves weights to the as-of cross-section (see .grok-proxy/runs/20261028-221704).
DIVIDEND_EVENT_COLUMNS: tuple[str, ...] = (
    "ts_code",
    "end_date",
    "cash_div",
    "ann_date",
    "ex_ann_date",
    "ex_date",
    "status",
    "inclusion_weight",
    "div_proc",
    "source",
    "latest_ann_date",
)
DIVIDEND_EVENT_REQUIRED: tuple[str, ...] = ("ts_code", "end_date", "ann_date", "cash_div", "div_proc", "status")
DIVIDEND_STATUSES: tuple[str, ...] = ("confirmed", "predicted")
_TS_CODE_RE = re.compile(r"^\d{6}\.(SH|SZ|BJ)$")
_IN_CHUNK = 500


def is_null(value: Any) -> bool:
    """True for None, NaN, NaT and empty / dash-only strings."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() in ("", "--", "—", "-", "nan", "NaN", "None", "NaT")
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def parse_ymd(value: Any, column: str, *, required: bool) -> str | None:
    """Parse date / datetime / Timestamp / YYYYMMDD / YYYY-MM-DD into YYYYMMDD text; null -> None."""
    if is_null(value):
        if required:
            raise ValueError(f"{column}: null value not allowed")
        return None
    if isinstance(value, pd.Timestamp):
        return f"{int(value.year):04d}{int(value.month):02d}{int(value.day):02d}"
    if isinstance(value, datetime):
        return value.date().strftime("%Y%m%d")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    text = str(value).strip()
    for fmt in ("%Y%m%d", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y%m%d")
        except ValueError:
            continue
    raise ValueError(f"{column}: unparseable date {value!r} (expected date, YYYYMMDD or YYYY-MM-DD)")


def ymd_to_date(value: Any) -> date | None:
    if value is None:
        return None
    return datetime.strptime(str(value), "%Y%m%d").date()


def validate_source(source: Any) -> str:
    if not isinstance(source, str) or not source or source.split() != [source]:
        raise ValueError(f"source: expected a non-empty token without whitespace, got {source!r}")
    return source


def _empty_dividend_events() -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype=object) for c in DIVIDEND_EVENT_COLUMNS})


@dataclass(frozen=True)
class LocalStoreConfig:
    db_path: Path = Path(".index_pricing_local/market_cache.db")


class LocalMarketStore:
    def __init__(self, cfg: LocalStoreConfig | None = None) -> None:
        self.cfg = cfg or LocalStoreConfig()
        self.cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.cfg.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS daily_factors (
                    trade_date TEXT NOT NULL,
                    product TEXT NOT NULL,
                    q REAL NOT NULL,
                    sh_on REAL,
                    sh_1w REAL,
                    sh_2w REAL,
                    sh_1m REAL,
                    sh_3m REAL,
                    sh_6m REAL,
                    sh_9m REAL,
                    sh_1y REAL,
                    source TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (trade_date, product)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS minute_quotes (
                    ts_minute TEXT NOT NULL,
                    asof_date TEXT NOT NULL,
                    product TEXT NOT NULL,
                    contract TEXT NOT NULL,
                    spot_code TEXT NOT NULL,
                    fut_code TEXT NOT NULL,
                    spot REAL,
                    futures REAL,
                    basis REAL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (ts_minute, product, contract)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS dividend_calendar (
                    ts_code TEXT NOT NULL,
                    end_date TEXT NOT NULL,
                    ann_date TEXT NOT NULL,
                    ex_ann_date TEXT,
                    ex_date TEXT,
                    latest_ann_date TEXT,
                    cash_div REAL NOT NULL,
                    div_proc TEXT NOT NULL,
                    status TEXT NOT NULL,
                    source TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (ts_code, end_date, ann_date, source)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_daily_factors_prod_date ON daily_factors(product, trade_date)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_minute_quotes_date ON minute_quotes(asof_date, product)")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_dividend_calendar_code_end ON dividend_calendar(ts_code, end_date)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_dividend_calendar_ann ON dividend_calendar(ann_date)")

    def upsert_daily_factor(
        self,
        trade_date: str,
        product: str,
        q: float,
        shibor_nodes: dict[str, float],
        source: str = "daily_refresh",
    ) -> None:
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_factors (
                    trade_date, product, q,
                    sh_on, sh_1w, sh_2w, sh_1m, sh_3m, sh_6m, sh_9m, sh_1y,
                    source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_date, product) DO UPDATE SET
                    q=excluded.q,
                    sh_on=excluded.sh_on,
                    sh_1w=excluded.sh_1w,
                    sh_2w=excluded.sh_2w,
                    sh_1m=excluded.sh_1m,
                    sh_3m=excluded.sh_3m,
                    sh_6m=excluded.sh_6m,
                    sh_9m=excluded.sh_9m,
                    sh_1y=excluded.sh_1y,
                    source=excluded.source,
                    updated_at=excluded.updated_at
                """,
                (
                    trade_date,
                    product,
                    float(q),
                    float(shibor_nodes.get("on", 0.0)),
                    float(shibor_nodes.get("1w", 0.0)),
                    float(shibor_nodes.get("2w", 0.0)),
                    float(shibor_nodes.get("1m", 0.0)),
                    float(shibor_nodes.get("3m", 0.0)),
                    float(shibor_nodes.get("6m", 0.0)),
                    float(shibor_nodes.get("9m", 0.0)),
                    float(shibor_nodes.get("1y", 0.0)),
                    source,
                    now,
                ),
            )

    def has_daily_factor(self, trade_date: str, product: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM daily_factors WHERE trade_date=? AND product=? LIMIT 1",
                (trade_date, product),
            ).fetchone()
        return row is not None

    def get_latest_daily_factor(self, asof: date, product: str) -> sqlite3.Row | None:
        asof_s = _ymd(asof)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM daily_factors
                WHERE product=? AND trade_date<=?
                ORDER BY trade_date DESC
                LIMIT 1
                """,
                (product, asof_s),
            ).fetchone()
        return row

    def get_latest_shibor_row(self, asof: date) -> sqlite3.Row | None:
        asof_s = _ymd(asof)
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM daily_factors
                WHERE trade_date<=?
                ORDER BY trade_date DESC
                LIMIT 1
                """,
                (asof_s,),
            ).fetchone()
        return row

    def upsert_minute_quotes(self, asof_date: date, rows: list[dict]) -> None:
        if not rows:
            return
        ts_minute = datetime.now().strftime("%Y-%m-%d %H:%M:00")
        asof_s = _ymd(asof_date)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        payload = []
        for row in rows:
            product = str(row["Product"])
            contract = str(row["Contract"])
            spot = row.get("Spot")
            fut = row.get("Futures")
            if spot is None or fut is None:
                continue
            spot_code = row.get("SpotCode", "")
            fut_code = row.get("FutCode", "")
            basis = float(fut) - float(spot)
            payload.append((ts_minute, asof_s, product, contract, spot_code, fut_code, float(spot), float(fut), basis, now))
        if not payload:
            return
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO minute_quotes (
                    ts_minute, asof_date, product, contract, spot_code, fut_code,
                    spot, futures, basis, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ts_minute, product, contract) DO UPDATE SET
                    asof_date=excluded.asof_date,
                    spot_code=excluded.spot_code,
                    fut_code=excluded.fut_code,
                    spot=excluded.spot,
                    futures=excluded.futures,
                    basis=excluded.basis,
                    updated_at=excluded.updated_at
                """,
                payload,
            )


    # ── dividend_calendar ────────────────────────────────────────────────

    @staticmethod
    def _dividend_payload(events: pd.DataFrame, source: str, now: str) -> list[tuple[Any, ...]]:
        for column in DIVIDEND_EVENT_REQUIRED:
            if column not in events.columns:
                raise ValueError(f"events.{column}: required column missing")
        if "source" in events.columns:
            tags = sorted({str(v) for v in events["source"].tolist() if not is_null(v) and str(v) != source})
            if tags:
                raise ValueError(f"events.source: frame is tagged {tags} but upsert source is {source!r}")
        payload: list[tuple[Any, ...]] = []
        for row in events.to_dict("records"):
            code_raw = row["ts_code"]
            code = "" if is_null(code_raw) else str(code_raw).strip()
            if not _TS_CODE_RE.match(code):
                raise ValueError(f"events.ts_code: expected ######.SH/SZ/BJ, got {code_raw!r}")
            end = parse_ymd(row["end_date"], "events.end_date", required=True)
            ann = parse_ymd(row["ann_date"], "events.ann_date", required=True)
            ex_ann = parse_ymd(row.get("ex_ann_date"), "events.ex_ann_date", required=False)
            ex = parse_ymd(row.get("ex_date"), "events.ex_date", required=False)
            latest = parse_ymd(row.get("latest_ann_date"), "events.latest_ann_date", required=False)
            cash_raw = row["cash_div"]
            try:
                cash = float(cash_raw)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"events.cash_div: non-numeric value {cash_raw!r}") from exc
            if not math.isfinite(cash) or cash < 0:
                raise ValueError(f"events.cash_div: expected finite value >= 0, got {cash_raw!r}")
            if is_null(row["div_proc"]):
                raise ValueError("events.div_proc: null value not allowed")
            status_raw = row["status"]
            status = "" if is_null(status_raw) else str(status_raw).strip().lower()
            if status not in DIVIDEND_STATUSES:
                raise ValueError(
                    f"events.status: unknown status {status_raw!r} (expected one of {list(DIVIDEND_STATUSES)})"
                )
            proc = str(row["div_proc"]).strip()
            payload.append((code, end, ann, ex_ann, ex, latest, cash, proc, status, source, now))
        return payload

    def upsert_dividend_events(self, events: pd.DataFrame, *, source: str) -> int:
        """Insert/update per-stock cash dividend events. Validates the whole frame before writing."""
        source = validate_source(source)
        if events.empty:
            return 0
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        payload = self._dividend_payload(events, source, now)
        with self._lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO dividend_calendar (
                    ts_code, end_date, ann_date, ex_ann_date, ex_date, latest_ann_date,
                    cash_div, div_proc, status, source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(ts_code, end_date, ann_date, source) DO UPDATE SET
                    ex_ann_date=excluded.ex_ann_date,
                    ex_date=excluded.ex_date,
                    latest_ann_date=excluded.latest_ann_date,
                    cash_div=excluded.cash_div,
                    div_proc=excluded.div_proc,
                    status=excluded.status,
                    updated_at=excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def query_dividend_events(
        self,
        *,
        source: str,
        ts_codes: Sequence[str] | None = None,
        end_date_from: date | str | None = None,
        end_date_to: date | str | None = None,
    ) -> pd.DataFrame:
        """Events for one source, ordered by ts_code, end_date, ann_date. No asof filter."""
        source = validate_source(source)
        base_sql = (
            "SELECT ts_code, end_date, cash_div, ann_date, ex_ann_date, ex_date, status, "
            "div_proc, source, latest_ann_date FROM dividend_calendar WHERE source=?"
        )
        base_args: list[Any] = [source]
        if end_date_from is not None:
            base_sql += " AND end_date>=?"
            base_args.append(parse_ymd(end_date_from, "end_date_from", required=True))
        if end_date_to is not None:
            base_sql += " AND end_date<=?"
            base_args.append(parse_ymd(end_date_to, "end_date_to", required=True))
        order = " ORDER BY ts_code, end_date, ann_date"

        rows: list[sqlite3.Row] = []
        with self._connect() as conn:
            if ts_codes is None:
                rows = list(conn.execute(base_sql + order, base_args).fetchall())
            else:
                codes = [str(c).strip() for c in ts_codes]
                for i in range(0, len(codes), _IN_CHUNK):
                    chunk = codes[i : i + _IN_CHUNK]
                    marks = ",".join("?" * len(chunk))
                    sql = f"{base_sql} AND ts_code IN ({marks}){order}"
                    rows.extend(conn.execute(sql, [*base_args, *chunk]).fetchall())
        if not rows:
            return _empty_dividend_events()
        df = pd.DataFrame([dict(r) for r in rows])
        if ts_codes is not None:
            df = df.sort_values(["ts_code", "end_date", "ann_date"], kind="stable").reset_index(drop=True)
        for col in ("end_date", "ann_date", "ex_ann_date", "ex_date", "latest_ann_date"):
            df[col] = [ymd_to_date(v) for v in df[col].tolist()]
        df["inclusion_weight"] = 1.0
        return df[list(DIVIDEND_EVENT_COLUMNS)].reset_index(drop=True)


class LocalDailyRateProvider(RateProvider):
    def __init__(self, store: LocalMarketStore, fallback_rate: float = 0.015) -> None:
        self.store = store
        self.fallback_rate = fallback_rate

    def get_shibor_rate(self, asof: date, days_to_expiry: int) -> float:
        row = self.store.get_latest_shibor_row(asof)
        if row is None:
            return float(self.fallback_rate)
        rates = np.array(
            [
                row["sh_on"],
                row["sh_1w"],
                row["sh_2w"],
                row["sh_1m"],
                row["sh_3m"],
                row["sh_6m"],
                row["sh_9m"],
                row["sh_1y"],
            ],
            dtype=float,
        )
        if np.isnan(rates).any() or np.all(rates == 0):
            return float(self.fallback_rate)
        days_f = float(max(1, int(days_to_expiry)))
        return float(interp1d(SHIBOR_NODES, rates, kind="linear", fill_value="extrapolate")(days_f))


class LocalDailyDividendProvider(DividendYieldProvider):
    def __init__(self, store: LocalMarketStore, fallback_q: float = 0.02) -> None:
        self.store = store
        self.fallback_q = fallback_q

    def get_dividend_yield(self, asof: date, index: IndexSpec, expiry_date: date) -> float:
        _ = expiry_date
        row = self.store.get_latest_daily_factor(asof, product=index.product)
        if row is None:
            return float(self.fallback_q)
        q = row["q"]
        if q is None:
            return float(self.fallback_q)
        return float(q)
