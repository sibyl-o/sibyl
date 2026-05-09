"""Unit tests for the cross-domain opportunity primitives."""

from __future__ import annotations

import pytest

from sibyl.monitoring.opportunities.base import compute_edges


class TestComputeEdges:
    def test_positive_edge_vs_reference(self):
        """37¢ Kalshi vs 42.5% sportsbook → +5.5¢ edge, +14.9% EV/$."""
        em, er, ev = compute_edges(
            yes_ask_cents=37, model_prob=0.405, reference_prob=0.425
        )
        assert em == pytest.approx(3.5, abs=1e-6)
        assert er == pytest.approx(5.5, abs=1e-6)
        # EV uses reference (most authoritative): (0.425 - 0.37) / 0.37
        assert ev == pytest.approx(0.1486, abs=1e-3)

    def test_falls_back_to_model_when_no_reference(self):
        em, er, ev = compute_edges(
            yes_ask_cents=37, model_prob=0.425, reference_prob=None
        )
        assert em == pytest.approx(5.5, abs=1e-6)
        assert er is None
        # EV falls back to model
        assert ev == pytest.approx(0.1486, abs=1e-3)

    def test_negative_edge(self):
        em, er, ev = compute_edges(
            yes_ask_cents=70, model_prob=0.50, reference_prob=0.55
        )
        assert em == pytest.approx(-20.0)
        assert er == pytest.approx(-15.0)
        assert ev < 0

    def test_extreme_prices_skipped(self):
        # Edge cases: ask 0 (would-be infinite EV) or 100 (no upside) drop out
        for ask in (0, 100):
            em, er, ev = compute_edges(
                yes_ask_cents=ask, model_prob=0.5, reference_prob=0.5
            )
            assert em is None and er is None and ev is None

    def test_no_signals_returns_nones(self):
        em, er, ev = compute_edges(
            yes_ask_cents=50, model_prob=None, reference_prob=None
        )
        assert em is None
        assert er is None
        assert ev is None

    def test_ev_sign_matches_primary_edge(self):
        # When reference is the primary, EV sign should match edge_vs_reference
        em, er, ev = compute_edges(
            yes_ask_cents=20, model_prob=0.10, reference_prob=0.30
        )
        assert er > 0
        assert ev > 0  # +EV: market underpriced vs reference
        em, er, ev = compute_edges(
            yes_ask_cents=20, model_prob=0.30, reference_prob=0.10
        )
        assert er < 0
        assert ev < 0  # -EV: market overpriced vs reference (regardless of model)
