from __future__ import annotations

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class IndexSpec:
    product: str
    spot_code: str
    weight_code: str
    multiplier: float


@dataclass(frozen=True)
class ContractSpec:
    """
    Contract identified by year-month.

    Supports:
    - "2609" (YYMM)
    - "202609" (YYYYMM)
    """

    product: str
    year_month: str  # YYMM
    expiry_date: date

    @property
    def yymm(self) -> str:
        ym = self.year_month.strip()
        if len(ym) == 4 and ym.isdigit():
            return ym
        if len(ym) == 6 and ym.isdigit():
            # YYYYMM -> YYMM
            return ym[2:]
        raise ValueError(f"Unsupported year_month: {self.year_month!r} (expected YYMM or YYYYMM)")

    @property
    def year(self) -> int:
        ym = self.year_month.strip()
        if len(ym) == 6 and ym.isdigit():
            return int(ym[:4])
        if len(ym) == 4 and ym.isdigit():
            # Interpret as 20YYMM
            return 2000 + int(ym[:2])
        raise ValueError(f"Unsupported year_month: {self.year_month!r}")

    @property
    def month(self) -> int:
        ym = self.year_month.strip()
        if len(ym) == 6 and ym.isdigit():
            return int(ym[4:6])
        if len(ym) == 4 and ym.isdigit():
            return int(ym[2:4])
        raise ValueError(f"Unsupported year_month: {self.year_month!r}")


@dataclass(frozen=True)
class PricingInputs:
    asof_date: date
    S: float
    F: float
    r: float
    q: float
    T: float


@dataclass(frozen=True)
class DividendDiagnostics:
    """
    What the discrete-dividend path did for one contract. Unrounded.

    action: "use_q" | "fallback" | "non_positive_tenor"
    quality: "ok" | "fallback_dv_ttm" | "non_positive_tenor"
    fallback_reason: no_weights | weight_sum | no_closes | no_events | no_event_provider | None
    div_points: confirmed index points in (asof, expiry] (not present value)
    """

    action: str
    quality: str
    fallback_reason: str | None
    q_disc: float | None
    div_points: float | None
    div_points_predicted: float | None
    div_points_unscheduled: float | None
    ann_basis: float | None
    ann_basis_dvadj: float | None
    q_gap: float | None
    n_lookahead_dropped: int | None


@dataclass(frozen=True)
class PricingResult:
    FV: float
    deviation: float
    signal: int  # 1 long, -1 short, 0 neutral
    inputs: PricingInputs
    implied_q: float
    implied_r: float
    dividends: DividendDiagnostics | None = None
