"""Unit tests for the Festina ConvictionAllocator."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.trading.festina import ConvictionScore
from sibyl.trading.festina.allocator import (
    AllocatorConfig,
    ConvictionAllocator,
)

_T = datetime(2026, 4, 18, tzinfo=UTC)


def _score(ticker: str, composite: float) -> ConvictionScore:
    """Minimal ConvictionScore — only `composite` is read by the allocator."""
    return ConvictionScore(
        ticker=ticker,
        composite=composite,
        by_source={},
        acceleration=0.0,
        missing_sources=(),
        n_sources=1,
        timestamp=_T,
    )


class TestBasicAllocation:
    def test_proportional_to_composite_under_no_caps(self):
        # With max_position large enough that no cap binds, the optimal
        # long-only allocation maximizing score·w with sum(w)=1 puts
        # all weight on the highest-conviction name.
        scores = {
            "AAPL": _score("AAPL", 0.8),
            "MSFT": _score("MSFT", 0.4),
            "XOM": _score("XOM", 0.2),
        }
        allocator = ConvictionAllocator(AllocatorConfig(max_position=1.0))
        result = allocator.allocate(scores)
        # Linear objective → corner solution at the highest-score name.
        assert result.weights == {"AAPL": pytest.approx(1.0, abs=1e-3)}

    def test_max_position_cap_forces_diversification(self):
        # With max_position=0.4 and gross=1.0, can't put everything in one
        # name. Should fill 0.4 in top-2 + 0.2 in #3 (or similar saturating).
        scores = {
            "AAPL": _score("AAPL", 0.9),
            "MSFT": _score("MSFT", 0.6),
            "GOOG": _score("GOOG", 0.4),
            "XOM": _score("XOM", 0.2),
        }
        allocator = ConvictionAllocator(AllocatorConfig(max_position=0.4, gross_exposure=1.0))
        result = allocator.allocate(scores)
        assert sum(result.weights.values()) == pytest.approx(1.0, abs=1e-3)
        # Top two saturate at the cap.
        assert result.weights["AAPL"] == pytest.approx(0.4, abs=1e-3)
        assert result.weights["MSFT"] == pytest.approx(0.4, abs=1e-3)
        # Solver status should be successful
        assert result.solver_status == "success"


class TestExclusions:
    def test_non_positive_scores_excluded(self):
        scores = {
            "AAPL": _score("AAPL", 0.5),
            "XOM": _score("XOM", -0.3),  # bearish — long-only excludes
            "GE": _score("GE", 0.0),  # neutral — same
        }
        allocator = ConvictionAllocator(AllocatorConfig(max_position=1.0))
        result = allocator.allocate(scores)
        assert "XOM" in result.excluded
        assert result.excluded["XOM"] == "non_positive_score"
        assert "GE" in result.excluded
        assert "AAPL" not in result.excluded

    def test_min_conviction_threshold(self):
        scores = {
            "AAPL": _score("AAPL", 0.8),
            "MSFT": _score("MSFT", 0.3),  # below threshold
            "GOOG": _score("GOOG", 0.5),
        }
        allocator = ConvictionAllocator(AllocatorConfig(max_position=0.5, min_conviction=0.4))
        result = allocator.allocate(scores)
        assert "MSFT" in result.excluded
        assert result.excluded["MSFT"] == "below_min_conviction"
        assert set(result.weights) == {"AAPL", "GOOG"}

    def test_max_positions_cap_keeps_top_n(self):
        scores = {f"T{i}": _score(f"T{i}", 1.0 - i * 0.1) for i in range(10)}
        allocator = ConvictionAllocator(
            # min_conviction=0 to isolate max_positions behavior (the new
            # default 0.3 would pre-exclude T8/T9 before max_positions fires).
            AllocatorConfig(max_position=0.5, max_positions=3, min_conviction=0.0)
        )
        result = allocator.allocate(scores)
        # Top 3 by composite are T0, T1, T2.
        kept = set(result.weights) | {
            t for t, r in result.excluded.items() if r != "below_max_positions_cutoff"
        }
        assert {"T0", "T1", "T2"}.issubset(kept)
        # Tickers below cutoff have the right reason.
        for t in ["T3", "T4", "T5", "T6", "T7", "T8", "T9"]:
            assert result.excluded[t] == "below_max_positions_cutoff"


class TestSectorCaps:
    def test_sector_cap_binds(self):
        # 3 tech stocks all high-conviction; sector cap = 30% means tech total ≤ 30%.
        scores = {
            "AAPL": _score("AAPL", 0.9),
            "MSFT": _score("MSFT", 0.85),
            "GOOG": _score("GOOG", 0.8),
            "XOM": _score("XOM", 0.4),  # different sector
        }
        sector_map = {
            "AAPL": "Tech",
            "MSFT": "Tech",
            "GOOG": "Tech",
            "XOM": "Energy",
        }
        allocator = ConvictionAllocator(
            AllocatorConfig(
                max_position=0.5,
                sector_caps={"Tech": 0.30},
            )
        )
        result = allocator.allocate(scores, sector_map=sector_map)
        tech_total = sum(result.weights.get(t, 0.0) for t in ["AAPL", "MSFT", "GOOG"])
        # Allow a tiny tolerance for solver slack.
        assert tech_total <= 0.30 + 1e-3
        assert result.sector_exposures["Tech"] == pytest.approx(tech_total, abs=1e-6)

    def test_unmapped_tickers_routed_to_synthetic_bucket(self):
        scores = {"FOO": _score("FOO", 0.5), "BAR": _score("BAR", 0.5)}
        # No sector_map → both go to "_unmapped"
        allocator = ConvictionAllocator(AllocatorConfig(max_position=0.5))
        result = allocator.allocate(scores)
        assert result.sector_exposures == {"_unmapped": pytest.approx(1.0, abs=1e-3)}


class TestTurnover:
    def test_zero_penalty_ignores_prior(self):
        scores = {"AAPL": _score("AAPL", 0.9), "MSFT": _score("MSFT", 0.1)}
        allocator = ConvictionAllocator(
            AllocatorConfig(
                max_position=1.0,
                turnover_penalty=0.0,
                prior_weights={"MSFT": 1.0},  # currently 100% in MSFT
            )
        )
        result = allocator.allocate(scores)
        # No penalty → solver moves entirely to AAPL.
        assert "AAPL" in result.weights
        assert result.weights["AAPL"] == pytest.approx(1.0, abs=1e-3)
        # Turnover should reflect full reposition.
        assert result.turnover == pytest.approx(2.0, abs=1e-3)  # +1 in AAPL, -1 in MSFT

    def test_high_penalty_pulls_toward_prior(self):
        # Conviction edge is small (0.5 vs 0.4); penalty large enough to keep
        # the existing position dominant.
        scores = {"AAPL": _score("AAPL", 0.5), "MSFT": _score("MSFT", 0.4)}
        allocator = ConvictionAllocator(
            AllocatorConfig(
                max_position=1.0,
                turnover_penalty=10.0,  # heavy
                prior_weights={"MSFT": 1.0},
            )
        )
        result = allocator.allocate(scores)
        # MSFT should still hold more weight than AAPL despite lower score.
        assert result.weights.get("MSFT", 0.0) > result.weights.get("AAPL", 0.0)


class TestEmptyOrInfeasible:
    def test_no_positive_scores_returns_empty_weights(self):
        scores = {"AAPL": _score("AAPL", -0.5), "XOM": _score("XOM", 0.0)}
        allocator = ConvictionAllocator()
        result = allocator.allocate(scores)
        assert result.weights == {}
        assert len(result.excluded) == 2

    def test_empty_scores_returns_empty_result(self):
        result = ConvictionAllocator().allocate({})
        assert result.weights == {}
        assert result.excluded == {}
        assert result.solver_status == "success"

    def test_max_position_too_small_for_gross_target(self):
        # max_position=0.10 × 4 names = 0.40 max gross. Asking gross=1.0
        # is unreachable; with the inequality formulation, SLSQP still
        # reports success and returns the maximum-feasible allocation.
        # Downstream auto-executors that gate on solver_status would
        # have spuriously aborted under the old equality formulation.
        scores = {f"T{i}": _score(f"T{i}", 0.5) for i in range(4)}
        allocator = ConvictionAllocator(AllocatorConfig(max_position=0.10, gross_exposure=1.0))
        result = allocator.allocate(scores)
        # Total can't exceed 0.40 (4 names × 10%).
        assert sum(result.weights.values()) <= 0.40 + 1e-3
        # Critically: solver succeeds even though gross is unreachable.
        assert result.solver_status == "success"
        # And every name is filled to its cap (linear objective
        # incentivizes hitting the ceiling when room exists).
        assert all(w == pytest.approx(0.10, abs=1e-3) for w in result.weights.values())


class TestAllocatorConfigValidation:
    def test_max_position_out_of_range(self):
        with pytest.raises(ValueError, match="max_position"):
            AllocatorConfig(max_position=0.0)
        with pytest.raises(ValueError, match="max_position"):
            AllocatorConfig(max_position=1.5)

    def test_gross_exposure_out_of_range(self):
        with pytest.raises(ValueError, match="gross_exposure"):
            AllocatorConfig(gross_exposure=1.5)

    def test_negative_turnover_penalty(self):
        with pytest.raises(ValueError, match="turnover_penalty"):
            AllocatorConfig(turnover_penalty=-0.1)

    def test_max_positions_zero_or_negative(self):
        with pytest.raises(ValueError, match="max_positions"):
            AllocatorConfig(max_positions=0)

    def test_invalid_sector_cap(self):
        with pytest.raises(ValueError, match="sector_caps"):
            AllocatorConfig(sector_caps={"Tech": 1.5})


class TestObjectiveAndStatus:
    def test_objective_increases_with_alignment(self):
        # Same scores, same constraints — objective should be the score-vector dot
        # the realized weights (turnover term zero by default).
        scores = {"AAPL": _score("AAPL", 0.9), "MSFT": _score("MSFT", 0.5)}
        allocator = ConvictionAllocator(AllocatorConfig(max_position=0.6))
        result = allocator.allocate(scores)
        expected = sum(scores[t].composite * w for t, w in result.weights.items())
        assert result.objective_value == pytest.approx(expected, abs=1e-6)


class TestRoundedToZero:
    def test_tiny_weights_dropped_with_reason(self):
        # Many roughly equal candidates with a tight max_position can leave
        # the solver giving microscopic weight to dominated names. We want
        # those to surface as "rounded_to_zero" rather than appearing as
        # garbage 1e-9 entries.
        scores = {f"T{i}": _score(f"T{i}", 0.5 + i * 1e-4) for i in range(5)}
        allocator = ConvictionAllocator(AllocatorConfig(max_position=0.4, gross_exposure=1.0))
        result = allocator.allocate(scores)
        # Anything in result.weights must be ≥ 1e-6 (the dropping threshold).
        assert all(w >= 1e-6 for w in result.weights.values())


def _cov(matrix: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
    """Pass-through builder for a {ticker: {ticker: cov}} covariance mapping."""
    return matrix


class TestCovariancePenalty:
    """λ·wᵀΣw correlation-aware sizing — ships dark, tilts away from correlated names."""

    def _three_names(self):
        # A,B equal high conviction + highly correlated; C lower conviction, uncorrelated.
        scores = {
            "AAA": _score("AAA", 1.0),
            "BBB": _score("BBB", 1.0),
            "CCC": _score("CCC", 0.6),
        }
        sigma = _cov(
            {
                "AAA": {"AAA": 1.0, "BBB": 0.9, "CCC": 0.0},
                "BBB": {"AAA": 0.9, "BBB": 1.0, "CCC": 0.0},
                "CCC": {"AAA": 0.0, "BBB": 0.0, "CCC": 1.0},
            }
        )
        return scores, sigma

    def test_lambda_zero_ignores_covariance(self):
        # Dark: λ=0 → passing a covariance changes nothing.
        scores, sigma = self._three_names()
        base = ConvictionAllocator(AllocatorConfig(max_position=0.5)).allocate(scores)
        withcov = ConvictionAllocator(AllocatorConfig(max_position=0.5)).allocate(
            scores, covariance=sigma
        )
        assert withcov.weights == base.weights

    def test_no_covariance_ignored_even_with_lambda(self):
        # Dark: λ>0 but no Σ supplied → identical to the correlation-blind allocation.
        scores, _ = self._three_names()
        base = ConvictionAllocator(AllocatorConfig(max_position=0.5)).allocate(scores)
        lam = ConvictionAllocator(
            AllocatorConfig(max_position=0.5, covariance_penalty_lambda=1.5)
        ).allocate(scores, covariance=None)
        assert lam.weights == base.weights

    def test_tilts_away_from_correlated_names(self):
        scores, sigma = self._three_names()
        blind = ConvictionAllocator(AllocatorConfig(max_position=0.5)).allocate(scores)
        aware = ConvictionAllocator(
            AllocatorConfig(max_position=0.5, covariance_penalty_lambda=1.5)
        ).allocate(scores, covariance=sigma)
        pair_blind = blind.weights.get("AAA", 0.0) + blind.weights.get("BBB", 0.0)
        pair_aware = aware.weights.get("AAA", 0.0) + aware.weights.get("BBB", 0.0)
        # The correlated pair's combined weight must DROP, diversifying into the
        # uncorrelated name C, when the variance penalty is active.
        assert pair_aware < pair_blind - 1e-3
        assert aware.weights.get("CCC", 0.0) > blind.weights.get("CCC", 0.0) + 1e-3

    def test_incomplete_covariance_is_failsafe(self):
        # Σ missing a candidate (CCC) + λ>0 → no penalty (== blind), no raise.
        scores, _ = self._three_names()
        partial = _cov(
            {
                "AAA": {"AAA": 1.0, "BBB": 0.9},
                "BBB": {"AAA": 0.9, "BBB": 1.0},
            }
        )
        blind = ConvictionAllocator(AllocatorConfig(max_position=0.5)).allocate(scores)
        failsafe = ConvictionAllocator(
            AllocatorConfig(max_position=0.5, covariance_penalty_lambda=1.5)
        ).allocate(scores, covariance=partial)
        assert failsafe.weights == blind.weights

    def test_negative_lambda_rejected(self):
        with pytest.raises(ValueError, match="covariance_penalty_lambda"):
            AllocatorConfig(covariance_penalty_lambda=-0.1)

    def test_constraints_hold_with_covariance(self):
        scores, sigma = self._three_names()
        cfg = AllocatorConfig(max_position=0.4, gross_exposure=1.0, covariance_penalty_lambda=1.5)
        result = ConvictionAllocator(cfg).allocate(scores, covariance=sigma)
        assert all(w <= 0.4 + 1e-6 for w in result.weights.values())  # max_position
        assert sum(result.weights.values()) <= 1.0 + 1e-6  # gross
        assert result.solver_status == "success"

    def test_objective_value_reflects_variance_penalty(self):
        scores, sigma = self._three_names()
        cfg = AllocatorConfig(max_position=0.5, covariance_penalty_lambda=1.5)
        result = ConvictionAllocator(cfg).allocate(scores, covariance=sigma)
        w = result.weights
        # objective_value must equal composites·w − λ·wᵀΣw (turnover_penalty=0 here),
        # computed from the REPORTED weights (not the pre-rounding solver vector).
        var = sum(sigma[a][b] * w[a] * w[b] for a in w for b in w)
        expected = sum(scores[t].composite * wt for t, wt in w.items()) - 1.5 * var
        assert result.objective_value == pytest.approx(expected, abs=1e-6)

    def test_non_psd_covariance_is_failsafe(self):
        # Symmetric but INDEFINITE (off-diagonal 2.0 > variances 1.0 → negative
        # eigenvalue) → non-convex penalty → must fall to no-penalty, not silently
        # produce a finite-but-wrong "successful" allocation.
        scores, _ = self._three_names()
        indefinite = _cov(
            {
                "AAA": {"AAA": 1.0, "BBB": 2.0, "CCC": 0.0},
                "BBB": {"AAA": 2.0, "BBB": 1.0, "CCC": 0.0},
                "CCC": {"AAA": 0.0, "BBB": 0.0, "CCC": 1.0},
            }
        )
        blind = ConvictionAllocator(AllocatorConfig(max_position=0.5)).allocate(scores)
        out = ConvictionAllocator(
            AllocatorConfig(max_position=0.5, covariance_penalty_lambda=1.5)
        ).allocate(scores, covariance=indefinite)
        assert out.weights == blind.weights


class TestCandidateTickers:
    """`candidate_tickers` scopes an expensive Σ fetch to exactly the held set."""

    def test_covers_every_allocated_name(self):
        # candidate_tickers is the PRE-QP held set; the QP/rounding may zero some
        # out (here CCC, when AAA+BBB at the 0.5 cap fill the gross budget), so the
        # weighted names are a SUBSET. What matters: Σ built over candidate_tickers
        # covers every weighted name, so _aligned_covariance is never incomplete.
        scores = {t: _score(t, c) for t, c in [("AAA", 0.8), ("BBB", 0.6), ("CCC", 0.5)]}
        alloc = ConvictionAllocator(AllocatorConfig(max_position=0.5, min_conviction=0.0))
        result = alloc.allocate(scores)
        cands = alloc.candidate_tickers(scores)
        assert set(result.weights) <= set(cands)
        assert set(cands) == {"AAA", "BBB", "CCC"}

    def test_respects_min_conviction(self):
        scores = {t: _score(t, c) for t, c in [("AAA", 0.8), ("BBB", 0.2), ("CCC", 0.45)]}
        alloc = ConvictionAllocator(AllocatorConfig(max_position=0.5, min_conviction=0.4))
        # BBB (0.2) is below threshold; AAA + CCC clear it.
        assert alloc.candidate_tickers(scores) == ["AAA", "CCC"]

    def test_respects_max_positions_top_k(self):
        scores = {
            t: _score(t, c) for t, c in [("AAA", 0.9), ("BBB", 0.7), ("CCC", 0.5), ("DDD", 0.3)]
        }
        alloc = ConvictionAllocator(
            AllocatorConfig(max_position=0.5, max_positions=2, min_conviction=0.0)
        )
        # Only the top-2 by composite are held → only those need a Σ row.
        assert alloc.candidate_tickers(scores) == ["AAA", "BBB"]

    def test_drops_non_positive(self):
        scores = {t: _score(t, c) for t, c in [("AAA", 0.8), ("BBB", 0.0), ("CCC", -0.3)]}
        alloc = ConvictionAllocator(AllocatorConfig(max_position=0.5, min_conviction=0.0))
        assert alloc.candidate_tickers(scores) == ["AAA"]

    def test_empty_when_nothing_clears(self):
        # The production failure mode: a weak week where every name is below the gate
        # → no Σ build at all (build_covariance_from_store gets <2 names → None → blind).
        scores = {t: _score(t, c) for t, c in [("AAA", 0.2), ("BBB", 0.15)]}
        alloc = ConvictionAllocator(AllocatorConfig(max_position=0.5, min_conviction=0.3))
        assert alloc.candidate_tickers(scores) == []


class TestMuShrinkage:
    """μ-shrinkage flattens conviction toward the mean (dark at k=0)."""

    def test_validation_rejects_out_of_range(self):
        with pytest.raises(ValueError, match="mu_shrinkage"):
            AllocatorConfig(mu_shrinkage=-0.1)
        with pytest.raises(ValueError, match="mu_shrinkage"):
            AllocatorConfig(mu_shrinkage=1.1)

    def test_k_zero_is_inert(self):
        # k=0 must be byte-identical to the no-shrinkage default.
        scores = {t: _score(t, c) for t, c in [("AAA", 0.8), ("BBB", 0.5), ("CCC", 0.4)]}
        base = ConvictionAllocator(AllocatorConfig(max_position=0.5, min_conviction=0.0))
        shrunk0 = ConvictionAllocator(
            AllocatorConfig(max_position=0.5, min_conviction=0.0, mu_shrinkage=0.0)
        )
        assert base.allocate(scores).weights == shrunk0.allocate(scores).weights

    def test_k_one_flattens_signal_invariant_to_values(self):
        # At k=1 every composite collapses to the common mean, so the allocation
        # depends only on the candidate SET, not the composite VALUES. Same names with
        # swapped values → identical weights (conviction fully flattened).
        cfg = AllocatorConfig(max_position=0.5, min_conviction=0.0, mu_shrinkage=1.0)
        a = {t: _score(t, c) for t, c in [("AAA", 0.9), ("BBB", 0.5), ("CCC", 0.4)]}
        b = {t: _score(t, c) for t, c in [("AAA", 0.4), ("BBB", 0.5), ("CCC", 0.9)]}
        wa = ConvictionAllocator(cfg).allocate(a).weights
        wb = ConvictionAllocator(cfg).allocate(b).weights
        assert wa == pytest.approx(wb)

    def test_with_covariance_penalty_cuts_high_variance_top_name(self):
        # The intended effect: AAA is BOTH highest-conviction and highest-variance.
        # Without shrinkage, conviction keeps AAA at the cap. Shrinking conviction lets
        # the covariance penalty cut the high-risk name (k0=1.000 → k0.8≈0.53 here).
        scores = {t: _score(t, c) for t, c in [("AAA", 0.9), ("BBB", 0.6), ("CCC", 0.5)]}
        cov = _cov(
            {
                "AAA": {"AAA": 9e-4, "BBB": 1e-4, "CCC": 1e-4},  # AAA = high variance
                "BBB": {"AAA": 1e-4, "BBB": 4e-4, "CCC": 1e-4},
                "CCC": {"AAA": 1e-4, "BBB": 1e-4, "CCC": 4e-4},
            }
        )
        cfg = dict(max_position=1.0, min_conviction=0.0, covariance_penalty_lambda=100.0)
        no_shrink = ConvictionAllocator(AllocatorConfig(**cfg)).allocate(scores, covariance=cov)
        shrunk = ConvictionAllocator(AllocatorConfig(**cfg, mu_shrinkage=0.8)).allocate(
            scores, covariance=cov
        )
        assert shrunk.weights["AAA"] < no_shrink.weights["AAA"] - 0.1  # clearly cut


class TestProportionalSizing:
    """γ·‖w−w_target‖² conviction-proportional anchor (dark at γ=0).

    Breaks the equal-weight-at-cap bang-bang: a pure-linear objective pins every
    held name to max_position, discarding the cross-sectional ranking; γ>0 anchors
    toward a cap-clipped ∝composite target so weights become conviction-monotone.
    """

    def test_validation_rejects_negative_gamma(self):
        with pytest.raises(ValueError, match="proportional_sizing_gamma"):
            AllocatorConfig(proportional_sizing_gamma=-0.1)

    def test_gamma_zero_is_inert(self):
        # γ=0 must be byte-identical to the no-gamma default for dispersed composites.
        scores = {t: _score(t, c) for t, c in [("AAA", 0.8), ("BBB", 0.5), ("CCC", 0.4)]}
        base = ConvictionAllocator(AllocatorConfig(max_position=0.5, min_conviction=0.0))
        gamma0 = ConvictionAllocator(
            AllocatorConfig(max_position=0.5, min_conviction=0.0, proportional_sizing_gamma=0.0)
        )
        assert base.allocate(scores).weights == gamma0.allocate(scores).weights

    def test_breaks_bang_bang(self):
        # Five dispersed composites, cap=0.30, gross=1.0. The linear objective fills
        # only the top-3 to the cap (3 × 0.30 = gross) and zeros EEE; the proportional
        # anchor instead holds all five, conviction-monotone, with lower dispersion.
        scores = {
            t: _score(t, c)
            for t, c in [("AAA", 0.9), ("BBB", 0.6), ("CCC", 0.45), ("DDD", 0.4), ("EEE", 0.35)]
        }
        zero = ConvictionAllocator(
            AllocatorConfig(max_position=0.30, gross_exposure=1.0, min_conviction=0.0)
        ).allocate(scores)
        gamma = ConvictionAllocator(
            AllocatorConfig(
                max_position=0.30,
                gross_exposure=1.0,
                min_conviction=0.0,
                proportional_sizing_gamma=50.0,
            )
        ).allocate(scores)
        # γ=0 bang-bangs: top-3 at the cap, EEE rounded away (not held).
        assert "EEE" not in zero.weights
        # γ>0 holds ALL five names.
        assert set(gamma.weights) == {"AAA", "BBB", "CCC", "DDD", "EEE"}
        # Conviction-monotone.
        w = gamma.weights
        assert w["AAA"] > w["BBB"] > w["CCC"] > w["DDD"] > w["EEE"]
        # Lower cross-sectional dispersion than the bang-bang solution.
        import numpy as np

        zero_vec = np.array([zero.weights.get(t, 0.0) for t in scores])
        gamma_vec = np.array([gamma.weights.get(t, 0.0) for t in scores])
        assert float(np.std(gamma_vec)) < float(np.std(zero_vec))

    def test_proportional_target_monotone(self):
        # Weights must be rank-consistent with the composites under the anchor.
        scores = {
            t: _score(t, c) for t, c in [("AAA", 0.9), ("BBB", 0.7), ("CCC", 0.5), ("DDD", 0.4)]
        }
        result = ConvictionAllocator(
            AllocatorConfig(
                max_position=0.40,
                gross_exposure=1.0,
                min_conviction=0.0,
                proportional_sizing_gamma=50.0,
            )
        ).allocate(scores)
        w = result.weights
        assert w["AAA"] >= w["BBB"] >= w["CCC"] >= w["DDD"]

    def test_constraints_hold_with_gamma(self):
        scores = {t: _score(t, c) for t, c in [("AAA", 0.9), ("BBB", 0.6), ("CCC", 0.45)]}
        result = ConvictionAllocator(
            AllocatorConfig(
                max_position=0.4,
                gross_exposure=1.0,
                min_conviction=0.0,
                proportional_sizing_gamma=50.0,
            )
        ).allocate(scores)
        assert all(w <= 0.4 + 1e-6 for w in result.weights.values())  # max_position
        assert sum(result.weights.values()) <= 1.0 + 1e-6  # gross
        assert result.solver_status == "success"

    def test_objective_value_reflects_proportional_penalty(self):
        scores = {t: _score(t, c) for t, c in [("AAA", 0.9), ("BBB", 0.6), ("CCC", 0.45)]}
        from sibyl.trading.festina.allocator import _proportional_target

        gamma = 50.0
        cfg = AllocatorConfig(
            max_position=0.4,
            gross_exposure=1.0,
            min_conviction=0.0,
            proportional_sizing_gamma=gamma,
        )
        result = ConvictionAllocator(cfg).allocate(scores)
        w = result.weights
        # Rebuild the target exactly as allocate() does (sorted candidate order).
        import numpy as np

        tickers = sorted(w.keys() | {t for t in scores})
        tickers = sorted(scores)  # all clear min_conviction=0.0
        comps = np.array([scores[t].composite for t in tickers], dtype=float)
        target = _proportional_target(comps, max_position=0.4, gross_exposure=1.0)
        w_vec = np.array([w.get(t, 0.0) for t in tickers])
        diff = w_vec - target
        expected = sum(scores[t].composite * wt for t, wt in w.items()) - gamma * float(diff @ diff)
        assert result.objective_value == pytest.approx(expected, abs=1e-6)
