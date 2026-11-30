# ifuture · 股指期货监控器

[![License: GPL-3.0](https://img.shields.io/badge/license-GPL--3.0-f7a900)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-00d8ff)
![CFFEX IH IF IC IM](https://img.shields.io/badge/CFFEX-IH%20%C2%B7%20IF%20%C2%B7%20IC%20%C2%B7%20IM-909090)

**中金所股指期货基差与年化贴水监控，服务国内散户的多头入场决策。自己部署，自己掌控 token。**

[English](README.en.md)

![ifuture 仪表盘（演示模式，合成行情）](docs/screenshots/dashboard-demo.png)

<sub>上图为演示模式截图：未配置 Tushare token 时自动使用合成行情，填入 token 后同一界面换成真实行情。</sub>

## 30 秒快速开始

### 本地 Python

```bash
git clone https://github.com/gamsing/ifuture.git
cd ifuture
python3 -m pip install -e .
python3 -m streamlit run monitor_ui.py
```

浏览器打开 <http://localhost:8501>。

### Docker Compose

```bash
git clone https://github.com/gamsing/ifuture.git
cd ifuture
cp .env.example .env   # 可选：填入自己的 TUSHARE_TOKEN
docker compose up
```

浏览器打开 <http://localhost:8501>。没有 `.env` 也能启动，会直接进入演示模式。

## 它能做什么

覆盖中金所四个股指期货品种：`IH` 上证 50、`IF` 沪深 300、`IC` 中证 500、`IM` 中证 1000。

| 状态 | 功能 |
|---|---|
| **仪表盘已有** | 四个品种所有在市合约的快照：现货、期货、基差 `F − S`、持有成本理论价、偏离度、偏离信号 |
| | 品种 × 合约的偏离度热力图 |
| | 单合约盘中偏离轨迹（需要实时 token） |
| | 实时数据健康状态，token 只显示有或无，不显示任何字符 |
| | 无 token 时的演示模式 |
| **引擎和命令行已有，界面未接入** | 节假日顺延的交割日：第三个周五遇假期顺延到下一交易日 |
| | 年化基差和分红调整年化基差，命令行 `cffex-cli` 输出这两列 |
| | 离散分红模型：按成分股权重、除息日和公告日算出合约期内的分红点数，公告日之前的信息不会被提前使用 |
| | 分红日历：Tushare 和 AKShare 分红数据写入本地 SQLite，需要自己调用同步函数填充 |
| | `--dividend discrete` 模式：用离散分红代替 TTM 股息率给合约定价，缺数据时回退并打标签 |
| | 贴水增强回测脚本，见下一节 |
| **计划中** | 年化贴水的历史分位、分红日历页面、套保成本计算器、每日 AI 解读、FastAPI + Next.js 移动端界面、免 token 的历史快照数据包 |

命令行示例（需要 Tushare token）：

```bash
cffex-cli --contracts 2612,2703 --products IC,IM
```

## 贴水增强回测

用 IC、IM 当月合约滚动多头代替 500ETF、1000ETF，1 倍名义敞口，到期前 2 个交易日移到次月。

![贴水增强回测：期货滚动多头 vs ETF](docs/screenshots/basis_enhancement.png)

上图是收盘价近似版。下表同时列出账户级精确版，它按整手交易、结算价逐日盯市、期货账户留名义 30% 的资金，其余资金买货币基金，结果更保守。

| 截至 2026-10-28 | IC vs 500ETF（2015-04 起） | IM vs 1000ETF（2022-07 起） |
|---|---|---|
| 近似版年化超额 | +12.7% | +10.3% |
| **精确版年化超额** | **+11.2%** | **+9.6%** |
| 精确版期货最大回撤 | −47.5% | −35.9% |
| 精确版 ETF 最大回撤 | −63.3% | −41.5% |
| 精确版相对 ETF 最大回撤 | −9.1% | −2.9% |

读这组数字前请先看这几点：

- **这是回测，不是实盘。**
- **超额从哪来**：期货多头少拿成分股分红、多拿闲置资金利息，两者在 A 股大体相抵。所以超额基本等于贴水中超出持有成本的那部分，也就是对冲盘付出的溢价。
- **IC 的超额集中在 2015、2016 年**，那两年是限制交易期间的极端贴水，难以复制。2017 年以后年均约 9% 到 10%，2022、2023 年只有 2% 左右。
- **指数下跌的风险一点没少**：期货滚动的最大回撤仍接近 −48%，只是比 ETF 好一些。
- **精确版的局限**：多数移仓仍按日收盘价成交，没有用分钟价；保证金率和开仓手数限制是近似的历史时间表。

运行方式（需要 Tushare token；精确版的分钟成交还需要分钟数据权限）。上面的结果是用导出到本地的 Tushare 数据跑的（`--raw-dir`），直连 Tushare 的路径还没有完整跑通过，第一次运行请留意报错：

```bash
python -m scripts.backtest_basis_enhancement --end 20261028 --out docs/backtest
python -m scripts.backtest_basis_precise --products IC,IM --end 20261028 --out docs/backtest
```

逐年数字在 [docs/backtest](docs/backtest) 目录的 CSV 里。

## Tushare token

实时分钟数据和回测都用你自己的 Tushare Pro token：<https://tushare.pro/register>

- 实时接口 `rt_idx_min`、`rt_fut_min` 一般需要 5000 积分以上；分钟历史数据通常需要单独开通权限。
- 没有 token 也能用演示模式看完整界面。
- 仓库不内置任何 token。`.env`、缓存、SQLite 数据库和 Tushare 原始数据都只留在本地，不要提交。

## 架构

```mermaid
flowchart LR
    TS["Tushare（用户自己的 token）<br/>日线 · 分钟 · 指数权重 · 分红"] --> Engine["定价引擎<br/>持有成本 FV = S·e^((r−q)T)"]
    AK["AKShare 分红送配（免 token）"] --> Cal["dividend_calendar<br/>本地 SQLite"]
    TS --> Cal
    Cal --> Div["离散分红模型 q_eff"]
    Div --> Engine
    Engine --> UI["Streamlit 仪表盘"]
    Engine --> CLI["cffex-cli 命令行"]
    Engine -. 计划 .-> API["FastAPI + Next.js"]
```

理论价公式始终是 `FV = S · e^((r − q)T)`，分红模型只决定其中的 `q`。

## 目录结构

```text
.
├── index_pricing/
│   ├── engine.py            # 定价引擎、批量定价、实时监控
│   ├── analytics.py         # 持有成本定价、剩余期限
│   ├── calendars.py         # 交易日历、节假日顺延交割日
│   ├── dividends.py         # 离散分红模型、年化基差
│   ├── dividend_events.py   # 分红事件：Tushare / AKShare / 本地
│   ├── local_store.py       # SQLite 本地存储
│   ├── providers.py         # Tushare 数据适配
│   └── cli.py               # cffex-cli 命令行
├── monitor_ui.py            # Streamlit 仪表盘
├── realtime_adapter.py      # 实时分钟数据适配
├── scripts/                 # 回测脚本、本地 secret 扫描
├── tests/unit/              # 单元测试（全部用合成数据，不联网）
└── docs/                    # 截图、回测结果
```

## 开发

```bash
python3 -m pip install -e ".[dev]"
python3 -m pytest              # 默认跳过需要联网的集成测试
python3 scripts/check_secrets.py
```

## 路线图

- [x] 公开仓库前的安全清理：`.gitignore`、`.env.example`、pre-commit secret 扫描
- [x] 节假日顺延的交割日接入定价引擎
- [x] 离散分红模型、分红日历和 `discrete` 定价模式
- [x] 贴水增强回测：收盘价近似版和账户级精确版
- [ ] 分红日历回填脚本，把 `discrete` 模式接进仪表盘
- [ ] 年化贴水的历史分位
- [ ] 分红日历页面、套保成本计算器、每日 AI 解读
- [ ] 免 token 的历史快照数据包
- [ ] FastAPI + Next.js 移动优先界面
- [ ] 包名迁移到 `src/ifuture/`

## 免责声明

本项目是行情分析工具，不构成任何投资建议、交易建议或收益承诺。回测结果不代表未来收益。中国境内用户使用前请阅读期货风险揭示书，并确认自己的交易权限和风险承受能力。

## 许可证

[GPL-3.0](LICENSE)
