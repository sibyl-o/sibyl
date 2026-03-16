"""Tests for tail convexity scorer (TRR-based)."""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.trading.tail_convexity import (
    TailConvexityConfig,
    TailConvexityScore,
    TailConvexityScorer,
)


@pytest.fixture
def default_scorer() -> TailConvexityScorer:
    return TailConvexityScorer()


@pytest.fixture
def scorer_with_data() -> TailConvexityScorer:
    s = TailConvexityScorer()
    rng = np.random.default_rng(42)
    s.add_returns(rng.normal(0.0005, 0.015, size=120).tolist())
    return s


class TestTailConvexityConfig:
    def test_defaults(self):
        cfg = TailConvexityConfig()
        assert cfg.trr_rich_threshold == 1.20
        assert cfg.trr_cheap_threshold == 0.85
        assert cfg.realized_tail_percentile == 5.0
        assert cfg.realized_window == 60
        assert cfg.max_history == 252

    def test_frozen(self):
        cfg = TailConvexityConfig()
        with pytest.raises(AttributeError):
            cfg.trr_rich_threshold = 2.0  # type: ignore[misc]

    def test_weights_sum_to_one(self):
        cfg = TailConvexityConfig()
        total = cfg.trr_weight + cfg.skew_weight + cfg.kurtosis_weight
        assert abs(total - 1.0) < 1e-9


class TestTailConvexityScore:
    def test_is_rich_property(self):
        score = TailConvexityScore(
            trr=1.3,
            regime="rich",
            realized_tail_vol=0.2,
            implied_tail_vol=0.26,
            composite_score=0.7,
            skew_z=0.0,
            kurtosis_z=0.0,
            sell_signal=True,
            n_observations=100,
        )
        assert score.is_rich
        assert not score.is_cheap

    def test_is_cheap_property(self):
        score = TailConvexityScore(
            trr=0.7,
            regime="cheap",
            realized_tail_vol=0.3,
            implied_tail_vol=0.21,
            composite_score=0.3,
            skew_z=0.0,
            kurtosis_z=0.0,
            sell_signal=False,
            n_observations=100,
        )
        assert score.is_cheap
        assert not score.is_rich

    def test_neutral(self):
        score = TailConvexityScore(
            trr=1.05,
            regime="neutral",
            realized_tail_vol=0.2,
            implied_tail_vol=0.21,
            composite_score=0.5,
            skew_z=0.0,
            kurtosis_z=0.0,
            sell_signal=False,
            n_observations=100,
        )
        assert not score.is_rich
        assert not score.is_cheap


class TestTailConvexityScorer:
    def test_add_single_return(self, default_scorer):
        default_scorer.add_return(0.01)
        assert default_scorer.n_observations == 1

    def test_add_returns_bulk(self, default_scorer):
        default_scorer.add_returns([0.01, -0.02, 0.005])
        assert default_scorer.n_observations == 3

    def test_max_history_cap(self):
        cfg = TailConvexityConfig(max_history=50)
        scorer = TailConvexityScorer(cfg)
        scorer.add_returns([0.01] * 100)
        assert scorer.n_observations == 50

    def test_reset(self, scorer_with_data):
        assert scorer_with_data.n_observations > 0
        scorer_with_data.reset()
        assert scorer_with_data.n_observations == 0

    def test_config_property(self, default_scorer):
        assert isinstance(default_scorer.config, TailConvexityConfig)


class TestTRRScoring:
    def test_rich_regime(self, scorer_with_data):
        score = scorer_with_data.score(implied_tail_vol=0.50)
        assert score.trr > 1.0
        assert score.regime in ("rich", "neutral")

    def test_cheap_regime(self, scorer_with_data):
        score = scorer_with_data.score(implied_tail_vol=0.001)
        assert score.trr < 1.0
        assert score.regime == "cheap"

    def test_vix_fallback(self, scorer_with_data):
        score = scorer_with_data.score(implied_tail_vol=0.0, vix=25.0)
        assert score.implied_tail_vol == pytest.approx(0.375, abs=0.001)

    def test_default_implied_when_no_vix(self, scorer_with_data):
        score = scorer_with_data.score(implied_tail_vol=0.0)
        assert score.implied_tail_vol == pytest.approx(0.20, abs=0.01)

    def test_sell_signal_when_rich(self, scorer_with_data):
        score = scorer_with_data.score(implied_tail_vol=0.80)
        if score.trr > 1.20:
            assert score.sell_signal is True

    def test_no_sell_signal_when_cheap(self, scorer_with_data):
        score = scorer_with_data.score(implied_tail_vol=0.001)
        assert score.sell_signal is False

    def test_insufficient_data_defaults(self, default_scorer):
        default_scorer.add_returns([0.01] * 5)
        score = default_scorer.score(implied_tail_vol=0.20)
        assert score.realized_tail_vol == pytest.approx(0.20, abs=0.01)
        assert score.regime == "neutral"

    def test_nan_trr_with_zero_realized(self):
        scorer = TailConvexityScorer()
        scorer.add_returns([0.0] * 100)
        score = scorer.score(implied_tail_vol=0.30)
        assert isinstance(score.regime, str)


class TestCompositeScore:
    def test_composite_bounded(self, scorer_with_data):
        score = scorer_with_data.score(implied_tail_vol=0.30)
        assert 0.0 <= score.composite_score <= 1.0

    def test_high_trr_increases_composite(self, scorer_with_data):
        low = scorer_with_data.score(implied_tail_vol=0.10)
        high = scorer_with_data.score(implied_tail_vol=0.80)
        assert high.composite_score >= low.composite_score

    def test_skew_and_kurtosis_populated(self, scorer_with_data):
        score = scorer_with_data.score(implied_tail_vol=0.30)
        assert isinstance(score.skew_z, float)
        assert isinstance(score.kurtosis_z, float)

    def test_nan_trr_gives_mid_composite(self):
        scorer = TailConvexityScorer()
        scorer.add_returns([0.0] * 100)
        score = scorer.score(implied_tail_vol=0.30)
        assert 0.0 <= score.composite_score <= 1.0


class TestCustomConfig:
    def test_strict_thresholds(self):
        cfg = TailConvexityConfig(trr_rich_threshold=1.50, trr_cheap_threshold=0.70)
        scorer = TailConvexityScorer(cfg)
        rng = np.random.default_rng(99)
        scorer.add_returns(rng.normal(0, 0.015, 100).tolist())
        score = scorer.score(implied_tail_vol=0.25)
        assert score.regime != "rich" or score.trr > 1.50

    def test_different_percentile(self):
        cfg = TailConvexityConfig(realized_tail_percentile=10.0)
        scorer = TailConvexityScorer(cfg)
        rng = np.random.default_rng(123)
        scorer.add_returns(rng.normal(0, 0.02, 100).tolist())
        score = scorer.score(implied_tail_vol=0.30)
        assert score.n_observations == 100

    def test_numpy_array_input(self):
        scorer = TailConvexityScorer()
        arr = np.array([0.01, -0.02, 0.005, -0.01])
        scorer.add_returns(arr)
        assert scorer.n_observations == 4
