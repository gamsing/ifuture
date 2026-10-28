from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Protocol

import pandas as pd

from .models import IndexSpec


class MarketDataProvider(Protocol):
    def get_spot_close(self, asof: date, spot_code: str) -> float: ...
    def get_fut_close(self, asof: date, fut_code: str) -> float: ...


class RateProvider(Protocol):
    def get_shibor_rate(self, asof: date, days_to_expiry: int) -> float: ...


class DividendYieldProvider(Protocol):
    def get_dividend_yield(self, asof: date, index: IndexSpec, expiry_date: date) -> float: ...


class DividendEventProvider(Protocol):
    """Per-stock cash dividend events shaped for ``index_pricing.dividends.contract_dividend_yield``."""

    def get_dividend_events(
        self,
        *,
        ts_codes: Sequence[str] | None = None,
        end_date_from: date | None = None,
        end_date_to: date | None = None,
    ) -> pd.DataFrame: ...
