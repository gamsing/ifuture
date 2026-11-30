from __future__ import annotations

import math

import pytest

from index_pricing.dividend_events import (
    AKSHARE_CASH_COLUMN,
    AKSHARE_COMMON_COLUMNS,
    normalize_akshare_fhps,
    normalize_akshare_fhps_detail,
)

pytestmark = pytest.mark.integration


def test_stock_fhps_em_schema_and_per_share_cash() -> None:
    """Live AKShare call (free, no token). Checks schema and the 每10股 -> per-share relationship only."""
    ak = pytest.importorskip("akshare")
    raw = ak.stock_fhps_em(date="20231231")
    assert raw is not None and not raw.empty
    for column in (*AKSHARE_COMMON_COLUMNS, "代码"):
        assert column in raw.columns
    events = normalize_akshare_fhps(raw, end_date="20231231")
    assert not events.empty
    assert events["ex_ann_date"].isna().all()
    by_code = {r["ts_code"]: r for r in events.to_dict("records")}
    checked = 0
    for r in raw.to_dict("records"):
        code = str(r["代码"]).zfill(6)
        raw_cash = r[AKSHARE_CASH_COLUMN]
        if raw_cash is None or (isinstance(raw_cash, float) and math.isnan(raw_cash)):
            continue
        for suffix in (".SH", ".SZ", ".BJ"):
            ev = by_code.get(code + suffix)
            if ev is not None and ev["div_proc"] not in ("不分配", "未通过", "停止实施"):
                assert math.isclose(ev["cash_div"] * 10.0, float(raw_cash), rel_tol=1e-9)
                checked += 1
                break
    assert checked > 0


def test_stock_fhps_detail_em_schema_without_code_column() -> None:
    """Constituent backfill path: per-stock detail frame has 报告期 and no 代码 column."""
    ak = pytest.importorskip("akshare")
    raw = ak.stock_fhps_detail_em(symbol="600000")
    assert raw is not None and not raw.empty
    for column in (*AKSHARE_COMMON_COLUMNS, "报告期"):
        assert column in raw.columns
    events = normalize_akshare_fhps_detail(raw, ts_code="600000")
    assert not events.empty
    assert (events["ts_code"] == "600000.SH").all()
    assert events["ex_ann_date"].isna().all()
    assert events["end_date"].notna().all()
