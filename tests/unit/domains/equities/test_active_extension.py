"""Tests for 130/30 active extension portfolio builder."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.active_extension import (
    ActiveExtensionBuilder,
    ActiveExtensionConfig,
    ActiveExtensionResult,
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class TestActiveExtensionConfig:
    def test_default_values(self):
        cfg = ActiveExtensionConfig()
        assert cfg.long_budget == 1.30
        assert cfg.short_budget == 0.30
        assert cfg.max_single_weight == 0.05
        assert cfg.sector_neutral is True
        assert cfg.max_sector_tilt == 0.05
        assert cfg.tracking_error_target == 0.03

    def test_custom_values(self):
        cfg = ActiveExtensionConfig(
            long_budget=1.50, short_budget=0.50, max_single_weight=0.10
        )
        assert cfg.long_budget == 1.50
        assert cfg.short_budget == 0.50
        assert cfg.max_single_weight == 0.10

    def test_config_immutable(self):
        cfg = ActiveExtensionConfig()
        with pytest.raises(AttributeError):
            cfg.long_budget = 2.0  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


class TestActiveExtensionResult:
    def test_defaults(self):
        result = ActiveExtensionResult()
        assert result.weights == {}
        assert result.long_weights == {}
        assert result.short_weights == {}
        assert result.gross_exposure == 0.0
        assert result.net_exposure == 0.0
        assert result.active_share == 0.0
        assert result.sector_tilts == {}

    def test_custom_fields(self):
        result = ActiveExtensionResult(
            weights={"AAPL": 0.1, "MSFT": -0.05},
            long_weights={"AAPL": 0.1},
            short_weights={"MSFT": -0.05},
            gross_exposure=0.15,
            net_exposure=0.05,
            active_share=0.3,
            sector_tilts={"Technology": 0.02},
        )
        assert result.weights["AAPL"] == 0.1
        assert result.short_weights["MSFT"] == -0.05
        assert result.gross_exposure == 0.15


# ---------------------------------------------------------------------------
# Builder — basic construction
# ---------------------------------------------------------------------------


def _make_universe(n: int = 20):
    """Create a simple test universe with n stocks across 4 sectors."""
    sectors_list = ["Technology", "Healthcare", "Finance", "Energy"]
    tickers = [f"STK{i:02d}" for i in range(n)]
    alpha_scores = {t: float(i) for i, t in enumerate(tickers)}
    sectors = {t: sectors_list[i % len(sectors_list)] for i, t in enumerate(tickers)}
    benchmark = {t: 1.0 / n for t in tickers}
    return tickers, alpha_scores, sectors, benchmark


class TestBuilderBasic:
    def test_empty_alpha_scores(self):
        builder = ActiveExtensionBuilder()
        result = builder.construct({}, {})
        assert result.weights == {}
        assert result.gross_exposure == 0.0
        assert result.net_exposure == 0.0

    def test_single_stock(self):
        builder = ActiveExtensionBuilder()
        result = builder.construct(
            alpha_scores={"AAPL": 1.0},
            sectors={"AAPL": "Technology"},
        )
        # Single stock goes fully long
        assert "AAPL" in result.weights
        assert result.weights["AAPL"] > 0
        assert len(result.short_weights) == 0

    def test_net_exposure_is_one(self):
        """Net exposure (long - |short|) should be ~1.0."""
        _, alpha, sectors, bench = _make_universe(20)
        builder = ActiveExtensionBuilder()
        result = builder.construct(alpha, sectors, bench)
        assert result.net_exposure == pytest.approx(1.0, abs=1e-10)

    def test_gross_exposure(self):
        """Gross exposure should be long_budget + short_budget."""
        _, alpha, sectors, bench = _make_universe(20)
        builder = ActiveExtensionBuilder()
        result = builder.construct(alpha, sectors, bench)
        expected_gross = builder.config.long_budget + builder.config.short_budget
        assert result.gross_exposure == pytest.approx(expected_gross, abs=1e-10)

    def test_long_weights_positive(self):
        _, alpha, sectors, bench = _make_universe(20)
        builder = ActiveExtensionBuilder()
        result = builder.construct(alpha, sectors, bench)
        for w in result.long_weights.values():
            assert w > 0

    def test_short_weights_negative(self):
        _, alpha, sectors, bench = _make_universe(20)
        builder = ActiveExtensionBuilder()
        result = builder.construct(alpha, sectors, bench)
        assert len(result.short_weights) > 0
        for w in result.short_weights.values():
            assert w < 0

    def test_long_sum_equals_budget(self):
        _, alpha, sectors, bench = _make_universe(20)
        builder = ActiveExtensionBuilder()
        result = builder.construct(alpha, sectors, bench)
        long_total = sum(result.long_weights.values())
        assert long_total == pytest.approx(1.30, abs=1e-10)

    def test_short_sum_equals_budget(self):
        _, alpha, sectors, bench = _make_universe(20)
        builder = ActiveExtensionBuilder()
        result = builder.construct(alpha, sectors, bench)
        short_total = sum(result.short_weights.values())
        assert short_total == pytest.approx(-0.30, abs=1e-10)

    def test_weights_union(self):
        """Combined weights should be the union of long and short."""
        _, alpha, sectors, bench = _make_universe(20)
        builder = ActiveExtensionBuilder()
        result = builder.construct(alpha, sectors, bench)
        all_tickers = set(result.long_weights) | set(result.short_weights)
        assert set(result.weights.keys()) == all_tickers


# ---------------------------------------------------------------------------
# Builder — single-name cap
# ---------------------------------------------------------------------------


class TestSingleNameCap:
    def test_no_weight_exceeds_cap(self):
        """With a large enough universe, all weights respect the cap."""
        _, alpha, sectors, bench = _make_universe(40)
        cfg = ActiveExtensionConfig(max_single_weight=0.05, sector_neutral=False)
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors, bench)
        for t, w in result.weights.items():
            assert abs(w) <= 0.05 + 1e-10, f"{t}: {w}"

    def test_custom_cap(self):
        _, alpha, sectors, bench = _make_universe(10)
        cfg = ActiveExtensionConfig(max_single_weight=0.20, sector_neutral=False)
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors, bench)
        for w in result.weights.values():
            assert abs(w) <= 0.20 + 1e-10

    def test_cap_preserves_net_exposure(self):
        """With a large enough universe, net exposure is maintained."""
        _, alpha, sectors, bench = _make_universe(40)
        cfg = ActiveExtensionConfig(max_single_weight=0.05, sector_neutral=False)
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors, bench)
        assert result.net_exposure == pytest.approx(1.0, abs=1e-10)

    def test_small_universe_relaxes_cap(self):
        """When universe is too small for budget+cap, cap is relaxed
        to budget/n_positions so the budget constraint holds."""
        _, alpha, sectors, bench = _make_universe(20)
        cfg = ActiveExtensionConfig(max_single_weight=0.05, sector_neutral=False)
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors, bench)
        # Budget constraint still holds
        assert result.net_exposure == pytest.approx(1.0, abs=1e-10)
        # Cap is relaxed above 0.05 to make budgets feasible
        max_abs = max(abs(w) for w in result.weights.values())
        assert max_abs > 0.05  # Cap had to be relaxed


# ---------------------------------------------------------------------------
# Builder — sector neutrality
# ---------------------------------------------------------------------------


class TestSectorNeutrality:
    def test_sector_tilts_within_bounds(self):
        _, alpha, sectors, bench = _make_universe(40)
        cfg = ActiveExtensionConfig(max_sector_tilt=0.05)
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors, bench)
        for tilt in result.sector_tilts.values():
            assert abs(tilt) <= 0.05 + 1e-6

    def test_sector_neutral_disabled(self):
        """With sector_neutral=False, tilts may exceed max_sector_tilt."""
        _, alpha, sectors, bench = _make_universe(40)
        cfg = ActiveExtensionConfig(sector_neutral=False, max_sector_tilt=0.001)
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors, bench)
        # At least some tilts may be non-zero; main check: no crash
        assert result.net_exposure == pytest.approx(1.0, abs=1e-10)

    def test_tight_sector_constraint(self):
        _, alpha, sectors, bench = _make_universe(40)
        cfg = ActiveExtensionConfig(max_sector_tilt=0.01)
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors, bench)
        for tilt in result.sector_tilts.values():
            assert abs(tilt) <= 0.01 + 1e-6


# ---------------------------------------------------------------------------
# Builder — active share
# ---------------------------------------------------------------------------


class TestActiveShare:
    def test_active_share_range(self):
        _, alpha, sectors, bench = _make_universe(20)
        builder = ActiveExtensionBuilder()
        result = builder.construct(alpha, sectors, bench)
        # 130/30 has significant active share
        assert 0.0 <= result.active_share <= 2.0

    def test_active_share_zero_when_matching_benchmark(self):
        """If weights match benchmark exactly, active share = 0."""
        builder = ActiveExtensionBuilder()
        weights = {"A": 0.5, "B": 0.5}
        benchmark = {"A": 0.5, "B": 0.5}
        active_share = builder._compute_active_share(weights, benchmark)
        assert active_share == pytest.approx(0.0, abs=1e-10)

    def test_active_share_computation(self):
        builder = ActiveExtensionBuilder()
        weights = {"A": 0.7, "B": 0.3}
        benchmark = {"A": 0.5, "B": 0.5}
        # |0.7-0.5| + |0.3-0.5| = 0.2 + 0.2 = 0.4 => 0.5 * 0.4 = 0.2
        active_share = builder._compute_active_share(weights, benchmark)
        assert active_share == pytest.approx(0.2, abs=1e-10)


# ---------------------------------------------------------------------------
# Builder — equal weight benchmark fallback
# ---------------------------------------------------------------------------


class TestBenchmarkFallback:
    def test_no_benchmark_uses_equal_weight(self):
        _, alpha, sectors, _ = _make_universe(20)
        builder = ActiveExtensionBuilder()
        result = builder.construct(alpha, sectors, benchmark_weights=None)
        # Should not crash and produce valid weights
        assert result.net_exposure == pytest.approx(1.0, abs=1e-10)

    def test_no_benchmark_active_share_positive(self):
        _, alpha, sectors, _ = _make_universe(20)
        cfg = ActiveExtensionConfig(sector_neutral=False)
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors, benchmark_weights=None)
        # With 130/30, active share vs equal weight should be positive
        assert result.active_share > 0


# ---------------------------------------------------------------------------
# Builder — edge cases
# ---------------------------------------------------------------------------


class TestEdgeCases:
    def test_two_stocks(self):
        builder = ActiveExtensionBuilder(
            ActiveExtensionConfig(sector_neutral=False)
        )
        result = builder.construct(
            alpha_scores={"A": 10.0, "B": 1.0},
            sectors={"A": "Tech", "B": "Health"},
        )
        assert result.net_exposure == pytest.approx(1.0, abs=1e-10)
        # Higher alpha stock should be long
        assert result.weights["A"] > 0
        # Lower alpha stock should be short
        assert result.weights["B"] < 0

    def test_all_same_alpha_score(self):
        """When all scores are identical, weights should still be valid."""
        tickers = [f"STK{i}" for i in range(10)]
        alpha = {t: 5.0 for t in tickers}
        sectors = {t: "Tech" for t in tickers}
        cfg = ActiveExtensionConfig(sector_neutral=False)
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors)
        assert result.net_exposure == pytest.approx(1.0, abs=1e-10)

    def test_negative_alpha_scores(self):
        """Negative alpha scores should rank lowest and go short."""
        tickers = [f"STK{i}" for i in range(10)]
        alpha = {t: float(i - 5) for i, t in enumerate(tickers)}
        sectors = {t: "Finance" for t in tickers}
        cfg = ActiveExtensionConfig(sector_neutral=False)
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors)
        # The most negative score ticker should be short
        worst = min(alpha, key=alpha.get)  # type: ignore[arg-type]
        assert result.weights[worst] < 0

    def test_custom_budgets(self):
        """150/50 extension should produce gross=2.0, net=1.0."""
        _, alpha, sectors, bench = _make_universe(20)
        cfg = ActiveExtensionConfig(
            long_budget=1.50,
            short_budget=0.50,
            max_single_weight=0.20,
            sector_neutral=False,
        )
        builder = ActiveExtensionBuilder(cfg)
        result = builder.construct(alpha, sectors, bench)
        assert result.net_exposure == pytest.approx(1.0, abs=1e-10)
        assert result.gross_exposure == pytest.approx(2.0, abs=1e-10)

    def test_result_is_mutable(self):
        """ActiveExtensionResult should be mutable (not frozen)."""
        result = ActiveExtensionResult()
        result.gross_exposure = 1.5
        assert result.gross_exposure == 1.5
