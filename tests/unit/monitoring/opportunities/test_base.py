"""Unit tests for the cross-domain opportunity primitives."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.monitoring.opportunities.base import (
    EventOpportunity,
    compute_edges,
    dedupe_event_opportunities,
)


def _opp(contract_id, event_id, event_type, edge_ref, *, line=None):
    return EventOpportunity(
        domain="nhl",
        contract_id=contract_id,
        event_id=event_id,
        event_type=event_type,
        title="A @ B",
        starts_at=datetime(2026, 6, 9, 23, 0, tzinfo=UTC),
        closes_at=None,
        status="scheduled",
        yes_ask_cents=40,
        yes_bid_cents=39,
        yes_last_cents=40,
        volume=100,
        open_interest=1000.0,
        model_prob=0.5,
        model_confidence=0.7,
        edge_vs_reference_cents=edge_ref,
        extras={"line": line} if line is not None else {},
    )


class TestDedupeEventOpportunities:
    def test_keeps_highest_edge_side_of_binary_game(self):
        # Both sides of one game share event_id; keep only the higher-edge side.
        opps = [
            _opp("KXNHLGAME-26JUN09CARVGK-CAR", "g1", "moneyline", edge_ref=2.0),
            _opp("KXNHLGAME-26JUN09CARVGK-VGK", "g1", "moneyline", edge_ref=7.9),
        ]
        out = dedupe_event_opportunities(opps)
        assert len(out) == 1
        assert out[0].contract_id == "KXNHLGAME-26JUN09CARVGK-VGK"  # +7.9 > +2.0

    def test_distinct_games_both_kept(self):
        opps = [
            _opp("g1-A", "g1", "moneyline", edge_ref=2.0),
            _opp("g2-A", "g2", "moneyline", edge_ref=1.0),
        ]
        assert len(dedupe_event_opportunities(opps)) == 2

    def test_total_over_under_collapsed_per_line(self):
        # Over/under at the same line are two sides of one bet → collapse;
        # a different line is a separate bet → keep.
        opps = [
            _opp("t-over-5.5", "g1", "total", edge_ref=3.0, line=5.5),
            _opp("t-under-5.5", "g1", "total", edge_ref=8.0, line=5.5),
            _opp("t-over-6.5", "g1", "total", edge_ref=1.0, line=6.5),
        ]
        out = dedupe_event_opportunities(opps)
        assert len(out) == 2
        assert {o.contract_id for o in out} == {"t-under-5.5", "t-over-6.5"}

    def test_multi_outcome_futures_pass_through(self):
        # Stanley Cup futures (8+ teams) are NOT a binary pair — never deduped.
        opps = [
            _opp("cup-VGK", "cup26", "futures", edge_ref=-1.0),
            _opp("cup-CAR", "cup26", "futures", edge_ref=-2.0),
            _opp("cup-EDM", "cup26", "futures", edge_ref=-3.0),
        ]
        assert len(dedupe_event_opportunities(opps)) == 3


class TestComputeEdges:
    def test_positive_edge_vs_reference(self):
        """37¢ Kalshi vs 42.5% sportsbook → +5.5¢ edge, +14.9% EV/$."""
        em, er, ev = compute_edges(yes_ask_cents=37, model_prob=0.405, reference_prob=0.425)
        assert em == pytest.approx(3.5, abs=1e-6)
        assert er == pytest.approx(5.5, abs=1e-6)
        # EV uses reference (most authoritative): (0.425 - 0.37) / 0.37
        assert ev == pytest.approx(0.1486, abs=1e-3)

    def test_falls_back_to_model_when_no_reference(self):
        em, er, ev = compute_edges(yes_ask_cents=37, model_prob=0.425, reference_prob=None)
        assert em == pytest.approx(5.5, abs=1e-6)
        assert er is None
        # EV falls back to model
        assert ev == pytest.approx(0.1486, abs=1e-3)

    def test_negative_edge(self):
        em, er, ev = compute_edges(yes_ask_cents=70, model_prob=0.50, reference_prob=0.55)
        assert em == pytest.approx(-20.0)
        assert er == pytest.approx(-15.0)
        assert ev < 0

    def test_extreme_prices_skipped(self):
        # Edge cases: ask 0 (would-be infinite EV) or 100 (no upside) drop out
        for ask in (0, 100):
            em, er, ev = compute_edges(yes_ask_cents=ask, model_prob=0.5, reference_prob=0.5)
            assert em is None and er is None and ev is None

    def test_no_signals_returns_nones(self):
        em, er, ev = compute_edges(yes_ask_cents=50, model_prob=None, reference_prob=None)
        assert em is None
        assert er is None
        assert ev is None

    def test_ev_sign_matches_primary_edge(self):
        # When reference is the primary, EV sign should match edge_vs_reference
        em, er, ev = compute_edges(yes_ask_cents=20, model_prob=0.10, reference_prob=0.30)
        assert er > 0
        assert ev > 0  # +EV: market underpriced vs reference
        em, er, ev = compute_edges(yes_ask_cents=20, model_prob=0.30, reference_prob=0.10)
        assert er < 0
        assert ev < 0  # -EV: market overpriced vs reference (regardless of model)
