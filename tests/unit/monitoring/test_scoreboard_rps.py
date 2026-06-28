"""Unit tests for the scalar-bracket (crypto/weather) event-level scoring
primitives — Ranked Probability Score, top-1 hit, and the event-bootstrap CI
(ADR-021 PR-3). Hand-computed values lock the ordinal property that motivates
RPS over per-bracket Brier: a near-miss MUST score better than a far-miss.
"""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.monitoring.scoreboard_metrics import (
    bootstrap_mean_ci,
    ranked_probability_score,
    top1_hit,
)


class TestRankedProbabilityScore:
    def test_perfect_forecast_scores_zero(self):
        # All mass on the realized bracket → RPS 0.
        assert ranked_probability_score([0.0, 1.0, 0.0], 1) == pytest.approx(0.0)

    def test_hand_computed_middle(self):
        # p=[.2,.5,.3], realized=1: cdf_pred=[.2,.7], cdf_obs=[0,1] →
        # (.2)²+(.7-1)² = .04+.09 = .13 over (M-1)=2 → .065.
        assert ranked_probability_score([0.2, 0.5, 0.3], 1) == pytest.approx(0.065)

    def test_ordinal_near_miss_beats_far_miss(self):
        # THE property: mass on bracket 0; scoring a near vs far realized bracket.
        p = [0.8, 0.1, 0.1]
        correct = ranked_probability_score(p, 0)
        near = ranked_probability_score(p, 1)
        far = ranked_probability_score(p, 2)
        assert correct == pytest.approx(0.025)
        assert near == pytest.approx(0.325)
        assert far == pytest.approx(0.725)
        # lower-is-better: correct < near < far — per-bracket Brier CANNOT see this.
        assert correct < near < far

    def test_bounded_unit_interval(self):
        rng = np.random.RandomState(0)
        for _ in range(200):
            m = rng.randint(2, 12)
            p = rng.dirichlet(np.ones(m))
            r = rng.randint(0, m)
            rps = ranked_probability_score(p, r)
            assert rps is not None and 0.0 <= rps <= 1.0

    def test_normalizes_unnormalized_input(self):
        # Σp = 2.0 but proportions identical → same RPS as the normalized vector.
        assert ranked_probability_score([0.4, 1.0, 0.6], 1) == pytest.approx(
            ranked_probability_score([0.2, 0.5, 0.3], 1)
        )

    def test_degenerate_returns_none(self):
        assert ranked_probability_score([1.0], 0) is None  # M<2, no ordinal info
        assert ranked_probability_score([0.5, 0.5], 2) is None  # idx out of range
        assert ranked_probability_score([0.5, 0.5], -1) is None
        assert ranked_probability_score([0.0, 0.0], 0) is None  # zero mass
        assert ranked_probability_score([np.nan, 0.5], 0) is None


class TestTop1Hit:
    def test_argmax_matches_realized(self):
        assert top1_hit([0.1, 0.7, 0.2], 1) == 1.0

    def test_argmax_misses(self):
        assert top1_hit([0.1, 0.7, 0.2], 0) == 0.0
        assert top1_hit([0.1, 0.7, 0.2], 2) == 0.0

    def test_degenerate_returns_none(self):
        assert top1_hit([1.0], 0) is None
        assert top1_hit([0.5, 0.5], 5) is None


class TestBootstrapMeanCi:
    def test_brackets_the_mean(self):
        vals = np.array([0.05, 0.06, 0.04, 0.07, 0.05, 0.06, 0.05, 0.04])
        lo, hi = bootstrap_mean_ci(vals, bootstrap_n=500)
        assert lo is not None and hi is not None
        assert lo <= float(vals.mean()) <= hi

    def test_deterministic(self):
        vals = np.array([0.1, 0.2, 0.3, 0.15, 0.25])
        a = bootstrap_mean_ci(vals, bootstrap_n=300, seed=7)
        b = bootstrap_mean_ci(vals, bootstrap_n=300, seed=7)
        assert a == b

    def test_too_few_events_none(self):
        assert bootstrap_mean_ci(np.array([0.05])) == (None, None)
        assert bootstrap_mean_ci(np.array([])) == (None, None)
        # non-finite filtered out → only 1 valid → (None, None)
        assert bootstrap_mean_ci(np.array([0.05, np.nan])) == (None, None)
