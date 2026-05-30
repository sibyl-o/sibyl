"""Tests for the shared return-series stats (MEDIUM-2 consolidation).

Pins the canonical Sortino contract that the dashboard card, risk page, and
Grafana scrape all now delegate to: target downside deviation with the
full-N denominator, None (never inf/nan) when undefined, and explicit
annualization / min-obs knobs.
"""

from __future__ import annotations

import math

from sibyl.monitoring.return_stats import (
    downside_deviation,
    returns_from_equity,
    sortino_ratio,
)


class TestReturnsFromEquity:
    def test_basic(self):
        assert returns_from_equity([100, 110, 99]) == [0.1, (99 - 110) / 110]

    def test_skips_nonpositive_base(self):
        # prior <= 0 can't form a return; that step is dropped.
        assert returns_from_equity([0, 100, 110]) == [0.1]

    def test_too_short(self):
        assert returns_from_equity([100]) == []


class TestDownsideDeviation:
    def test_full_n_denominator(self):
        # returns: +0.1, -0.2, +0.05 → only -0.2 contributes;
        # dd = sqrt(0.04 / 3), NOT sqrt(0.04 / 1) (the old negatives-only mean).
        returns = [0.1, -0.2, 0.05]
        assert downside_deviation(returns) == math.sqrt(0.04 / 3)

    def test_no_downside_is_zero(self):
        assert downside_deviation([0.1, 0.2, 0.3]) == 0.0

    def test_empty_is_zero(self):
        assert downside_deviation([]) == 0.0


class TestSortinoRatio:
    def test_uses_full_n_denominator(self):
        returns = [0.1, -0.2, 0.05]
        mean = sum(returns) / 3
        dd = math.sqrt(0.04 / 3)
        assert sortino_ratio(returns, periods_per_year=1.0, min_obs=2) == mean / dd

    def test_annualization_scales_by_sqrt(self):
        returns = [0.1, -0.2, 0.05]
        base = sortino_ratio(returns, periods_per_year=1.0, min_obs=2)
        ann = sortino_ratio(returns, periods_per_year=252.0, min_obs=2)
        assert ann == base * math.sqrt(252.0)

    def test_none_when_no_downside(self):
        assert sortino_ratio([0.1, 0.2, 0.3], min_obs=2) is None

    def test_none_below_min_obs(self):
        assert sortino_ratio([0.1, -0.2], min_obs=30) is None

    def test_none_on_empty(self):
        assert sortino_ratio([], min_obs=2) is None

    def test_never_returns_inf_or_nan(self):
        # All-positive (would be +inf under naive division) → None.
        result = sortino_ratio([0.01] * 40, periods_per_year=252.0, min_obs=30)
        assert result is None

    def test_small_n_guard_matches_risk_page(self):
        # The risk page requires N>=30 (the 16-point Sortino=2008 bug).
        returns = [0.01, -0.02] * 8  # 16 obs
        assert sortino_ratio(returns, periods_per_year=252.0, min_obs=30) is None
        returns_30 = [0.01, -0.02] * 15  # 30 obs
        assert sortino_ratio(returns_30, periods_per_year=252.0, min_obs=30) is not None
