# ifuture · CFFEX Index Futures Monitor

[![License: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-f7a900)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-00d8ff)
![CFFEX IH IF IC IM](https://img.shields.io/badge/CFFEX-IH%20%C2%B7%20IF%20%C2%B7%20IC%20%C2%B7%20IM-909090)

**Self-hosted basis and annualized-discount monitor for CFFEX equity index futures, built for Chinese retail traders timing long futures entries. Your server, your token.**

[中文说明](README.md)

![ifuture dashboard (demo mode, synthetic quotes)](docs/screenshots/dashboard-demo.png)

<sub>Demo-mode screenshot: without a Tushare token the dashboard runs on synthetic quotes; add a token and the same page shows live data.</sub>

## 30-second quick start

### Local Python

```bash
git clone https://github.com/gamsing/ifuture.git
cd ifuture
python3 -m pip install -e .
python3 -m streamlit run monitor_ui.py
```

Open <http://localhost:8501>.

### Docker Compose

```bash
git clone https://github.com/gamsing/ifuture.git
cd ifuture
cp .env.example .env   # optional: add your own TUSHARE_TOKEN
docker compose up
```

Open <http://localhost:8501>. It starts without a `.env` file and goes straight into demo mode.

## What it does

Covers the four CFFEX equity index futures: `IH` SSE 50, `IF` CSI 300, `IC` CSI 500, `IM` CSI 1000.

| Status | Feature |
|---|---|
| **In the dashboard** | Snapshot of every listed contract: spot, futures, basis `F − S`, cost-of-carry fair value, deviation, deviation signal |
| | Deviation heatmap by product and contract |
| | Intraday deviation trace for one contract (needs a realtime token) |
| | Realtime data health; the token is shown only as present or absent |
| | Demo mode when no token is set |
| **In the engine and CLI, not yet in the dashboard** | Holiday-adjusted expiry: a 3rd-Friday holiday rolls to the next trading day |
| | Annualized basis and dividend-adjusted annualized basis, printed by `cffex-cli` |
| | Discrete dividend model: index points from constituent weights, ex-dates and announcement dates, with no look-ahead past the announcement date |
| | Dividend calendar: Tushare and AKShare dividend events stored in local SQLite; you populate it by calling the sync function |
| | `--dividend discrete` pricing: discrete dividends replace the TTM dividend yield, with labelled fallback when inputs are missing |
| | Basis-enhancement backtest scripts, see below |
| **Planned** | Historical percentile of the annualized discount, dividend calendar page, hedging cost calculator, daily AI commentary, FastAPI + Next.js mobile UI, token-free history snapshot |

CLI example (needs a Tushare token):

```bash
cffex-cli --contracts 2612,2703 --products IC,IM
```

## Basis-enhancement backtest

Hold rolled IC and IM front-month futures instead of the 500 and 1000 ETFs: 1x notional, rolled to the next month two trading days before expiry.

![Basis enhancement backtest: rolled futures vs ETF](docs/screenshots/basis_enhancement.png)

The chart is the close-price approximation. The table also shows the account-level precise version, which trades whole lots, marks to the exchange settlement price, keeps 30% of notional in the futures account and parks the rest in a money-market fund. It is more conservative.

| To 2026-10-28 | IC vs 500 ETF (from 2015-04) | IM vs 1000 ETF (from 2022-07) |
|---|---|---|
| Approximate, annual excess | +12.7% | +10.3% |
| **Precise, annual excess** | **+11.2%** | **+9.6%** |
| Precise, futures max drawdown | −47.5% | −35.9% |
| Precise, ETF max drawdown | −63.3% | −41.5% |
| Precise, max drawdown relative to ETF | −9.1% | −2.9% |

Before reading these numbers:

- **This is a backtest, not live trading.**
- **Where the excess comes from**: a futures holder gives up constituent dividends and earns interest on idle cash, and in China the two roughly cancel. The excess is therefore close to the part of the discount above carry cost, which is the premium paid by hedgers.
- **IC's excess is concentrated in 2015 and 2016**, when trading restrictions produced extreme discounts that are unlikely to repeat. From 2017 on it averages about 9% a year, and only about 2% in 2022 and 2023.
- **Index downside is fully kept**: the rolled futures still drew down about 48%, only somewhat less than the ETF.
- **Limits of the precise version**: most rolls still fill at the daily close rather than a minute bar, and the margin and open-limit schedule is an approximation.

To run them (needs a Tushare token; minute fills in the precise version also need minute-data access). The results above came from Tushare data exported to local files (`--raw-dir`); the direct-Tushare path has not yet been run end to end, so watch for errors on the first run:

```bash
python -m scripts.backtest_basis_enhancement --end 20261028 --out docs/backtest
python -m scripts.backtest_basis_precise --products IC,IM --end 20261028 --out docs/backtest
```

Year-by-year numbers are in the CSV files under [docs/backtest](docs/backtest).

## Tushare token

Realtime data and the backtests use your own Tushare Pro token: <https://tushare.pro/register>

- Realtime endpoints such as `rt_idx_min` and `rt_fut_min` generally need 5000+ points; historical minute data usually needs a separate subscription.
- Demo mode shows the full dashboard without a token.
- The repository ships no token. `.env`, caches, SQLite files and raw Tushare data stay local and must not be committed.

## Architecture

```mermaid
flowchart LR
    TS["Tushare (your own token)<br/>daily · minute · index weights · dividends"] --> Engine["Pricing engine<br/>cost of carry FV = S·e^((r−q)T)"]
    AK["AKShare dividends (no token)"] --> Cal["dividend_calendar<br/>local SQLite"]
    TS --> Cal
    Cal --> Div["Discrete dividend model q_eff"]
    Div --> Engine
    Engine --> UI["Streamlit dashboard"]
    Engine --> CLI["cffex-cli"]
    Engine -. planned .-> API["FastAPI + Next.js"]
```

Fair value is always `FV = S · e^((r − q)T)`; the dividend model only decides `q`.

## Development

```bash
python3 -m pip install -e ".[dev]"
python3 -m pytest              # integration tests that hit the network are skipped by default
python3 scripts/check_secrets.py
```

## Roadmap

- [x] Publish-readiness: `.gitignore`, `.env.example`, pre-commit secret scanning
- [x] Holiday-adjusted expiry wired into the pricing engine
- [x] Discrete dividend model, dividend calendar and `discrete` pricing mode
- [x] Basis-enhancement backtest: close-price approximation and account-level precise version
- [ ] Dividend calendar backfill script, and `discrete` mode in the dashboard
- [ ] Historical percentile of the annualized discount
- [ ] Dividend calendar page, hedging cost calculator, daily AI commentary
- [ ] Token-free history snapshot
- [ ] FastAPI + Next.js mobile-first UI
- [ ] Package move to `src/ifuture/`

## Disclaimer

This is an analytics tool, not investment advice. Backtest results do not predict future returns. Users in mainland China should read the futures risk disclosure statement and confirm their own trading permissions and risk tolerance before use.

## License

[GPL-3.0](LICENSE)
