"""Tests for the ADR-006 learned-policy modulation in EquityIndexBetaHedge.

Verifies the no-regression invariant (no policy → analytical behavior) and the
safety invariants (the policy can only under-rebalance toward the analytical
target — never overhedge, never flip the hedge's sign).
"""

from __future__ import annotations

import json
import math

import numpy as np

from sibyl.markets.base import Position, Side
from sibyl.trading.futures.equity_index_beta_hedge import (
    EquityIndexBetaHedge,
    EquityIndexBetaHedgeConfig,
)

# input_dim = 8 → window_size = 1. ReLU hidden (zeroed) so the terminal bias
# alone sets the output; tanh(b2) is the utilization knob.
_PRICE = 500_000  # index price in cents


def _net(terminal_bias: float) -> dict:
    return {
        "layers": [
            {
                "weights": [[0.0] * 8 for _ in range(4)],
                "biases": [0.0, 0.0, 0.0, 0.0],
                "activation": "relu",
            },
            {
                "weights": [[0.0, 0.0, 0.0, 0.0]],
                "biases": [terminal_bias],
                "activation": "tanh",
            },
        ]
    }


def _write_policy(tmp_path, terminal_bias: float):
    w = tmp_path / "hedge_weights.json"
    n = tmp_path / "hedge_normalizer.json"
    w.write_text(json.dumps(_net(terminal_bias)))
    n.write_text(json.dumps({"means": [0.0] * 8, "stds": [1.0] * 8}))
    return str(w), str(n)


def _big_book() -> list[Position]:
    # Huge dollar-beta so the analytical target clamps at -max_hedge_contracts.
    return [
        Position(
            contract_id="AAPL",
            side=Side.BUY,
            quantity=1_000_000,
            avg_entry_cents=50_000,
            multiplier=1,
        )
    ]


def _strategy(policy_path=None, normalizer_path=None):
    return EquityIndexBetaHedge(
        config=EquityIndexBetaHedgeConfig(
            hedge_root="MES",
            max_hedge_contracts=5,
            policy_path=policy_path,
            normalizer_path=normalizer_path,
        )
    )


def test_no_policy_is_analytical() -> None:
    sig = _strategy().generate_hedge_signal(_big_book(), 0, latest_index_price_cents=_PRICE)
    assert sig is not None
    assert sig.side == Side.SELL
    assert sig.quantity == 5  # clamped to max_hedge_contracts
    assert "policy_modulated" not in sig.metadata


def test_saturated_policy_matches_analytical(tmp_path) -> None:
    wp, npth = _write_policy(tmp_path, terminal_bias=10.0)  # tanh(10) ≈ 1 → full move
    sig = _strategy(wp, npth).generate_hedge_signal(_big_book(), 0, latest_index_price_cents=_PRICE)
    assert sig is not None
    assert sig.side == Side.SELL
    assert sig.quantity == 5


def test_zero_policy_suppresses_rebalance(tmp_path) -> None:
    wp, npth = _write_policy(tmp_path, terminal_bias=0.0)  # tanh(0) = 0 → no move
    sig = _strategy(wp, npth).generate_hedge_signal(_big_book(), 0, latest_index_price_cents=_PRICE)
    # util=0 ⇒ policy_target == current (0) ⇒ delta 0 ⇒ no signal.
    assert sig is None


def test_partial_policy_underhedges_within_band(tmp_path) -> None:
    bias = math.atanh(0.5)  # util = 0.5
    wp, npth = _write_policy(tmp_path, terminal_bias=bias)
    sig = _strategy(wp, npth).generate_hedge_signal(_big_book(), 0, latest_index_price_cents=_PRICE)
    assert sig is not None
    assert sig.side == Side.SELL
    # Half of the -5 analytical move (round half-to-even on -2.5 → -2).
    assert sig.quantity == 2
    assert sig.metadata["policy_modulated"] is True
    assert sig.metadata["analytical_target_quantity"] == -5
    # Never beyond the analytical target.
    assert abs(sig.metadata["target_hedge_quantity"]) <= 5


def test_missing_policy_file_falls_back(tmp_path) -> None:
    sig = _strategy(
        str(tmp_path / "nope.json"), str(tmp_path / "nope2.json")
    ).generate_hedge_signal(_big_book(), 0, latest_index_price_cents=_PRICE)
    # Absent file → analytical behavior, byte-identical to no-policy.
    assert sig is not None
    assert sig.quantity == 5
    assert "policy_modulated" not in sig.metadata


def test_feature_window_size_inferred_from_input_dim(tmp_path) -> None:
    # The strategy derives the 8-feature layout from policy.input_dim; the net
    # here is input_dim=8 (window_size=1). A clean forward must not raise.
    wp, npth = _write_policy(tmp_path, terminal_bias=10.0)
    strat = _strategy(wp, npth)
    feats = strat._build_policy_features(current_hedge_quantity=3, input_dim=8)
    assert feats.shape == (8,)
    assert feats[3] == 3 / 5  # hedge_ratio = current / max_hedge_contracts
    assert np.all(feats[4:6] == 0.0)  # gamma, vega = 0 for the linear book
