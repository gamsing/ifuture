"""
贴水增强 · 精确回测：股指期货当月合约滚动多头 vs ETF，按真实账户建模。

和 ``backtest_basis_enhancement.py``（收盘价近似版）相比，这里逐项按实盘处理：

成交      移仓日在 ``--exec-time``（默认 14:55）的 1 分钟 bar 收盘价成交，买卖各加
          ``--slip-ticks`` 跳滑点；该分钟没有数据时退回日收盘价并在成交记录里标出。
盯市      按交易所结算价逐日结算：开仓当天 (结算价 - 成交价)，平仓当天
          (成交价 - 昨结算)，其余日子 (今结算 - 昨结算)。
整手      手数 = round(总权益 × 杠杆 / (成交价 × 乘数))，--lot-rounding floor 可改为向下取整。
两个账户  期货账户保留 名义 × max(fut_cash_ratio, 保证金率 × 1.5) 的权益；
          其余资金放在场内货币基金（默认 511880.SH，复权净值计息）。
追保      每日结算后若期货权益 < 名义 × 保证金率，当日从现金腿划转补足到目标；
          现金腿不够时按次日成交价减仓。期货权益超过目标 1.5 倍时把多余部分划回。
          股指期货日内涨跌停 ±10%，目标缓冲 ≥ 30%，单日内不可能穿仓，故只做日终检查。
限制      保证金率和每日开仓手数按历史时间表（见 MARGIN_SCHEDULE / OPEN_LIMIT_SCHEDULE，
          近似值，可用 --schedule-json 覆盖）；开仓受限时余量顺延到之后交易日补开。
手续费    开平各 0.23‱ 名义；移仓是平旧开新，不涉及平今。

数据      Tushare（TUSHARE_TOKEN / TS_TOKEN），原始数据缓存在 .index_pricing_cache/
          （已 gitignore）；或用 ``--raw-dir`` 读本地 JSON（见 LocalSource 说明）。
          需要的分钟数据只有移仓日 exec_time 附近几根 bar，每次移仓两次调用。

输出      <out>/<P>_precise_nav.csv  逐日净值、权益拆分、杠杆、保证金
          <out>/<P>_precise_trades.csv  每笔成交（含价格来源 minute/daily）
          <out>/<P>_precise_yearly.csv / _stats.csv / basis_precise.png
"""

from __future__ import annotations

import argparse
import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from scripts.backtest_basis_enhancement import (
    PRODUCTS,
    Product,
    _retry,
    _third_friday,
    cagr,
    chart,
    max_drawdown,
    yearly,
)

logger = logging.getLogger("backtest_basis_precise")

# 非套保交易保证金率（交易所口径，近似）。TODO(maintainer): 核对中金所历次通知后替换。
MARGIN_SCHEDULE: dict[str, list[tuple[str, float]]] = {
    "IC": [
        ("20150416", 0.10),
        ("20150907", 0.40),
        ("20170217", 0.30),
        ("20181203", 0.15),
        ("20190422", 0.12),
    ],
    "IM": [("20220722", 0.12)],
}
# 非套保每日开仓手数上限（单品种，近似）。None 表示不构成约束。
OPEN_LIMIT_SCHEDULE: dict[str, list[tuple[str, int | None]]] = {
    "IC": [
        ("20150416", None),
        ("20150907", 10),
        ("20170217", 20),
        ("20170918", 100),
        ("20181203", 50),
        ("20190422", 500),
    ],
    "IM": [("20220722", 500)],
}


def schedule_value(schedule: list[tuple[str, Any]], d: str) -> Any:
    value = schedule[0][1]
    for start, v in schedule:
        if d >= start:
            value = v
    return value


@dataclass(frozen=True)
class Config:
    product: str = "IC"
    start: str = ""
    end: str = ""
    capital: float = 20_000_000.0
    leverage: float = 1.0
    roll_days: int = 2
    exec_time: str = "14:55"
    slip_ticks: float = 1.0
    tick: float = 0.2
    multiplier: float = 200.0
    commission: float = 0.23e-4
    lot_rounding: str = "nearest"  # 'nearest' keeps leverage centred on 1x; 'floor' never exceeds it
    fut_cash_ratio: float = 0.30
    margin_buffer_mult: float = 1.5
    excess_return_mult: float = 1.5
    mmf_code: str = "511880.SH"
    margin_schedule: list[tuple[str, float]] = field(default_factory=list)
    open_limit_schedule: list[tuple[str, int | None]] = field(default_factory=list)


# ── data sources ─────────────────────────────────────────────────────────────


class TushareSource:
    """Tushare Python client with a permanent disk cache (historical data never changes)."""

    def __init__(self, end: str) -> None:
        from index_pricing.cache import CachePolicy
        from index_pricing.providers import TushareConfig, TushareProvider

        self.p = TushareProvider(
            TushareConfig(
                cache_dir=Path(".index_pricing_cache"), cache_policy=CachePolicy(enabled=True, ttl_seconds=None)
            )
        )
        self.pro = self.p.pro
        self.end = end

    def _cached(self, key: str, fn: Callable[[], pd.DataFrame]) -> pd.DataFrame:
        return self.p._cached(f"precise:{key}", lambda: _retry(fn)).copy()

    def _yearly(self, key: str, start: str, fn: Callable[[str, str], pd.DataFrame]) -> pd.DataFrame:
        frames = []
        for y in range(int(start[:4]), int(self.end[:4]) + 1):
            s, e = max(start, f"{y}0101"), min(self.end, f"{y}1231")
            # The current year is cached under the end date so a later run refreshes it.
            tag = f"{y}" if e < self.end[:4] + "0101" else f"{y}:{self.end}"
            frames.append(self._cached(f"{key}:{tag}", lambda s=s, e=e: fn(s, e)))
        return pd.concat(frames, ignore_index=True)

    def mapping(self, series: str, start: str) -> pd.DataFrame:
        return self._yearly(
            f"map:{series}", start, lambda s, e: self.pro.fut_mapping(ts_code=series, start_date=s, end_date=e)
        )

    def fut_series(self, series: str, start: str) -> pd.DataFrame:
        return self._yearly(
            f"fut:{series}",
            start,
            lambda s, e: self.pro.fut_daily(
                ts_code=series, start_date=s, end_date=e, fields="ts_code,trade_date,close,settle,vol"
            ),
        )

    def expiries(self, code: str) -> dict[str, str]:
        df = self._cached(
            f"fut_basic:{code}:{self.end}",
            lambda: self.pro.fut_basic(exchange="CFFEX", fut_type="1", fields="ts_code,fut_code,delist_date"),
        )
        df = df[df["fut_code"] == code]
        return dict(zip(df["ts_code"], df["delist_date"].astype(str), strict=True))

    def minutes(self, ts_code: str, day: str, hhmm: str) -> pd.DataFrame:
        d = f"{day[:4]}-{day[4:6]}-{day[6:]}"
        hh, mm = int(hhmm[:2]), int(hhmm[3:])
        lo = f"{d} {hh:02d}:{max(mm - 5, 0):02d}:00"
        hi = f"{d} {hh:02d}:{min(mm + 5, 59):02d}:00"
        return self._cached(
            f"mins:{ts_code}:{day}:{hhmm}",
            lambda: self.pro.ft_mins(ts_code=ts_code, freq="1min", start_date=lo, end_date=hi),
        )

    def index_daily(self, code: str, start: str) -> pd.DataFrame:
        return self._yearly(
            f"index:{code}", start, lambda s, e: self.pro.index_daily(ts_code=code, start_date=s, end_date=e)
        )

    def fund_tr(self, code: str, start: str) -> pd.Series:
        px = self._yearly(
            f"fund:{code}", start, lambda s, e: self.pro.fund_daily(ts_code=code, start_date=s, end_date=e)
        )
        adj = self._yearly(f"adj:{code}", start, lambda s, e: self.pro.fund_adj(ts_code=code, start_date=s, end_date=e))
        return _total_return(px, adj)


class LocalSource:
    """
    Read vendor JSON dumps from a directory (same shapes as the Tushare frames):
      map_<series>.json            fut_mapping, e.g. map_ICL.json, map_ICL1.json
      fut_<series>_*.json          fut_daily with close and settle
      expiry_<P>.json              optional {contract: last_trading_day}
      mins_<contract>_<YYYYMMDD>.json  optional 1-minute bars around exec_time
      index_<code>*.json, etf_<code>*.json, adj_<code>*.json
    """

    def __init__(self, raw: Path, end: str) -> None:
        self.raw = raw
        self.end = end

    def _load(self, pattern: str, required: bool = True) -> pd.DataFrame:
        frames = []
        for path in sorted(self.raw.glob(pattern)):
            text = path.read_text()
            frames.append(pd.DataFrame(json.loads(text[text.find("[") : text.rfind("]") + 1])))
        if not frames:
            if required:
                raise FileNotFoundError(f"{self.raw}/{pattern}")
            return pd.DataFrame()
        return pd.concat(frames, ignore_index=True)

    def mapping(self, series: str, start: str) -> pd.DataFrame:
        return self._load(f"map_{series.split('.')[0]}.json")

    def fut_series(self, series: str, start: str) -> pd.DataFrame:
        return self._load(f"fut_{series.split('.')[0]}_*.json")

    def expiries(self, code: str) -> dict[str, str]:
        near = self.mapping(f"{code}L.CFX", "")
        last_day = str(near["trade_date"].max())
        out = {c: str(d) for c, d in near.groupby("mapping_ts_code")["trade_date"].max().items() if str(d) != last_day}
        extra = self.raw / f"expiry_{code}.json"
        if extra.exists():
            out.update(json.loads(extra.read_text()))
        return out

    def minutes(self, ts_code: str, day: str, hhmm: str) -> pd.DataFrame:
        return self._load(f"mins_{ts_code.split('.')[0]}_{day}.json", required=False)

    def index_daily(self, code: str, start: str) -> pd.DataFrame:
        return self._load(f"index_{code}*.json")

    def fund_tr(self, code: str, start: str) -> pd.Series:
        return _total_return(self._load(f"etf_{code}*.json"), self._load(f"adj_{code}*.json"))


def _total_return(px: pd.DataFrame, adj: pd.DataFrame) -> pd.Series:
    p = px[["trade_date", "close"]].drop_duplicates("trade_date")
    a = adj[["trade_date", "adj_factor"]].drop_duplicates("trade_date")
    df = p.merge(a, on="trade_date", how="left").sort_values("trade_date")
    df["adj_factor"] = df["adj_factor"].ffill().bfill()
    return (df["close"] * df["adj_factor"]).set_axis(df["trade_date"].astype(str))


Source = TushareSource | LocalSource


# ── market data assembly ─────────────────────────────────────────────────────


@dataclass
class Market:
    days: list[str]
    settle: pd.DataFrame  # trade_date x contract
    close: pd.DataFrame
    expiry: dict[str, str]
    index: pd.Series
    etf: pd.Series
    mmf: pd.Series


def load_market(src: Source, prod: Product, cfg: Config) -> Market:
    code = prod.code
    start = cfg.start or ("20150416" if code == "IC" else "20220722")
    rows = []
    for series in (f"{code}L.CFX", f"{code}L1.CFX"):
        m = src.mapping(series, start)[["trade_date", "mapping_ts_code"]]
        px = src.fut_series(series, start)
        missing = [c for c in ("close", "settle") if c not in px.columns]
        if missing:
            raise ValueError(f"{series}: futures frame lacks {missing}; settlement prices are required")
        rows.append(px.merge(m, on="trade_date", how="inner"))
    fut = pd.concat(rows, ignore_index=True).drop_duplicates(["mapping_ts_code", "trade_date"])
    fut = fut[(fut["trade_date"] >= start) & (fut["trade_date"] <= cfg.end)]
    settle = fut.pivot(index="trade_date", columns="mapping_ts_code", values="settle").sort_index()
    close = fut.pivot(index="trade_date", columns="mapping_ts_code", values="close").reindex(settle.index)

    expiry = src.expiries(code)
    for c in settle.columns:
        expiry.setdefault(c, _third_friday(2000 + int(c[2:4]), int(c[4:6])))

    idx = src.index_daily(prod.index_code, start).drop_duplicates("trade_date")
    idx = idx.set_index(idx["trade_date"].astype(str))["close"].sort_index()
    etf = src.fund_tr(prod.etf_code, start)
    mmf = src.fund_tr(cfg.mmf_code, start)
    days = [d for d in settle.index if d in idx.index and d in etf.index and start <= d <= cfg.end]
    return Market(
        days=days,
        settle=settle.reindex(days),
        close=close.reindex(days),
        expiry=expiry,
        index=idx.reindex(days),
        etf=etf.reindex(days),
        mmf=mmf.reindex(sorted(set(mmf.index) | set(days))).ffill().reindex(days),
    )


# ── engine ───────────────────────────────────────────────────────────────────


@dataclass
class State:
    contract: str | None = None
    lots: int = 0
    target_lots: int = 0
    fut_equity: float = 0.0
    cash_leg: float = 0.0
    last_settle: float = math.nan
    margin_calls: int = 0
    forced_cuts: int = 0


def exec_price(src: Source, m: Market, contract: str, day: str, hhmm: str) -> tuple[float, str]:
    bars = src.minutes(contract, day, hhmm)
    if not bars.empty and "trade_time" in bars.columns:
        stamp = f"{day[:4]}-{day[4:6]}-{day[6:]} {hhmm}:00"
        hit = bars[bars["trade_time"].astype(str) == stamp]
        if not hit.empty and np.isfinite(float(hit["close"].iloc[0])):
            return float(hit["close"].iloc[0]), "minute"
    px = float(m.close.loc[day, contract])
    if not np.isfinite(px):
        raise RuntimeError(f"{contract} has no price on {day}")
    return px, "daily"


def run(src: Source, prod: Product, cfg: Config) -> dict[str, Any]:
    m = load_market(src, prod, cfg)
    pos = {d: i for i, d in enumerate(m.days)}

    def days_left(c: str, d: str) -> int:
        exp = m.expiry[c]
        if exp in pos:
            return pos[exp] - pos[d]
        return int(np.busday_count(pd.Timestamp(d).date(), pd.Timestamp(exp).date()))

    def near_contract(d: str) -> str:
        cands = [c for c in m.settle.columns if np.isfinite(m.settle.loc[d, c]) and days_left(c, d) > cfg.roll_days]
        if not cands:
            raise RuntimeError(f"no eligible contract on {d}")
        return min(cands, key=lambda c: m.expiry[c])

    def fee(lots: int, px: float) -> float:
        return abs(lots) * cfg.multiplier * px * cfg.commission

    def target_fut_equity(notional: float, margin: float) -> float:
        return notional * max(cfg.fut_cash_ratio, margin * cfg.margin_buffer_mult)

    st = State(cash_leg=cfg.capital)
    nav_rows: list[dict[str, Any]] = []
    trades: list[dict[str, Any]] = []
    opened_today: dict[str, int] = {}

    def buy(d: str, contract: str, lots: int, limit: int | None) -> int:
        if lots <= 0:
            return 0
        if limit is not None:
            lots = min(lots, max(0, limit - opened_today.get(d, 0)))
        if lots <= 0:
            return 0
        px, src_tag = exec_price(src, m, contract, d, cfg.exec_time)
        fill = px + cfg.slip_ticks * cfg.tick
        settle_t = float(m.settle.loc[d, contract])
        st.fut_equity += lots * (settle_t - fill) * cfg.multiplier - fee(lots, fill)
        opened_today[d] = opened_today.get(d, 0) + lots
        trades.append(
            {
                "trade_date": d,
                "side": "buy",
                "contract": contract,
                "lots": lots,
                "price": fill,
                "ref_price": px,
                "source": src_tag,
            }
        )
        return lots

    def sell(d: str, contract: str, lots: int, prev_settle: float) -> None:
        px, src_tag = exec_price(src, m, contract, d, cfg.exec_time)
        fill = px - cfg.slip_ticks * cfg.tick
        st.fut_equity += lots * (fill - prev_settle) * cfg.multiplier - fee(lots, fill)
        trades.append(
            {
                "trade_date": d,
                "side": "sell",
                "contract": contract,
                "lots": lots,
                "price": fill,
                "ref_price": px,
                "source": src_tag,
            }
        )

    for i, d in enumerate(m.days):
        margin = float(schedule_value(cfg.margin_schedule, d))
        limit = schedule_value(cfg.open_limit_schedule, d)
        if i > 0:
            # Cash leg accrues the money-market fund's total return.
            r = float(m.mmf.iloc[i] / m.mmf.iloc[i - 1] - 1) if np.isfinite(m.mmf.iloc[i - 1]) else 0.0
            st.cash_leg *= 1 + (r if np.isfinite(r) else 0.0)

        held = st.contract
        roll = held is None or days_left(held, d) <= cfg.roll_days
        if roll:
            new = near_contract(d)
            # Close the old contract at the exec bar; it is marked from yesterday's settle.
            if held is not None and st.lots > 0:
                sell(d, held, st.lots, st.last_settle)
            st.lots = 0
            total = st.fut_equity + st.cash_leg
            ref_px, _ = exec_price(src, m, new, d, cfg.exec_time)
            raw_lots = total * cfg.leverage / (ref_px * cfg.multiplier)
            st.target_lots = int(round(raw_lots)) if cfg.lot_rounding == "nearest" else int(raw_lots)
            st.contract = new
            # Fund the futures account before opening.
            need = target_fut_equity(st.target_lots * ref_px * cfg.multiplier, margin) - st.fut_equity
            move = min(max(need, 0.0), st.cash_leg)
            st.cash_leg -= move
            st.fut_equity += move
            st.lots += buy(d, new, st.target_lots, limit)
        else:
            assert held is not None
            settle_t = float(m.settle.loc[d, held])
            if not np.isfinite(settle_t):
                settle_t = st.last_settle  # no settlement print: carry
            st.fut_equity += st.lots * (settle_t - st.last_settle) * cfg.multiplier
            # Catch up on lots that an open limit deferred.
            if st.lots < st.target_lots:
                st.lots += buy(d, held, st.target_lots - st.lots, limit)

        assert st.contract is not None
        st.last_settle = float(m.settle.loc[d, st.contract])
        if not np.isfinite(st.last_settle):
            st.last_settle = float(m.close.loc[d, st.contract])

        # End-of-day margin management. The buffer is sized on the planned position, so lots
        # still waiting on an open limit do not send their funding back to the cash leg.
        notional = st.lots * st.last_settle * cfg.multiplier
        planned = max(st.lots, st.target_lots) * st.last_settle * cfg.multiplier
        required = notional * margin
        target = target_fut_equity(planned, margin)
        call = False
        if st.fut_equity < required:
            call = True
            st.margin_calls += 1
            move = min(target - st.fut_equity, st.cash_leg)
            st.cash_leg -= move
            st.fut_equity += move
            if st.fut_equity < required:
                # Cash leg exhausted: cut lots so the remainder is covered (executed at settle).
                keep = int(st.fut_equity // (st.last_settle * cfg.multiplier * margin))
                cut = st.lots - keep
                if cut > 0:
                    st.fut_equity -= fee(cut, st.last_settle)
                    st.lots, st.target_lots = keep, keep
                    st.forced_cuts += 1
                    trades.append(
                        {
                            "trade_date": d,
                            "side": "forced_sell",
                            "contract": st.contract,
                            "lots": cut,
                            "price": st.last_settle,
                            "ref_price": st.last_settle,
                            "source": "settle",
                        }
                    )
        elif st.fut_equity > target * cfg.excess_return_mult:
            move = st.fut_equity - target
            st.fut_equity -= move
            st.cash_leg += move

        nav = st.fut_equity + st.cash_leg
        nav_rows.append(
            {
                "trade_date": d,
                "nav": nav,
                "fut_equity": st.fut_equity,
                "cash_leg": st.cash_leg,
                "contract": st.contract,
                "lots": st.lots,
                "settle": st.last_settle,
                "leverage": notional / nav if nav > 0 else math.nan,
                "margin_rate": margin,
                "margin_call": call,
            }
        )

    nav = pd.DataFrame(nav_rows)
    frame = pd.DataFrame(
        {
            "trade_date": m.days,
            "fut_near": nav["nav"].to_numpy() / cfg.capital,
            "etf": m.etf.to_numpy() / float(m.etf.iloc[0]),
            "index": m.index.to_numpy() / float(m.index.iloc[0]),
        }
    )
    return {
        "product": prod,
        "frame": frame,
        "nav": nav,
        "trades": pd.DataFrame(trades),
        "state": st,
        "start": m.days[0],
        "end": m.days[-1],
    }


def stats(res: dict[str, Any]) -> pd.DataFrame:
    f, nav, tr, st = res["frame"], res["nav"], res["trades"], res["state"]
    rel = f["fut_near"] / f["etf"]
    rows = []
    for name, s in (("futures", f["fut_near"]), ("etf", f["etf"]), ("index", f["index"]), ("excess", rel)):
        rows.append(
            {
                "series": name,
                "cagr": cagr(s, f["trade_date"]),
                "vol": float(np.log(s).diff().std() * math.sqrt(252)),
                "max_dd": max_drawdown(s),
                "total": float(s.iloc[-1] / s.iloc[0] - 1),
            }
        )
    out = pd.DataFrame(rows)
    extra = {
        "rolls": int((tr["side"] == "sell").sum()) if not tr.empty else 0,
        "minute_fills": int((tr["source"] == "minute").sum()) if not tr.empty else 0,
        "daily_fallback_fills": int((tr["source"] == "daily").sum()) if not tr.empty else 0,
        "margin_calls": st.margin_calls,
        "forced_cuts": st.forced_cuts,
        "avg_leverage": float(nav["leverage"].mean()),
        "avg_cash_leg_share": float((nav["cash_leg"] / nav["nav"]).mean()),
    }
    for k, v in extra.items():
        out.loc[len(out)] = {"series": k, "cagr": v, "vol": math.nan, "max_dd": math.nan, "total": math.nan}
    return out


# ── main ─────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="贴水增强 · 精确回测")
    ap.add_argument("--products", default="IC,IM")
    ap.add_argument("--start", default="", help="YYYYMMDD; default = product listing date")
    ap.add_argument("--end", default=datetime.now().strftime("%Y%m%d"))
    ap.add_argument("--capital", type=float, default=20_000_000.0)
    ap.add_argument("--exec-time", default="14:55")
    ap.add_argument("--roll-days", type=int, default=2)
    ap.add_argument("--slip-ticks", type=float, default=1.0)
    ap.add_argument("--fut-cash-ratio", type=float, default=0.30)
    ap.add_argument("--lot-rounding", choices=["nearest", "floor"], default="nearest")
    ap.add_argument("--mmf", default="511880.SH")
    ap.add_argument(
        "--schedule-json", default="", help='{"IC": {"margin": [["20150416", 0.1], ...], "open_limit": [...]}}'
    )
    ap.add_argument("--raw-dir", default="")
    ap.add_argument("--out", default="docs/backtest")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    overrides: dict[str, Any] = json.loads(Path(args.schedule_json).read_text()) if args.schedule_json else {}
    src: Source = LocalSource(Path(args.raw_dir), args.end) if args.raw_dir else TushareSource(args.end)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    results, tables = [], []
    for code in [p.strip().upper() for p in args.products.split(",") if p.strip()]:
        ov = overrides.get(code, {})
        cfg = Config(
            product=code,
            start=args.start,
            end=args.end,
            capital=args.capital,
            roll_days=args.roll_days,
            exec_time=args.exec_time,
            slip_ticks=args.slip_ticks,
            fut_cash_ratio=args.fut_cash_ratio,
            lot_rounding=args.lot_rounding,
            mmf_code=args.mmf,
            margin_schedule=[tuple(x) for x in ov.get("margin", MARGIN_SCHEDULE[code])],
            open_limit_schedule=[tuple(x) for x in ov.get("open_limit", OPEN_LIMIT_SCHEDULE[code])],
        )
        res = run(src, PRODUCTS[code], cfg)
        yr = yearly(res["frame"], ["fut_near", "etf", "index"])
        yr["excess_near"] = yr["fut_near"] - yr["etf"]
        st = stats(res)
        res["nav"].to_csv(out / f"{code}_precise_nav.csv", index=False, float_format="%.6f")
        res["trades"].to_csv(out / f"{code}_precise_trades.csv", index=False, float_format="%.4f")
        yr.to_csv(out / f"{code}_precise_yearly.csv", index=False, float_format="%.6f")
        st.to_csv(out / f"{code}_precise_stats.csv", index=False, float_format="%.6f")
        logger.info("%s %s..%s\n%s", code, res["start"], res["end"], st.to_string(index=False))
        results.append(res)
        tables.append(yr)

    # The subtitle states what the run actually did: how many fills used minute bars,
    # and that the margin / open-limit schedule is an approximation.
    fills = pd.concat([r["trades"] for r in results if not r["trades"].empty], ignore_index=True)
    n_fill = int(fills["source"].isin(["minute", "daily"]).sum())
    n_min = int((fills["source"] == "minute").sum())
    if n_min == n_fill:
        fill_note = f"{args.exec_time} 分钟价移仓"
    elif n_min == 0:
        fill_note = "移仓按日收盘价成交"
    else:
        fill_note = f"移仓 {n_min}/{n_fill} 笔按 {args.exec_time} 分钟价、其余按日收盘价"
    custom_schedule = bool(args.schedule_json)
    chart(
        results,
        tables,
        "near",
        out / "basis_precise.png",
        title="贴水增强  ·  精确回测",
        source="数据：Tushare（期货结算价与分钟线、指数、ETF 与货币基金复权净值）",
        subtitle=(
            f"整手  ·  当月合约到期前 {args.roll_days} 日{fill_note}  ·  结算价逐日盯市  ·  "
            f"期货账户留名义 {args.fut_cash_ratio:.0%}，其余买货币基金  ·  "
            + ("保证金率与开仓限制按传入时间表" if custom_schedule else "保证金率与开仓限制为近似时间表")
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
