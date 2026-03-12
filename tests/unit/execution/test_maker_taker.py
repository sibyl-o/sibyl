"""Tests for maker/taker optimizer."""

from __future__ import annotations

import pytest

from sibyl.execution.maker_taker import MakerTakerDecision, MakerTakerOptimizer


class TestMakerTakerOptimizer:
    def test_large_edge_prefers_taker(self):
        """Large edge with fast decay -> take immediately."""
        opt = MakerTakerOptimizer()
        decision = opt.recommend(
            edge_cents=15,
            fill_prob=0.3,
            spread_cents=2,
            edge_half_life_hours=0.5,
        )
        assert decision.style == "taker"

    def test_small_stable_edge_prefers_maker(self):
        """Small edge with slow decay and good fill prob -> post limit."""
        opt = MakerTakerOptimizer()
        decision = opt.recommend(
            edge_cents=4,
            fill_prob=0.8,
            spread_cents=2,
            edge_half_life_hours=24.0,
        )
        assert decision.style == "maker"

    def test_zero_fill_prob_taker(self):
        """Zero fill probability -> must take (no point posting)."""
        opt = MakerTakerOptimizer()
        decision = opt.recommend(
            edge_cents=5,
            fill_prob=0.0,
            spread_cents=2,
            edge_half_life_hours=24.0,
        )
        assert decision.style == "taker"

    def test_expected_improvement_positive(self):
        opt = MakerTakerOptimizer()
        decision = opt.recommend(
            edge_cents=5,
            fill_prob=0.7,
            spread_cents=2,
            edge_half_life_hours=12.0,
        )
        assert decision.expected_improvement_cents >= 0.0

    def test_wide_spread_prefers_maker(self):
        """Wide spread -> crossing is expensive -> prefer making."""
        opt = MakerTakerOptimizer()
        decision = opt.recommend(
            edge_cents=5,
            fill_prob=0.6,
            spread_cents=6,
            edge_half_life_hours=12.0,
        )
        assert decision.style == "maker"

    def test_decision_has_explanations(self):
        opt = MakerTakerOptimizer()
        decision = opt.recommend(
            edge_cents=10,
            fill_prob=0.5,
            spread_cents=3,
            edge_half_life_hours=6.0,
        )
        assert decision.taker_ev is not None
        assert decision.maker_ev is not None

    def test_negative_edge_still_works(self):
        opt = MakerTakerOptimizer()
        decision = opt.recommend(
            edge_cents=-5,
            fill_prob=0.5,
            spread_cents=2,
            edge_half_life_hours=12.0,
        )
        assert decision.style in ("maker", "taker")

    def test_custom_fee(self):
        opt = MakerTakerOptimizer(fee_cents=2)
        decision = opt.recommend(
            edge_cents=10,
            fill_prob=0.5,
            spread_cents=3,
            edge_half_life_hours=6.0,
        )
        assert decision.style in ("maker", "taker")
