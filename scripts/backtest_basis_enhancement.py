"""
贴水增强回测: hold IC / IM long futures (rolled) instead of the 500 / 1000 ETF.

Strategy
--------
Capital V. Futures notional is set equal to V at every roll (fractional
contracts, 1x leverage). Between rolls the position is held unchanged, so
leverage drifts with the market, as it would for a real account. Cash that is
not posted as margin earns a money-market rate (SHIBOR 1W by default).

Roll rules
----------
near    hold the nearest-expiry contract; roll to the next one at the close
        ``roll_days`` trading days before the held contract's last trading day.
maxdisc at each roll pick, among contracts with more than ``roll_days`` trading
        days left and non-zero volume, the one with the deepest annualised
        discount ``(S - F) / S * 365 / dte``; hold it until its own roll date.

Benchmarks
----------
ETF total return (hfq-adjusted close: 510500.SH for IC, 512100.SH for IM) and
the price index (000905.SH / 000852.SH, no dividends).

Data comes from Tushare with the token in TUSHARE_TOKEN / TS_TOKEN. Raw vendor
frames are cached under ``.index_pricing_cache/`` (gitignored) and never
written to the output directory; only derived NAVs and statistics are.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from index_pricing.cache import CachePolicy
from index_pricing.providers import TushareConfig, TushareProvider

logger = logging.getLogger("backtest_basis_enhancement")


@dataclass(frozen=True)
class Product:
    code: str  # IC / IM
    index_code: str
    etf_code: str
    etf_name: str
    index_name: str


PRODUCTS: dict[str, Product] = {
    "IC": Product("IC", "000905.SH", "510500.SH", "500ETF", "中证500"),
    "IM": Product("IM", "000852.SH", "512100.SH", "1000ETF", "中证1000"),
}


@dataclass(frozen=True)
class Costs:
    commission: float = 0.23e-4  # CFFEX index futures, per side, of notional
    slippage_points: float = 0.2  # one tick per side
    margin_ratio: float = 0.15  # posted margin earns nothing
    cash_rate_scale: float = 1.0  # 0 disables interest on idle cash


# ── data ─────────────────────────────────────────────────────────────────────


def _retry(fn: Callable[[], pd.DataFrame], tries: int = 4) -> pd.DataFrame:
    for attempt in range(tries):
        try:
            return fn()
        except Exception:  # noqa: BLE001 - vendor/network boundary, retried then re-raised
            if attempt == tries - 1:
                raise
            time.sleep(2.0 * (attempt + 1))
    raise RuntimeError("unreachable")


class Data:
    def __init__(self, provider: TushareProvider, end: str) -> None:
        self.p = provider
        self.pro = provider.pro
        self.end = end

    def _cached(self, key: str, fn: Callable[[], pd.DataFrame]) -> pd.DataFrame:
        df = self.p._cached(f"bt:{key}:{self.end}", lambda: _retry(fn))
        return df.copy()

    def contracts(self, code: str) -> pd.DataFrame:
        df = self._cached(
            "fut_basic:CFFEX",
            lambda: self.pro.fut_basic(
                exchange="CFFEX",
                fut_type="1",
                fields="ts_code,symbol,fut_code,multiplier,list_date,delist_date",
            ),
        )
        df = df[(df["fut_code"] == code) & df["symbol"].str.fullmatch(rf"{code}\d{{4}}")]
        return df.sort_values("delist_date").reset_index(drop=True)

    def fut_daily(self, ts_code: str, start: str, end: str) -> pd.DataFrame:
        end = min(end, self.end)
        return self._cached(
            f"fut_daily:{ts_code}",
            lambda: self.pro.fut_daily(
                ts_code=ts_code, start_date=start, end_date=end, fields="ts_code,trade_date,close,settle,vol"
            ),
        )

    def index_daily(self, ts_code: str, start: str) -> pd.DataFrame:
        frames = []
        for y in range(int(start[:4]), int(self.end[:4]) + 1):
            s, e = max(start, f"{y}0101"), min(self.end, f"{y}1231")
            frames.append(
                self._cached(
                    f"index_daily:{ts_code}:{y}",
                    lambda s=s, e=e: self.pro.index_daily(ts_code=ts_code, start_date=s, end_date=e),
                )
            )
        df = pd.concat(frames, ignore_index=True)
        return df[["trade_date", "close"]].drop_duplicates("trade_date")

    def etf_tr(self, ts_code: str, start: str) -> pd.DataFrame:
        px, adj = [], []
        for y in range(int(start[:4]), int(self.end[:4]) + 1):
            s, e = max(start, f"{y}0101"), min(self.end, f"{y}1231")
            px.append(
                self._cached(
                    f"fund_daily:{ts_code}:{y}",
                    lambda s=s, e=e: self.pro.fund_daily(ts_code=ts_code, start_date=s, end_date=e),
                )
            )
            adj.append(
                self._cached(
                    f"fund_adj:{ts_code}:{y}",
                    lambda s=s, e=e: self.pro.fund_adj(ts_code=ts_code, start_date=s, end_date=e),
                )
            )
        p = pd.concat(px, ignore_index=True)[["trade_date", "close"]].drop_duplicates("trade_date")
        a = pd.concat(adj, ignore_index=True)[["trade_date", "adj_factor"]].drop_duplicates("trade_date")
        df = p.merge(a, on="trade_date", how="left").sort_values("trade_date")
        df["adj_factor"] = df["adj_factor"].ffill().bfill()
        df["tr"] = df["close"] * df["adj_factor"]
        return df[["trade_date", "tr"]]

    def shibor_1w(self, start: str) -> pd.DataFrame:
        frames = []
        for y in range(int(start[:4]), int(self.end[:4]) + 1):
            s, e = max(start, f"{y}0101"), min(self.end, f"{y}1231")
            frames.append(self._cached(f"shibor:{y}", lambda s=s, e=e: self.pro.shibor(start_date=s, end_date=e)))
        df = pd.concat(frames, ignore_index=True).rename(columns={"date": "trade_date"})
        return df[["trade_date", "1w"]].drop_duplicates("trade_date")


class LocalData:
    """
    Same frames as ``Data`` but read from JSON dumps in ``raw_dir`` (for when the
    Python client cannot reach Tushare). Futures come from the continuous series
    ``<P>L``, ``<P>L1``, ``<P>L2``, ``<P>L3`` plus ``fut_mapping``, which together
    give every listed contract's close on every day.

    Files: map_<P>L*.json, fut_<P>L*_*.json, index_<code>*.json,
    etf_<code>*.json, adj_<code>*.json, shibor*.json, expiry_<P>.json (optional
    {contract: last_trading_day} for contracts still trading at the data end).
    """

    def __init__(self, raw_dir: Path, end: str) -> None:
        self.raw = raw_dir
        self.end = end

    def _load(self, pattern: str) -> pd.DataFrame:
        frames = []
        for path in sorted(self.raw.glob(pattern)):
            text = path.read_text()
            rows = json.loads(text[text.find("[") : text.rfind("]") + 1])
            frames.append(pd.DataFrame(rows))
        if not frames:
            raise FileNotFoundError(f"{self.raw}/{pattern}")
        return pd.concat(frames, ignore_index=True)

    def futures(self, code: str) -> tuple[pd.DataFrame, dict[str, str]]:
        maps = self._load(f"map_{code}L*.json")
        px = self._load(f"fut_{code}L*_*.json").drop_duplicates(["ts_code", "trade_date"])
        merged = maps.merge(px, on=["ts_code", "trade_date"], how="inner")
        fut = merged.rename(columns={"ts_code": "series", "mapping_ts_code": "ts_code"})[
            ["ts_code", "trade_date", "close", "vol"]
        ].drop_duplicates(["ts_code", "trade_date"])
        fut = fut[fut["trade_date"] <= self.end]
        # Last trading day = last date the contract is the near-month series, except for
        # contracts still trading at the data end: those come from expiry_<P>.json, else
        # the unadjusted 3rd Friday.
        near = maps[maps["ts_code"] == f"{code}L.CFX"]
        last_day = str(maps["trade_date"].max())
        expiry = {
            c: str(d) for c, d in near.groupby("mapping_ts_code")["trade_date"].max().items() if str(d) != last_day
        }
        extra = self.raw / f"expiry_{code}.json"
        known: dict[str, str] = json.loads(extra.read_text()) if extra.exists() else {}
        for c in fut["ts_code"].unique():
            if c not in expiry:
                expiry[c] = known.get(c) or _third_friday(2000 + int(c[2:4]), int(c[4:6]))
        return fut, expiry

    def index_daily(self, ts_code: str, start: str) -> pd.DataFrame:
        df = self._load(f"index_{ts_code}*.json")
        return df[["trade_date", "close"]].drop_duplicates("trade_date").sort_values("trade_date")

    def etf_tr(self, ts_code: str, start: str) -> pd.DataFrame:
        p = self._load(f"etf_{ts_code}*.json")[["trade_date", "close"]].drop_duplicates("trade_date")
        a = self._load(f"adj_{ts_code}*.json")[["trade_date", "adj_factor"]].drop_duplicates("trade_date")
        df = p.merge(a, on="trade_date", how="left").sort_values("trade_date")
        df["adj_factor"] = df["adj_factor"].ffill().bfill()
        df["tr"] = df["close"] * df["adj_factor"]
        return df[["trade_date", "tr"]]

    def shibor_1w(self, start: str) -> pd.DataFrame:
        df = self._load("shibor*.json").rename(columns={"date": "trade_date"})
        return df[["trade_date", "1w"]].drop_duplicates("trade_date")


def _third_friday(year: int, month: int) -> str:
    d = date(year, month, 1)
    first_friday = 1 + (4 - d.weekday()) % 7
    return date(year, month, first_friday + 14).strftime("%Y%m%d")


# ── simulation ───────────────────────────────────────────────────────────────


@dataclass
class Position:
    contract: str
    n: float  # contracts (fractional)


def simulate(
    *,
    days: list[str],
    closes: pd.DataFrame,  # index=trade_date, columns=contract, futures close
    volumes: pd.DataFrame,
    expiry: dict[str, str],  # contract -> last trading day
    spot: pd.Series,  # index close by trade_date
    rate: pd.Series,  # annual decimal by trade_date
    multiplier: float,
    rule: str,
    roll_days: int,
    costs: Costs,
) -> pd.DataFrame:
    day_pos = {d: i for i, d in enumerate(days)}

    def remaining(contract: str, d: str) -> int:
        exp = expiry[contract]
        if exp in day_pos:
            return day_pos[exp] - day_pos[d]
        # expiry beyond the data end: count calendar-ish via business days
        return int(np.busday_count(pd.Timestamp(d).date(), pd.Timestamp(exp).date()))

    def eligible(d: str, exclude: str | None) -> list[str]:
        row = closes.loc[d]
        out = []
        for c, px in row.items():
            if c == exclude or not np.isfinite(px):
                continue
            if remaining(c, d) <= roll_days:
                continue
            if rule == "maxdisc" and not (volumes.loc[d, c] > 0):
                continue
            out.append(c)
        return out

    def pick(d: str, exclude: str | None) -> str:
        cands = eligible(d, exclude)
        if not cands:
            raise RuntimeError(f"no eligible contract on {d}")
        if rule == "near":
            return min(cands, key=lambda c: expiry[c])
        if rule == "maxdisc":
            s = float(spot.loc[d])

            def ann_disc(c: str) -> float:
                dte = (pd.Timestamp(expiry[c]) - pd.Timestamp(d)).days
                return (s - float(closes.loc[d, c])) / s * 365.0 / max(dte, 1)

            return max(cands, key=ann_disc)
        raise ValueError(rule)

    def trade_cost(n: float, px: float) -> float:
        return abs(n) * multiplier * (costs.slippage_points + px * costs.commission)

    V = 1.0
    d0 = days[0]
    c0 = pick(d0, None)
    pos = Position(c0, V / (float(closes.loc[d0, c0]) * multiplier))
    V -= trade_cost(pos.n, float(closes.loc[d0, c0]))
    out: list[dict[str, Any]] = [{"trade_date": d0, "nav": V, "contract": c0, "rolled": True}]

    last_px = float(closes.loc[d0, c0])
    for i in range(1, len(days)):
        prev, d = days[i - 1], days[i]
        p0 = last_px
        p1 = float(closes.loc[d, pos.contract])
        if not np.isfinite(p1):
            p1 = p0  # no print today (thin far-quarter day): carry the last close
        last_px = p1
        pnl = pos.n * (p1 - p0) * multiplier
        cal_days = (pd.Timestamp(d) - pd.Timestamp(prev)).days
        r = float(rate.get(prev, np.nan))
        interest = (
            V * (1 - costs.margin_ratio) * r * costs.cash_rate_scale * cal_days / 365.0 if np.isfinite(r) else 0.0
        )
        V = V + pnl + interest
        rolled = False
        if remaining(pos.contract, d) <= roll_days:
            new = pick(d, pos.contract)
            V -= trade_cost(pos.n, p1)
            px_new = float(closes.loc[d, new])
            n_new = V / (px_new * multiplier)
            V -= trade_cost(n_new, px_new)
            pos = Position(new, n_new)
            last_px = px_new
            rolled = True
        out.append({"trade_date": d, "nav": V, "contract": pos.contract, "rolled": rolled})
    return pd.DataFrame(out)


# ── statistics ───────────────────────────────────────────────────────────────


def max_drawdown(nav: pd.Series) -> float:
    return float((nav / nav.cummax() - 1.0).min())


def cagr(nav: pd.Series, dates: pd.Series) -> float:
    years = (pd.Timestamp(dates.iloc[-1]) - pd.Timestamp(dates.iloc[0])).days / 365.25
    return float(nav.iloc[-1] / nav.iloc[0]) ** (1 / years) - 1


def yearly(frame: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
    f = frame.copy()
    f["year"] = f["trade_date"].str[:4]
    rows = []
    for y, g in f.groupby("year"):
        first_idx = g.index[0]
        base = f.loc[first_idx - 1] if first_idx > 0 else g.iloc[0]
        row: dict[str, Any] = {"year": y, "partial": first_idx == 0 or y == f["year"].iloc[-1]}
        for c in cols:
            row[c] = float(g[c].iloc[-1] / base[c] - 1)
        rows.append(row)
    return pd.DataFrame(rows)


def run_product(
    data: Data | LocalData, prod: Product, rules: list[str], roll_days: int, costs: Costs
) -> dict[str, Any]:
    mult = 200.0  # IC and IM: 200 CNY per index point
    if isinstance(data, LocalData):
        fut, expiry = data.futures(prod.code)
        start = str(fut["trade_date"].min())
    else:
        cons = data.contracts(prod.code)
        start = str(cons["list_date"].min())
        mult = float(cons["multiplier"].iloc[0])
        expiry = dict(zip(cons["ts_code"], cons["delist_date"].astype(str), strict=True))
        fut = pd.concat(
            [data.fut_daily(r.ts_code, str(r.list_date), str(r.delist_date)) for r in cons.itertuples()],
            ignore_index=True,
        )
    closes = fut.pivot_table(index="trade_date", columns="ts_code", values="close", aggfunc="last").sort_index()
    vols = fut.pivot_table(index="trade_date", columns="ts_code", values="vol", aggfunc="last").reindex(closes.index)
    idx = data.index_daily(prod.index_code, start).set_index("trade_date")["close"]
    etf = data.etf_tr(prod.etf_code, start).set_index("trade_date")["tr"]
    shib = data.shibor_1w(start).set_index("trade_date")["1w"].astype(float) / 100.0

    days = sorted(set(closes.index) & set(idx.index) & set(etf.index))
    days = [d for d in days if d <= data.end]
    closes, vols = closes.reindex(days), vols.reindex(days).fillna(0.0)
    rate = shib.reindex(sorted(set(shib.index) | set(days))).ffill().reindex(days)

    frame = pd.DataFrame({"trade_date": days})
    for rule in rules:
        sim = simulate(
            days=days,
            closes=closes,
            volumes=vols,
            expiry=expiry,
            spot=idx,
            rate=rate,
            multiplier=mult,
            rule=rule,
            roll_days=roll_days,
            costs=costs,
        )
        frame[f"fut_{rule}"] = sim["nav"].to_numpy()
        frame[f"contract_{rule}"] = sim["contract"].to_numpy()
        frame[f"rolled_{rule}"] = sim["rolled"].to_numpy()
    frame["etf"] = etf.reindex(days).to_numpy() / float(etf.reindex(days).iloc[0])
    frame["index"] = idx.reindex(days).to_numpy() / float(idx.reindex(days).iloc[0])
    frame["cash_rate"] = rate.to_numpy()
    return {"product": prod, "frame": frame, "multiplier": mult, "start": days[0], "end": days[-1]}


def summarize(res: dict[str, Any], rules: list[str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    f = res["frame"]
    cols = [f"fut_{r}" for r in rules] + ["etf", "index"]
    yr = yearly(f, cols)
    for r in rules:
        yr[f"excess_{r}"] = yr[f"fut_{r}"] - yr["etf"]
    stats = []
    for c in cols:
        stats.append(
            {
                "series": c,
                "cagr": cagr(f[c], f["trade_date"]),
                "vol": float(np.log(f[c]).diff().std() * math.sqrt(252)),
                "max_dd": max_drawdown(f[c]),
                "total": float(f[c].iloc[-1] / f[c].iloc[0] - 1),
            }
        )
    for r in rules:
        rel = f[f"fut_{r}"] / f["etf"]
        stats.append(
            {
                "series": f"excess_{r}",
                "cagr": cagr(rel, f["trade_date"]),
                "vol": float(np.log(rel).diff().std() * math.sqrt(252)),
                "max_dd": max_drawdown(rel),
                "total": float(rel.iloc[-1] - 1),
            }
        )
    return yr, pd.DataFrame(stats)


# ── chart (Bloomberg-style dark, CLAUDE.md §5.3) ─────────────────────────────

THEME = {
    "bg": "#000000",
    "panel": "#0a0a0a",
    "grid": "#1f1f1f",
    "border": "#2a2a2a",
    "text": "#e8e8e8",
    "text2": "#909090",
    "text3": "#5e5e5e",
    "amber": "#f7a900",
    "cyan": "#00d8ff",
    "up": "#ff3b3b",
    "down": "#00c853",
}


def chart(
    results: list[dict[str, Any]],
    yearly_tables: list[pd.DataFrame],
    rule: str,
    path: Path,
    subtitle: str | None = None,
    title: str = "贴水增强  ·  期货滚动多头 vs ETF",
    source: str = "数据：Tushare（期货、指数、ETF 复权、SHIBOR）",
) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib import font_manager

    mono = "Menlo"
    cjk = "sans-serif"
    for name in ("PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC"):
        try:
            font_manager.findfont(name, fallback_to_default=False)
        except ValueError:
            continue
        cjk = name
        break
    plt.rcParams.update(
        {
            "font.family": [mono, cjk],
            "font.weight": "normal",
            "axes.unicode_minus": False,
            "figure.facecolor": THEME["bg"],
            "axes.facecolor": THEME["panel"],
            "axes.edgecolor": THEME["border"],
            "axes.labelcolor": THEME["text2"],
            "xtick.color": THEME["text3"],
            "ytick.color": THEME["text3"],
            "grid.color": THEME["grid"],
            "text.color": THEME["text"],
        }
    )
    n = len(results)
    fig = plt.figure(figsize=(14, 8.2), dpi=160)
    gs = fig.add_gridspec(2, n, height_ratios=[1.6, 1.0], hspace=0.32, wspace=0.12)
    fig.text(0.04, 0.955, title, fontsize=17, color=THEME["text"])
    if subtitle is None:
        subtitle = (
            "1x 名义  ·  "
            + ("当月合约，到期前 2 日移仓" if rule == "near" else "每次移仓选年化贴水最深合约")
            + "  ·  闲置资金按 SHIBOR 1W 计息  ·  含手续费与 1 跳滑点"
        )
    fig.text(
        0.04,
        0.925,
        subtitle,
        fontsize=9.5,
        color=THEME["text2"],
    )
    for j, (res, yr) in enumerate(zip(results, yearly_tables, strict=True)):
        prod: Product = res["product"]
        f = res["frame"]
        x = pd.to_datetime(f["trade_date"])
        ax = fig.add_subplot(gs[0, j])
        fut, etf = f[f"fut_{rule}"], f["etf"]
        ax.plot(x, fut, color=THEME["amber"], lw=1.6, label=f"{prod.code} 滚动多头")
        ax.plot(x, etf, color=THEME["cyan"], lw=1.2, label=f"{prod.etf_name}（含分红）")
        ax.plot(x, f["index"], color=THEME["text3"], lw=0.9, label=f"{prod.index_name} 价格指数")
        ax.fill_between(x, etf, fut, where=fut >= etf, color=THEME["amber"], alpha=0.10, lw=0)
        ax.set_yscale("log")
        lo_y = float(min(fut.min(), etf.min(), f["index"].min()))
        hi_y = float(max(fut.max(), etf.max(), f["index"].max()))
        ticks = [
            t for t in (0.4, 0.5, 0.6, 0.8, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0) if lo_y * 0.9 <= t <= hi_y * 1.1
        ]
        ax.yaxis.set_major_locator(matplotlib.ticker.FixedLocator(ticks))
        ax.grid(True, lw=0.5)
        ax.xaxis.set_major_locator(mdates.YearLocator(base=2 if len(x) > 1500 else 1))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
        ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:.1f}"))
        ax.yaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
        cg_f, cg_e = cagr(fut, f["trade_date"]), cagr(etf, f["trade_date"])
        rel_dd = max_drawdown(fut / etf)
        ax.set_title(
            f"{prod.code}  vs  {prod.etf_name}   {f['trade_date'].iloc[0][:4]}–{f['trade_date'].iloc[-1][:4]}",
            loc="left",
            fontsize=11,
            color=THEME["text"],
        )
        ax.text(
            0.02,
            0.95,
            f"年化  期货 {cg_f * 100:+.1f}%   ETF {cg_e * 100:+.1f}%   超额 {(cg_f - cg_e) * 100:+.1f}%\n"
            f"最大回撤  期货 {max_drawdown(fut) * 100:.1f}%   ETF {max_drawdown(etf) * 100:.1f}%   "
            f"相对 ETF {rel_dd * 100:.1f}%",
            transform=ax.transAxes,
            fontsize=9.5,
            color=THEME["amber"],
            va="top",
            linespacing=1.6,
        )
        leg = ax.legend(loc="upper left", bbox_to_anchor=(0.005, 0.86), fontsize=8.5, frameon=False)
        for t in leg.get_texts():
            t.set_color(THEME["text2"])

        bx = fig.add_subplot(gs[1, j])
        ex = yr[f"excess_{rule}"] * 100
        colors = [THEME["up"] if v >= 0 else THEME["down"] for v in ex]
        xs = list(range(len(yr)))
        bars = bx.bar(xs, ex, color=colors, width=0.62)
        bx.set_xticks(xs, list(yr["year"]))
        for b, v, partial in zip(bars, ex, yr["partial"], strict=True):
            bx.text(
                b.get_x() + b.get_width() / 2,
                v + (0.4 if v >= 0 else -0.4),
                f"{v:+.1f}" + ("*" if partial else ""),
                ha="center",
                va="bottom" if v >= 0 else "top",
                fontsize=8,
                color=THEME["text2"],
            )
        bx.axhline(0, color=THEME["border"], lw=0.8)
        bx.grid(True, axis="y", lw=0.5)
        bx.set_title("逐年超额收益（期货 − ETF，%）", loc="left", fontsize=9.5, color=THEME["text2"])
        lo, hi = float(ex.min()), float(ex.max())
        bx.set_ylim(min(lo * 1.35, -1.5), max(hi * 1.25, 1.5))
        bx.tick_params(axis="x", labelsize=8)
    fig.text(
        0.04,
        0.02,
        f"* 不完整年度   {source}   历史回测不代表未来收益，不构成投资建议",
        fontsize=8,
        color=THEME["text3"],
    )
    fig.savefig(path, facecolor=THEME["bg"])
    plt.close(fig)


# ── main ─────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1] if __doc__ else None)
    ap.add_argument("--products", default="IC,IM")
    ap.add_argument("--rules", default="near,maxdisc")
    ap.add_argument("--roll-days", type=int, default=2)
    ap.add_argument("--end", default=datetime.now().strftime("%Y%m%d"))
    ap.add_argument("--out", default="docs/backtest")
    ap.add_argument("--chart-rule", default="near")
    ap.add_argument("--no-cash-interest", action="store_true")
    ap.add_argument("--raw-dir", default="", help="read vendor JSON dumps from here instead of calling Tushare")
    ap.add_argument("--write-nav", action="store_true", help="also write daily NAV CSVs")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    data: Data | LocalData
    if args.raw_dir:
        data = LocalData(Path(args.raw_dir), end=args.end)
    else:
        provider = TushareProvider(
            TushareConfig(
                cache_dir=Path(".index_pricing_cache"), cache_policy=CachePolicy(enabled=True, ttl_seconds=None)
            )
        )
        data = Data(provider, end=args.end)
    rules = [r.strip() for r in args.rules.split(",") if r.strip()]
    costs = Costs(cash_rate_scale=0.0 if args.no_cash_interest else 1.0)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    results, tables = [], []
    for code in [p.strip().upper() for p in args.products.split(",") if p.strip()]:
        res = run_product(data, PRODUCTS[code], rules, args.roll_days, costs)
        yr, stats = summarize(res, rules)
        results.append(res)
        tables.append(yr)
        f = res["frame"]
        keep = ["trade_date", *[f"fut_{r}" for r in rules], "etf", "index"]
        if args.write_nav:
            f[keep].to_csv(out / f"{code}_nav.csv", index=False, float_format="%.6f")
        yr.to_csv(out / f"{code}_yearly.csv", index=False, float_format="%.6f")
        stats.to_csv(out / f"{code}_stats.csv", index=False, float_format="%.6f")
        rolls = int(f["rolled_near"].sum()) if "rolled_near" in f else 0
        logger.info("%s %s..%s rolls(near)=%d", code, res["start"], res["end"], rolls)
    chart(results, tables, args.chart_rule, out / "basis_enhancement.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
