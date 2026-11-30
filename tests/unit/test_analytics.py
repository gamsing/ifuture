from __future__ import annotations

from datetime import date

import pytest

from index_pricing.analytics import CostOfCarryPricer, TimeToMaturity
from index_pricing.models import PricingInputs


def test_golden_cost_of_carry() -> None:
    pi = PricingInputs(date(2026, 1, 1), S=4000.0, F=4030.0, r=0.02, q=0.015, T=0.25)
    res = CostOfCarryPricer().price(pi, threshold=0.005)
    # Exact: 4000 * exp(0.005 * 0.25) = 4005.0031; CLAUDE.md quotes these rounded.
    assert res.FV == pytest.approx(4005.003, abs=1e-3)
    assert res.deviation == pytest.approx(0.00624, abs=1e-5)
    assert res.signal == -1


def test_expiry_day_reports_real_basis_not_zero() -> None:
    # On delivery day T == 0: FV == S, but F - S is still a real basis.
    pi = PricingInputs(date(2026, 9, 18), S=4000.0, F=3980.0, r=0.02, q=0.015, T=0.0)
    res = CostOfCarryPricer().price(pi, threshold=0.001)
    assert res.FV == 4000.0
    assert res.deviation == pytest.approx(-0.005)
    assert res.signal == 1
    # Implied rates are undefined at T == 0; they echo the inputs instead of exploding.
    assert res.implied_q == 0.015
    assert res.implied_r == 0.02


def test_compute_t_clamps_negative() -> None:
    days, T = TimeToMaturity.compute_T(date(2026, 9, 20), date(2026, 9, 18))
    assert days == 0 and T == 0.0
    days, T = TimeToMaturity.compute_T(date(2026, 8, 19), date(2026, 9, 18))
    assert days == 30 and T == pytest.approx(30 / 365)
