from __future__ import annotations

import dataclasses
import logging
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from .analytics import CostOfCarryPricer, ExpiryCalendar, TimeToMaturity
from .calendars import TradeCalendar, third_friday
from .dividends import (
    WEIGHT_SUM_BOUNDS,
    DiscreteDividendDecision,
    DiscreteDividendError,
    annualized_basis,
    asof_constituents,
    asof_weight_sum,
    dividend_adjusted_annualized_basis,
    dividend_q_gap,
    has_asof_prices,
    resolve_discrete_dividend,
    unpriced_confirmed_codes,
)
from .interfaces import (
    ConstituentCloseProvider,
    DividendEventProvider,
    DividendYieldProvider,
    IndexWeightProvider,
    MarketDataProvider,
    RateProvider,
)
from .models import ContractSpec, DividendDiagnostics, IndexSpec, PricingInputs, PricingResult
from .providers import (
    ConstituentWeightedDvProvider,
    IndexDailyBasicDyProvider,
    TushareConfig,
    TushareConstituentCloseProvider,
    TushareIndexWeightProvider,
    TushareMarketData,
    TushareProvider,
    TushareRateData,
)

__all__ = [
    "BatchRunner",
    "DiscreteDividendError",
    "EngineConfig",
    "INDEX_REGISTRY",
    "LiveMonitor",
    "PricingEngine",
    "discover_default_live_contract_months",
    "products_from_csv",
]


logger = logging.getLogger(__name__)

# Window of CFFEX trade calendar fetched lazily around the as-of date so that
# every live contract (spot month .. two quarter months out) can be resolved.
_CALENDAR_LOOKBACK_DAYS = 400
_CALENDAR_LOOKAHEAD_DAYS = 400

# dividend_calendar query window: fiscal end_date can sit well before the as-of
# date while the 除息日 falls inside the contract window (prior-year annual 分红).
_EVENT_LOOKBACK_DAYS = 800
_UNPRICED_SAMPLE = 10
DIVIDEND_COLUMNS: tuple[str, ...] = (
    "q_disc",
    "div_points",
    "div_points_predicted",
    "div_points_unscheduled",
    "ann_basis",
    "ann_basis_dvadj",
    "dividend_quality",
    "q_gap",
)
_DISCRETE_MODES = ("discrete",)
_CONSTITUENT_MODES = ("constituent", "weights", "bottomup")
_INDEX_MODES = ("index", "dailybasic", "index_dailybasic")

INDEX_REGISTRY: dict[str, IndexSpec] = {
    "IH": IndexSpec(product="IH", spot_code="000016.SH", weight_code="000016.SH", multiplier=300.0),
    "IF": IndexSpec(product="IF", spot_code="000300.SH", weight_code="000300.SH", multiplier=300.0),
    "IC": IndexSpec(product="IC", spot_code="000905.SH", weight_code="000905.SH", multiplier=200.0),
    "IM": IndexSpec(product="IM", spot_code="000852.SH", weight_code="000852.SH", multiplier=200.0),
}


def _yymm(d: date) -> str:
    return d.strftime("%y%m")


def _add_months(d: date, months: int) -> date:
    month_idx = (d.year * 12 + (d.month - 1)) + months
    year = month_idx // 12
    month = month_idx % 12 + 1
    return date(year, month, 1)


def discover_default_live_contract_months(asof: date, expiry_of: Callable[[str], date] | None = None) -> list[str]:
    """
    CFFEX-like default:
    - spot month (the current calendar month until its contract expires, then the next month)
    - next month
    - next two quarter months (strictly after next month)

    ``expiry_of(YYMM)`` gives a contract's last trading day; the default is the
    unadjusted 3rd Friday. Pass a holiday-adjusted resolver where one is available.
    """
    contracts: list[str] = []
    seen = set()

    def push(dt: date) -> None:
        ym = _yymm(dt)
        if ym not in seen:
            seen.add(ym)
            contracts.append(ym)

    spot = date(asof.year, asof.month, 1)
    expiry = expiry_of(_yymm(spot)) if expiry_of is not None else third_friday(spot.year, spot.month)
    if asof > expiry:
        spot = _add_months(spot, 1)
    nxt = _add_months(spot, 1)
    push(spot)
    push(nxt)

    quarter_months = {3, 6, 9, 12}
    cursor = _add_months(nxt, 1)
    found_quarters = 0
    while found_quarters < 2:
        if cursor.month in quarter_months:
            push(cursor)
            found_quarters += 1
        cursor = _add_months(cursor, 1)

    return contracts


@dataclass(frozen=True)
class EngineConfig:
    threshold: float = 0.005
    fallback_q: float = 0.02
    cache_dir: Path | None = Path(".index_pricing_cache")
    calendar_exchange: str = "SSE"  # used to resolve 'latest' trade date
    q_gap_warn: float = 0.02  # warn when |implied_q - q_eff| exceeds this (discrete mode)


class PricingEngine:
    def __init__(
        self,
        market_data: MarketDataProvider | None = None,
        rate_data: RateProvider | None = None,
        dy_provider: DividendYieldProvider | None = None,
        cfg: EngineConfig | None = None,
        tushare_provider: TushareProvider | None = None,
        dividend_mode: str = "constituent",
        trade_calendar: TradeCalendar | None = None,
        dividend_events: DividendEventProvider | None = None,
        index_weights: IndexWeightProvider | None = None,
        constituent_closes: ConstituentCloseProvider | None = None,
        dividend_source: str = "tushare",
    ) -> None:
        self.cfg = cfg or EngineConfig()
        self.pricer = CostOfCarryPricer()
        # Holiday-adjusted expiry needs a CFFEX trade calendar. One may be
        # injected (tests, demo mode); otherwise it is fetched lazily from
        # Tushare when the engine owns a provider. Without either, expiry
        # falls back to the unadjusted 3rd Friday.
        self._trade_calendar: TradeCalendar | None = trade_calendar
        self._calendar_lock = threading.Lock()
        self._calendar_fetch_failed = False

        mode = self._normalize_mode(dividend_mode)
        self.dividend_mode = mode
        self.dividend_source = dividend_source
        # Discrete-dividend collaborators (used only in "discrete" mode).
        self.dividend_events: DividendEventProvider | None = dividend_events
        self.index_weights: IndexWeightProvider | None = index_weights
        self.constituent_closes: ConstituentCloseProvider | None = constituent_closes
        # Per-engine memos so one as-of snapshot is fetched once across products / contracts.
        self._memo_lock = threading.Lock()
        self._weights_memo: dict[tuple[str, date], pd.DataFrame] = {}
        self._closes_memo: dict[date, pd.DataFrame] = {}
        self._events_memo: dict[tuple[str, date, date, str], pd.DataFrame] = {}

        if market_data and rate_data and dy_provider:
            self.market_data = market_data
            self.rate_data = rate_data
            self.dy_provider = dy_provider
            self._tushare = None
            return

        ts_provider = tushare_provider
        if ts_provider is None:
            ts_cfg = TushareConfig(cache_dir=self.cfg.cache_dir)
            ts_provider = TushareProvider(ts_cfg)

        self._tushare = ts_provider
        self.market_data = TushareMarketData(ts_provider)
        self.rate_data = TushareRateData(ts_provider)
        self.dy_provider = self._make_dividend_provider(ts_provider, dividend_mode=mode)
        if mode in _DISCRETE_MODES:
            if self.index_weights is None:
                self.index_weights = TushareIndexWeightProvider(ts_provider)
            if self.constituent_closes is None:
                self.constituent_closes = TushareConstituentCloseProvider(
                    ts_provider, trade_calendar=self._get_trade_calendar
                )
            if self.dividend_events is None:
                # Lazy imports: non-discrete engines never open SQLite.
                from .dividend_events import LocalDividendEventProvider
                from .local_store import LocalMarketStore, validate_source

                self.dividend_events = LocalDividendEventProvider(
                    LocalMarketStore(), source=validate_source(dividend_source)
                )

    @staticmethod
    def _normalize_mode(dividend_mode: str) -> str:
        mode = (dividend_mode or "").strip().lower()
        if mode in _CONSTITUENT_MODES or mode in _INDEX_MODES or mode in _DISCRETE_MODES:
            return mode
        raise ValueError(f"Unknown dividend_mode: {dividend_mode!r} (use 'constituent', 'index' or 'discrete')")

    def _make_dividend_provider(self, ts_provider: TushareProvider, dividend_mode: str) -> DividendYieldProvider:
        mode = self._normalize_mode(dividend_mode)
        if mode in _CONSTITUENT_MODES or mode in _DISCRETE_MODES:
            # In discrete mode this is the labelled dv_ttm fallback only.
            return ConstituentWeightedDvProvider(provider=ts_provider, fallback_q=self.cfg.fallback_q)
        return IndexDailyBasicDyProvider(provider=ts_provider, fallback_q=self.cfg.fallback_q)

    @property
    def is_discrete(self) -> bool:
        return self.dividend_mode in _DISCRETE_MODES

    def resolve_asof(self, asof: date | str) -> date:
        if isinstance(asof, date):
            return asof
        s = str(asof).strip().lower()
        if s in ("today", "now"):
            return date.today()
        if s == "latest":
            if self._tushare is None:
                raise ValueError("asof='latest' requires a TushareProvider-backed engine")
            latest = self._tushare.latest_trade_date(exchange=self.cfg.calendar_exchange)
            return datetime.strptime(latest, "%Y%m%d").date()
        return datetime.strptime(s, "%Y%m%d").date()

    def discover_contract_months(self, product: str, asof: date) -> list[str]:
        maybe_method = getattr(self.market_data, "get_active_contract_months", None)
        if callable(maybe_method):
            active = list(maybe_method(product, asof))
            if active:
                return sorted({str(x).strip() for x in active})
        return discover_default_live_contract_months(asof, lambda ym: self.resolve_expiry(ym, asof))

    def _get_trade_calendar(self, asof: date) -> TradeCalendar | None:
        if self._trade_calendar is not None:
            return self._trade_calendar
        if self._tushare is None or self._calendar_fetch_failed:
            return None
        with self._calendar_lock:
            if self._trade_calendar is not None:
                return self._trade_calendar
            if self._calendar_fetch_failed:
                return None
            start = (asof - timedelta(days=_CALENDAR_LOOKBACK_DAYS)).strftime("%Y%m%d")
            end = (asof + timedelta(days=_CALENDAR_LOOKAHEAD_DAYS)).strftime("%Y%m%d")
            try:
                self._trade_calendar = self._tushare.trade_calendar(exchange="CFFEX", start_date=start, end_date=end)
            except Exception:  # noqa: BLE001 - any upstream failure degrades to 3rd-Friday rule
                self._calendar_fetch_failed = True
                logger.warning("CFFEX trade calendar unavailable; expiry falls back to 3rd Friday", exc_info=True)
                return None
            return self._trade_calendar

    def resolve_expiry(self, year_month: str, asof: date | str = "today") -> date:
        """Holiday-adjusted CFFEX expiry when a trade calendar is available, else the 3rd Friday."""
        asof_dt = self.resolve_asof(asof)
        cal = self._get_trade_calendar(asof_dt)
        if cal is not None:
            try:
                return ExpiryCalendar.get_cffex_expiry(year_month, trade_calendar=cal)
            except ValueError:
                logger.warning("Trade calendar does not cover contract %s; using 3rd Friday", year_month)
        return ExpiryCalendar.get_cffex_expiry(year_month)

    # ── discrete dividend inputs (memoised per engine) ─────────────────────

    def _memo_weights(self, index_code: str, asof: date) -> pd.DataFrame | None:
        if self.index_weights is None:
            return None
        provider = self.index_weights
        key = (index_code, asof)
        # The lock is held across the fetch so thread-pooled callers (LiveMonitor)
        # fetch each key once. A failed fetch leaves the key empty for a retry.
        with self._memo_lock:
            if key not in self._weights_memo:
                self._weights_memo[key] = provider.get_index_weights(index_code, asof)
            return self._weights_memo[key]

    def _memo_closes(self, asof: date) -> pd.DataFrame | None:
        if self.constituent_closes is None:
            return None
        provider = self.constituent_closes
        with self._memo_lock:
            if asof not in self._closes_memo:
                self._closes_memo[asof] = provider.get_constituent_closes(asof)
            return self._closes_memo[asof]

    def _memo_events(self, index_code: str, asof: date, expiry: date, codes: list[str]) -> pd.DataFrame | None:
        if self.dividend_events is None:
            return None
        provider = self.dividend_events
        key = (index_code, asof, expiry, self.dividend_source)
        with self._memo_lock:
            if key not in self._events_memo:
                self._events_memo[key] = provider.get_dividend_events(
                    ts_codes=codes,
                    end_date_from=asof - timedelta(days=_EVENT_LOOKBACK_DAYS),
                    end_date_to=expiry,
                )
            return self._events_memo[key]

    def _discrete_decision(
        self, index: IndexSpec, asof: date, expiry: date, S: float, r: float, days_to_expiry: int
    ) -> tuple[DiscreteDividendDecision, str | None]:
        """Returns (decision, fallback_reason_for_log). Fetches nothing when the tenor is non-positive."""
        if days_to_expiry <= 0:
            return resolve_discrete_dividend(
                asof=asof, expiry=expiry, spot=S, rate=r, weights=None, prices=None, events=None
            ), None
        # Fetch gates mirror the resolver's order: weights -> weight sum -> closes -> events,
        # using the same as-of snapshot rule, so a later input is never fetched for a contract
        # that an earlier gate already sends to the fallback.
        weights = self._memo_weights(index.weight_code, asof)
        total = asof_weight_sum(weights, asof)
        weights_ok = total is not None and WEIGHT_SUM_BOUNDS[0] <= total <= WEIGHT_SUM_BOUNDS[1]
        codes: list[str] = asof_constituents(weights, asof) if weights_ok and weights is not None else []
        closes = self._memo_closes(asof) if weights_ok else None
        closes_ok = weights_ok and has_asof_prices(closes, asof)
        events: pd.DataFrame | None = None
        no_event_provider = False
        if closes_ok:
            if self.dividend_events is None:
                no_event_provider = True
            else:
                events = self._memo_events(index.weight_code, asof, expiry, codes)
        decision = resolve_discrete_dividend(
            asof=asof, expiry=expiry, spot=S, rate=r, weights=weights, prices=closes, events=events
        )
        reason: str | None = decision.fallback_reason
        if decision.action == "fallback" and reason == "no_events" and no_event_provider:
            reason = "no_event_provider"
        return decision, reason

    def _price_discrete(
        self, index: IndexSpec, contract: ContractSpec, asof: date, expiry: date, S: float, F: float, r: float, T: float
    ) -> PricingResult:
        days_to_expiry = TimeToMaturity.compute_T(asof, expiry)[0]
        decision, reason = self._discrete_decision(index, asof, expiry, S, r, days_to_expiry)
        label = f"{index.product}{contract.year_month}"
        res_cdy = decision.result

        if decision.action == "incomplete":
            assert res_cdy is not None
            codes = unpriced_confirmed_codes(res_cdy, _UNPRICED_SAMPLE)
            raise DiscreteDividendError(
                f"{label} as of {asof.isoformat()}: confirmed in-window dividend without weight/close for {codes}"
            )
        if decision.action == "fallback":
            q = float(self.dy_provider.get_dividend_yield(asof, index, expiry))
            logger.warning(
                "discrete dividend fallback (%s): %s as of %s; using dv_ttm provider", reason, label, asof.isoformat()
            )
        else:
            assert decision.q is not None
            q = float(decision.q)

        pi = PricingInputs(asof, float(S), float(F), float(r), q, float(T))
        res = self.pricer.price(pi, threshold=self.cfg.threshold)

        ann = annualized_basis(S, F, days_to_expiry)
        if decision.action == "use_q":
            assert res_cdy is not None
            q_gap = dividend_q_gap(q, res.implied_q)
            if abs(q_gap) > self.cfg.q_gap_warn:
                logger.warning(
                    "discrete dividend gap: %s as of %s q_eff=%.6f implied_q=%.6f gap=%.6f",
                    label,
                    asof.isoformat(),
                    q,
                    res.implied_q,
                    q_gap,
                )
            diag = DividendDiagnostics(
                action="use_q",
                quality="ok",
                fallback_reason=None,
                q_disc=q,
                div_points=res_cdy.confirmed_points,
                div_points_predicted=res_cdy.predicted_points,
                div_points_unscheduled=res_cdy.unscheduled_points,
                ann_basis=ann,
                ann_basis_dvadj=dividend_adjusted_annualized_basis(S, F, days_to_expiry, res_cdy.confirmed_points),
                q_gap=q_gap,
                n_lookahead_dropped=res_cdy.n_lookahead_dropped,
            )
        elif decision.action == "fallback":
            diag = DividendDiagnostics(
                action="fallback",
                quality="fallback_dv_ttm",
                fallback_reason=reason,
                q_disc=None,
                div_points=None,
                div_points_predicted=None,
                div_points_unscheduled=None,
                ann_basis=ann,
                ann_basis_dvadj=None,
                q_gap=None,
                n_lookahead_dropped=None,
            )
        else:  # non_positive_tenor
            diag = DividendDiagnostics(
                action="non_positive_tenor",
                quality="non_positive_tenor",
                fallback_reason=None,
                q_disc=None,
                div_points=None,
                div_points_predicted=None,
                div_points_unscheduled=None,
                ann_basis=None,
                ann_basis_dvadj=None,
                q_gap=None,
                n_lookahead_dropped=None,
            )
        return dataclasses.replace(res, dividends=diag)

    def price_contract(self, index: IndexSpec, year_month: str, asof: date | str) -> PricingResult:
        asof_dt = self.resolve_asof(asof)
        expiry = self.resolve_expiry(year_month, asof_dt)
        contract = ContractSpec(index.product, year_month, expiry)
        fut_code = f"{contract.product}{contract.year_month}.CFX"

        days_to_expiry, T = TimeToMaturity.compute_T(asof_dt, expiry)
        S = self.market_data.get_spot_close(asof_dt, index.spot_code)
        F = self.market_data.get_fut_close(asof_dt, fut_code)
        r = self.rate_data.get_shibor_rate(asof_dt, days_to_expiry)
        if self.is_discrete:
            return self._price_discrete(index, contract, asof_dt, expiry, float(S), float(F), float(r), float(T))
        q = self.dy_provider.get_dividend_yield(asof_dt, index, expiry)
        pi = PricingInputs(asof_dt, float(S), float(F), float(r), float(q), float(T))
        return self.pricer.price(pi, threshold=self.cfg.threshold)


def _round(value: float | None, ndigits: int) -> float | None:
    return None if value is None else round(float(value), ndigits)


def dividend_columns(res: PricingResult | None, days_to_expiry: int) -> dict[str, object]:
    """The eight discrete-dividend output columns for one row (None-filled when not applicable)."""
    if res is None:
        return {c: None for c in DIVIDEND_COLUMNS}
    d = res.dividends
    if d is None:
        return {
            "q_disc": None,
            "div_points": None,
            "div_points_predicted": None,
            "div_points_unscheduled": None,
            "ann_basis": _round(annualized_basis(res.inputs.S, res.inputs.F, days_to_expiry), 6),
            "ann_basis_dvadj": None,
            "dividend_quality": None,
            "q_gap": None,
        }
    return {
        "q_disc": _round(d.q_disc, 6),
        "div_points": _round(d.div_points, 4),
        "div_points_predicted": _round(d.div_points_predicted, 4),
        "div_points_unscheduled": _round(d.div_points_unscheduled, 4),
        "ann_basis": _round(d.ann_basis, 6),
        "ann_basis_dvadj": _round(d.ann_basis_dvadj, 6),
        "dividend_quality": d.quality,
        "q_gap": _round(d.q_gap, 6),
    }


class BatchRunner:
    def __init__(self, engine: PricingEngine) -> None:
        self.engine = engine

    def run(self, tasks: dict[str, list[str]], asof: date | str) -> pd.DataFrame:
        asof_dt = self.engine.resolve_asof(asof)
        results = []
        for product, months in tasks.items():
            index_spec = INDEX_REGISTRY[product]
            for ym in months:
                res = self.engine.price_contract(index_spec, ym, asof_dt)
                results.append(
                    {
                        "Date": asof_dt.strftime("%Y-%m-%d"),
                        "Product": product,
                        "Contract": ym,
                        "Days_To_Expiry": int(round(res.inputs.T * 365)),
                        "Spot_Close": round(res.inputs.S, 2),
                        "Fut_Close": round(res.inputs.F, 2),
                        "r": round(res.inputs.r, 6),
                        "q": round(res.inputs.q, 6),
                        "FV": round(res.FV, 2),
                        "Deviation(%)": round(res.deviation * 100, 3),
                        "Signal": res.signal,
                        "Implied_q": round(res.implied_q, 6),
                        "Implied_r": round(res.implied_r, 6),
                        **dividend_columns(res, int(round(res.inputs.T * 365))),
                    }
                )
        return pd.DataFrame(results)


class LiveMonitor:
    def __init__(
        self,
        engine: PricingEngine,
        products: Sequence[str] | None = None,
        max_workers: int = 16,
    ) -> None:
        self.engine = engine
        self.products = list(products) if products else list(INDEX_REGISTRY.keys())
        self.max_workers = max(1, int(max_workers))

    def discover_tasks(self, asof: date | str = "today") -> dict[str, list[str]]:
        asof_dt = self.engine.resolve_asof(asof)
        tasks: dict[str, list[str]] = {}
        for product in self.products:
            tasks[product] = self.engine.discover_contract_months(product, asof_dt)
        return tasks

    def run_snapshot(self, asof: date | str = "today") -> pd.DataFrame:
        asof_dt = self.engine.resolve_asof(asof)
        tasks = self.discover_tasks(asof_dt)
        rows: list[dict[str, object]] = []

        def _price_one(prod: str, ym: str) -> dict[str, object]:
            index = INDEX_REGISTRY[prod]
            res = self.engine.price_contract(index, ym, asof_dt)
            basis = res.inputs.F - res.inputs.S
            return {
                "AsOf": asof_dt.strftime("%Y-%m-%d"),
                "Product": prod,
                "Contract": ym,
                "SpotCode": index.spot_code,
                "FutCode": f"{prod}{ym}.CFX",
                "Spot": round(res.inputs.S, 2),
                "Futures": round(res.inputs.F, 2),
                "Basis": round(basis, 2),
                "FV": round(res.FV, 2),
                "Deviation(%)": round(res.deviation * 100, 3),
                "Signal": res.signal,
                "r": round(res.inputs.r, 6),
                "q": round(res.inputs.q, 6),
                "Days_To_Expiry": int(round(res.inputs.T * 365)),
                **dividend_columns(res, int(round(res.inputs.T * 365))),
            }

        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
            fut_map = {}
            for product, months in tasks.items():
                for ym in months:
                    fut = executor.submit(_price_one, product, ym)
                    fut_map[fut] = (product, ym)

            for fut in as_completed(fut_map):
                product, ym = fut_map[fut]
                try:
                    rows.append(fut.result())
                except Exception as exc:  # noqa: BLE001
                    rows.append(
                        {
                            "AsOf": asof_dt.strftime("%Y-%m-%d"),
                            "Product": product,
                            "Contract": ym,
                            "Spot": None,
                            "Futures": None,
                            "Basis": None,
                            "FV": None,
                            "Deviation(%)": None,
                            "Signal": None,
                            "r": None,
                            "q": None,
                            "Days_To_Expiry": None,
                            **dividend_columns(None, 0),
                            "Error": str(exc),
                        }
                    )

        df = pd.DataFrame(rows)
        if df.empty:
            return df
        if "Deviation(%)" in df.columns:
            dev_num = pd.to_numeric(df["Deviation(%)"], errors="coerce")
            df["AbsDeviation(%)"] = dev_num.abs()
            df = df.sort_values(["AbsDeviation(%)", "Product", "Contract"], ascending=[False, True, True])
        return df.reset_index(drop=True)


def products_from_csv(s: str) -> list[str]:
    parts = [p.strip().upper() for p in str(s).split(",") if p.strip()]
    for p in parts:
        if p not in INDEX_REGISTRY:
            raise ValueError(f"Unknown product: {p!r}")
    return parts
