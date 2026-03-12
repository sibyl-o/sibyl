"""Tests for the edge harvesting engine cost model and core logic.

Tests the cost-based edge thresholds, Kelly sizing, risk checks,
and the unified multi-domain scanner/trader logic without requiring
live exchange connections.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ── Import the functions under test from the script ──────────

# We import directly from the script module
import importlib.util
import sys

_spec = importlib.util.spec_from_file_location(
    "paper_edge_harvester",
    str(Path(__file__).resolve().parents[2] / "scripts" / "paper_edge_harvester.py"),
)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["paper_edge_harvester"] = _mod
_spec.loader.exec_module(_mod)  # type: ignore[union-attr]

kalshi_fee_cents = _mod.kalshi_fee_cents
kalshi_rt_cost_cents = _mod.kalshi_rt_cost_cents
cost_based_min_edge = _mod.cost_based_min_edge
poly_fee_cents = _mod.poly_fee_cents
poly_rt_cost_cents = _mod.poly_rt_cost_cents
EdgeHarvester = _mod.EdgeHarvester
DomainAdapter = _mod.DomainAdapter


# ── Cost model tests ────────────────────────────────────────


class TestKalshiFees:
    """Verify Kalshi fee model matches documented rates."""

    def test_fee_at_50_cents(self):
        """At 50¢, RT fee = 2 * 0.07 * 0.5 * 0.5 * 100 = 3.5¢."""
        fee = kalshi_fee_cents(50)
        assert abs(fee - 3.5) < 0.01

    def test_fee_at_20_cents(self):
        """At 20¢, RT fee = 2 * 0.07 * 0.2 * 0.8 * 100 = 2.24¢."""
        fee = kalshi_fee_cents(20)
        assert abs(fee - 2.24) < 0.01

    def test_fee_at_95_cents(self):
        """At 95¢, RT fee = 2 * 0.07 * 0.95 * 0.05 * 100 = 0.665¢."""
        fee = kalshi_fee_cents(95)
        assert abs(fee - 0.665) < 0.01

    def test_fee_at_1_cent(self):
        fee = kalshi_fee_cents(1)
        assert fee > 0
        assert fee < 0.3  # Very low fee at extremes

    def test_fee_symmetric(self):
        """Fee at p and (100-p) are equal."""
        assert abs(kalshi_fee_cents(30) - kalshi_fee_cents(70)) < 0.001

    def test_fee_maximized_at_50(self):
        """Maximum fee is at 50¢ (maximum uncertainty)."""
        for p in [10, 20, 30, 40, 60, 70, 80, 90]:
            assert kalshi_fee_cents(50) >= kalshi_fee_cents(p)


class TestRTCost:
    """Verify full round-trip cost including slippage."""

    def test_rt_cost_at_50(self):
        """At 50¢: 2×(1+1.75) = 5.5¢."""
        cost = kalshi_rt_cost_cents(50)
        assert abs(cost - 5.5) < 0.01

    def test_rt_cost_at_20(self):
        """At 20¢: 2×(1+1.12) = 4.24¢."""
        cost = kalshi_rt_cost_cents(20)
        assert abs(cost - 4.24) < 0.01

    def test_rt_cost_at_95(self):
        """At 95¢: 2×(1+0.33) = 2.665¢."""
        cost = kalshi_rt_cost_cents(95)
        assert abs(cost - 2.665) < 0.01

    def test_custom_slippage(self):
        """Custom slippage of 2¢ per side."""
        cost = kalshi_rt_cost_cents(50, slippage=2.0)
        assert abs(cost - (4.0 + 3.5)) < 0.01


class TestPolymarketFees:
    """Verify Polymarket fee model."""

    def test_fee_at_50_cents(self):
        """At 50¢, RT fee = 2 × 0.001 × 0.5 × 100 = 0.10¢."""
        fee = poly_fee_cents(50)
        assert abs(fee - 0.10) < 0.001

    def test_fee_at_20_cents(self):
        """At 20¢, RT fee = 2 × 0.001 × 0.2 × 100 = 0.04¢."""
        fee = poly_fee_cents(20)
        assert abs(fee - 0.04) < 0.001

    def test_fee_at_95_cents(self):
        """At 95¢, RT fee = 2 × 0.001 × 0.95 × 100 = 0.19¢."""
        fee = poly_fee_cents(95)
        assert abs(fee - 0.19) < 0.001

    def test_fee_linear(self):
        """Polymarket fee is linear in price, unlike Kalshi's variance-based fee."""
        # Double the price → double the fee
        assert abs(poly_fee_cents(60) / poly_fee_cents(30) - 2.0) < 0.001


class TestPolymarketRTCost:
    """Verify full round-trip cost for Polymarket."""

    def test_rt_cost_at_50(self):
        """At 50¢: 2×1 + 0.10 = 2.10¢."""
        cost = poly_rt_cost_cents(50)
        assert abs(cost - 2.10) < 0.01

    def test_rt_cost_at_20(self):
        """At 20¢: 2×1 + 0.04 = 2.04¢."""
        cost = poly_rt_cost_cents(20)
        assert abs(cost - 2.04) < 0.01

    def test_custom_slippage(self):
        cost = poly_rt_cost_cents(50, slippage=2.0)
        assert abs(cost - 4.10) < 0.01

    def test_cheaper_than_kalshi(self):
        """Polymarket RT cost is always cheaper than Kalshi (lower fees)."""
        for price in [10, 20, 30, 40, 50, 60, 70, 80, 90]:
            assert poly_rt_cost_cents(price) < kalshi_rt_cost_cents(price)


class TestCostBasedMinEdge:
    """Cost-based minimum edge thresholds."""

    def test_min_edge_at_50(self):
        """At 50¢ with 1¢ buffer: 5.5 + 1 = 6.5¢."""
        me = cost_based_min_edge(50, buffer=1)
        assert abs(me - 6.5) < 0.01

    def test_min_edge_at_95(self):
        """At 95¢ with 1¢ buffer: 2.665 + 1 = 3.665¢."""
        me = cost_based_min_edge(95, buffer=1)
        assert abs(me - 3.665) < 0.01

    def test_min_edge_no_buffer(self):
        me = cost_based_min_edge(50, buffer=0)
        assert abs(me - 5.5) < 0.01

    def test_cheaper_at_extremes(self):
        """Contracts near 0¢ or 100¢ need less edge (lower fees)."""
        assert cost_based_min_edge(95) < cost_based_min_edge(50)
        assert cost_based_min_edge(5) < cost_based_min_edge(50)

    def test_extreme_prices_still_positive(self):
        """Even at 1¢ or 99¢, min edge > 0."""
        assert cost_based_min_edge(1) > 0
        assert cost_based_min_edge(99) > 0


# ── EdgeHarvester unit tests ────────────────────────────────


def _harvester_config(**overrides: object) -> dict:
    """Build a minimal config dict for testing."""
    cfg: dict = {
        "trader": {
            "checkpoint_path": "/tmp/test_harvester_state.json",
            "poll_interval_seconds": 30,
            "auto_discover_contracts": False,
        },
        "risk": {
            "bankroll_cents": 10000,
            "max_drawdown_pct": 0.15,
            "max_position_pct": 0.10,
            "max_total_exposure_pct": 0.60,
        },
        "strategy": {
            "directional": {
                "min_edge_mode": "cost_based",
                "cost_buffer_cents": 1,
                "kelly_fraction_cap": 0.10,
                "max_contracts_per_signal": 20,
                "cooldown_seconds": 0,  # No cooldown in tests
            },
        },
        "domains": {},
    }
    cfg.update(overrides)
    return cfg


class TestEdgeComputation:
    """Test _compute_edge with cost-based thresholds."""

    def setup_method(self):
        self.h = EdgeHarvester(_harvester_config())

    def test_actionable_edge(self):
        """Large edge above cost-based threshold."""
        market = {
            "yes_bid": 49,
            "yes_ask": 51,
            "last_price": 50,
            "mid": 50,
            "spread": 2,
            "volume": 100,
            "open_interest": 50,
        }
        pred = {"probability": 0.70, "confidence": 0.9, "model_type": "test"}
        edge = self.h._compute_edge("KXBTC-TEST", "crypto", market, pred)

        assert edge["actionable"] is True
        assert edge["side"] == "yes"
        assert edge["gross_edge_cents"] == 20.0  # 70 - 50
        assert edge["rt_cost_cents"] > 0
        assert edge["net_edge_cents"] > edge["min_edge_cents"]

    def test_small_edge_not_actionable(self):
        """Edge that doesn't clear costs."""
        market = {
            "yes_bid": 49,
            "yes_ask": 51,
            "last_price": 50,
            "mid": 50,
            "spread": 2,
            "volume": 100,
            "open_interest": 50,
        }
        pred = {"probability": 0.52, "confidence": 0.6, "model_type": "test"}
        edge = self.h._compute_edge("KXBTC-TEST", "crypto", market, pred)

        # 2¢ gross edge < ~6.5¢ min_edge at 50¢
        assert edge["actionable"] is False

    def test_no_price_not_actionable(self):
        """Zero mid + zero last_price → not actionable."""
        market = {
            "yes_bid": 0,
            "yes_ask": 0,
            "last_price": 0,
            "mid": 0,
            "spread": 0,
            "volume": 0,
            "open_interest": 0,
        }
        pred = {"probability": 0.70, "confidence": 0.9, "model_type": "test"}
        edge = self.h._compute_edge("KXBTC-TEST", "crypto", market, pred)
        assert edge["actionable"] is False

    def test_buy_no_direction(self):
        """Model < market → BUY NO."""
        market = {
            "yes_bid": 79,
            "yes_ask": 81,
            "last_price": 80,
            "mid": 80,
            "spread": 2,
            "volume": 100,
            "open_interest": 50,
        }
        pred = {"probability": 0.60, "confidence": 0.8, "model_type": "test"}
        edge = self.h._compute_edge("KXBTC-TEST", "crypto", market, pred)

        assert edge["side"] == "no"
        assert edge["gross_edge_cents"] < 0  # model < market

    def test_extreme_price_lower_threshold(self):
        """At 95¢, min_edge should be much less than at 50¢."""
        market_95 = {
            "yes_bid": 94,
            "yes_ask": 96,
            "last_price": 95,
            "mid": 95,
            "spread": 2,
            "volume": 100,
            "open_interest": 50,
        }
        market_50 = {
            "yes_bid": 49,
            "yes_ask": 51,
            "last_price": 50,
            "mid": 50,
            "spread": 2,
            "volume": 100,
            "open_interest": 50,
        }
        pred = {"probability": 0.99, "confidence": 0.9, "model_type": "test"}
        edge_95 = self.h._compute_edge("A", "crypto", market_95, pred)
        edge_50 = self.h._compute_edge("B", "crypto", market_50, pred)

        assert edge_95["min_edge_cents"] < edge_50["min_edge_cents"]

    def test_fixed_min_edge_mode(self):
        """Fixed min_edge mode uses the configured value."""
        cfg = _harvester_config()
        cfg["strategy"]["directional"]["min_edge_mode"] = "fixed"
        cfg["strategy"]["directional"]["min_edge_cents"] = 8
        h = EdgeHarvester(cfg)

        market = {
            "yes_bid": 49,
            "yes_ask": 51,
            "last_price": 50,
            "mid": 50,
            "spread": 2,
            "volume": 100,
            "open_interest": 50,
        }
        # 7¢ net edge < 8¢ fixed threshold
        pred = {"probability": 0.625, "confidence": 0.9, "model_type": "test"}
        edge = h._compute_edge("TEST", "crypto", market, pred)
        # gross=12.5, rt_cost≈5.5, net≈7 < 8 fixed
        assert edge["min_edge_cents"] == 8.0


class TestKellySizing:
    """Test _size_trade Kelly fractions."""

    def setup_method(self):
        self.h = EdgeHarvester(_harvester_config())

    def test_positive_kelly(self):
        """Actionable edge produces positive quantity."""
        edge = {
            "actionable": True,
            "model_prob": 0.70,
            "side": "yes",
            "entry_price_cents": 55,
        }
        qty = self.h._size_trade(edge, domain_alloc_pct=0.60)
        assert qty > 0

    def test_non_actionable_zero(self):
        """Non-actionable edge → 0 quantity."""
        edge = {"actionable": False, "model_prob": 0.55, "side": "yes", "entry_price_cents": 50}
        assert self.h._size_trade(edge, 0.60) == 0

    def test_kelly_capped(self):
        """Kelly fraction capped at kelly_fraction_cap."""
        edge = {
            "actionable": True,
            "model_prob": 0.99,  # Very confident
            "side": "yes",
            "entry_price_cents": 10,  # Very cheap
        }
        qty = self.h._size_trade(edge, domain_alloc_pct=1.0)
        # With 10000¢ bankroll, 10% Kelly cap, max 20 contracts
        assert qty <= 20

    def test_invalid_price_zero(self):
        edge = {"actionable": True, "model_prob": 0.70, "side": "yes", "entry_price_cents": 0}
        assert self.h._size_trade(edge, 0.60) == 0

    def test_buy_no_kelly(self):
        """BUY NO uses (1 - model_prob) as p."""
        edge = {
            "actionable": True,
            "model_prob": 0.30,  # Low prob → buy NO
            "side": "no",
            "entry_price_cents": 30,  # NO price = 100 - 70
        }
        qty = self.h._size_trade(edge, domain_alloc_pct=0.60)
        assert qty > 0

    def test_domain_allocation_scales_size(self):
        """Smaller allocation → smaller position."""
        edge = {
            "actionable": True,
            "model_prob": 0.70,
            "side": "yes",
            "entry_price_cents": 55,
        }
        qty_full = self.h._size_trade(edge, domain_alloc_pct=1.0)
        qty_half = self.h._size_trade(edge, domain_alloc_pct=0.50)
        # Half allocation should give roughly half the position
        # (may not be exact due to rounding and max_position_pct cap)
        assert qty_half <= qty_full


class TestRiskChecks:
    """Test pre-trade risk validation."""

    def setup_method(self):
        self.h = EdgeHarvester(_harvester_config())

    def test_passes_normal(self):
        edge = {"ticker": "TEST", "entry_price_cents": 50}
        assert self.h._check_risk(edge, 5) is True

    def test_kill_switch_blocks(self):
        self.h._state["kill_switch"]["active"] = True
        edge = {"ticker": "TEST", "entry_price_cents": 50}
        assert self.h._check_risk(edge, 5) is False

    def test_drawdown_triggers_kill(self):
        self.h._state["drawdown"]["max_drawdown_pct"] = 0.20  # > 0.15 limit
        edge = {"ticker": "TEST", "entry_price_cents": 50}
        assert self.h._check_risk(edge, 5) is False
        assert self.h._state["kill_switch"]["active"] is True

    def test_exposure_limit(self):
        """Total exposure exceeding limit blocks trade."""
        # Fill up exposure
        self.h._state["positions"]["POS1"] = {"quantity": 100, "avg_price": 50}
        # 100 × 50 = 5000¢ = 50% of 10000¢ bankroll
        # Adding 20 × 50 = 1000¢ would push to 60%, which equals limit → OK
        edge = {"ticker": "NEW", "entry_price_cents": 50}
        assert self.h._check_risk(edge, 20) is True

        # But 21 × 50 = 1050¢ → 60.5% → blocked
        assert self.h._check_risk(edge, 21) is False


class TestTradeRecording:
    """Test paper trade recording in state."""

    def setup_method(self):
        self.h = EdgeHarvester(_harvester_config())

    def test_record_new_position(self):
        edge = {
            "ticker": "KXBTC-TEST",
            "domain": "crypto",
            "side": "yes",
            "entry_price_cents": 55,
            "gross_edge_cents": 10.0,
            "rt_cost_cents": 5.5,
            "net_edge_cents": 4.5,
            "model_prob": 0.65,
            "confidence": 0.85,
            "model_type": "crypto_v11",
        }
        self.h._record_trade(edge, 5)

        assert self.h._state["trade_count"] == 1
        assert "KXBTC-TEST" in self.h._state["positions"]
        pos = self.h._state["positions"]["KXBTC-TEST"]
        assert pos["quantity"] == 5
        assert pos["avg_price"] == 55
        assert pos["side"] == "yes"
        assert pos["domain"] == "crypto"

    def test_record_adds_to_existing(self):
        edge = {
            "ticker": "KXBTC-TEST",
            "domain": "crypto",
            "side": "yes",
            "entry_price_cents": 55,
            "gross_edge_cents": 10.0,
            "rt_cost_cents": 5.5,
            "net_edge_cents": 4.5,
            "model_prob": 0.65,
            "confidence": 0.85,
            "model_type": "crypto_v11",
        }
        self.h._record_trade(edge, 5)
        # Add 5 more at 60¢
        edge2 = {**edge, "entry_price_cents": 60}
        self.h._record_trade(edge2, 5)

        pos = self.h._state["positions"]["KXBTC-TEST"]
        assert pos["quantity"] == 10
        assert pos["avg_price"] == 57.5  # (55*5 + 60*5) / 10

    def test_domain_stats_tracked(self):
        edge = {
            "ticker": "T1",
            "domain": "crypto",
            "side": "yes",
            "entry_price_cents": 50,
            "gross_edge_cents": 5.0,
            "rt_cost_cents": 3.0,
            "net_edge_cents": 2.0,
            "model_prob": 0.6,
            "confidence": 0.8,
            "model_type": "test",
        }
        self.h._record_trade(edge, 3)
        assert self.h._state["domain_stats"]["crypto"]["trades"] == 1
        assert self.h._state["domain_stats"]["crypto"]["contracts"] == 3

    def test_trade_log_capped(self):
        """Trade log stays under 1000 entries."""
        edge = {
            "ticker": "T",
            "domain": "crypto",
            "side": "yes",
            "entry_price_cents": 50,
            "gross_edge_cents": 5.0,
            "rt_cost_cents": 3.0,
            "net_edge_cents": 2.0,
            "model_prob": 0.6,
            "confidence": 0.8,
            "model_type": "test",
        }
        for i in range(1010):
            edge_i = {**edge, "ticker": f"T{i}"}
            self.h._record_trade(edge_i, 1)
        assert len(self.h._state["trade_log"]) == 1000


class TestUnrealizedPnL:
    """Test unrealized P&L calculation."""

    def setup_method(self):
        self.h = EdgeHarvester(_harvester_config())

    def test_yes_position_profit(self):
        """YES position: bid went up → profit."""
        self.h._state["positions"]["T1"] = {
            "side": "yes",
            "quantity": 10,
            "avg_price": 50,
        }
        market_prices = {"T1": {"yes_bid": 60, "yes_ask": 62}}
        self.h._update_unrealized_pnl(market_prices)
        # (60 - 50) × 10 = 100¢
        assert self.h._state["unrealized_pnl_cents"] == 100

    def test_no_position_profit(self):
        """NO position: yes_ask went up → NO bid went down → loss."""
        self.h._state["positions"]["T1"] = {
            "side": "no",
            "quantity": 10,
            "avg_price": 40,
        }
        # NO bid = 100 - yes_ask. If yes_ask=65, NO bid = 35
        market_prices = {"T1": {"yes_bid": 63, "yes_ask": 65}}
        self.h._update_unrealized_pnl(market_prices)
        # (35 - 40) × 10 = -50¢
        assert self.h._state["unrealized_pnl_cents"] == -50


class TestCheckpoint:
    """Test state save/load."""

    def test_save_and_load(self, tmp_path: Path):
        cfg = _harvester_config()
        cp = str(tmp_path / "test_state.json")
        cfg["trader"]["checkpoint_path"] = cp

        h1 = EdgeHarvester(cfg)
        h1._state["trade_count"] = 42
        h1._state["realized_pnl_cents"] = 500
        h1._save_state()

        h2 = EdgeHarvester(cfg)
        assert h2._state["trade_count"] == 42
        assert h2._state["realized_pnl_cents"] == 500

    def test_missing_checkpoint_creates_fresh(self, tmp_path: Path):
        cfg = _harvester_config()
        cfg["trader"]["checkpoint_path"] = str(tmp_path / "nonexistent.json")
        h = EdgeHarvester(cfg)
        assert h._state["trade_count"] == 0
        assert h._state["initial_equity_cents"] == 10000
