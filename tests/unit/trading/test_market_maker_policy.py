"""Tests for the ADR-006 learned skew modulation in MarketMaker.

Verifies the no-regression invariant (no policy / boost=0 → identical analytical
skew) and that a loaded policy only *increases* clearing aggressiveness.
"""

from __future__ import annotations

import json
import math

from sibyl.trading.market_maker import MarketMaker, MarketMakerConfig


def _net(terminal_bias: float) -> dict:
    # input_dim=8 (window_size=1); zeroed hidden so terminal bias sets output.
    return {
        "layers": [
            {"weights": [[0.0] * 8 for _ in range(4)], "biases": [0.0] * 4, "activation": "relu"},
            {"weights": [[0.0, 0.0, 0.0, 0.0]], "biases": [terminal_bias], "activation": "tanh"},
        ]
    }


def _write_policy(tmp_path, terminal_bias: float):
    w = tmp_path / "w.json"
    n = tmp_path / "n.json"
    w.write_text(json.dumps(_net(terminal_bias)))
    n.write_text(json.dumps({"means": [0.0] * 8, "stds": [1.0] * 8}))
    return str(w), str(n)


def _mm(**overrides) -> MarketMaker:
    cfg = MarketMakerConfig(skew_cents_per_lot=1.0, max_inventory=100, **overrides)
    return MarketMaker(config=cfg)


def test_no_policy_skew_unchanged() -> None:
    mm = _mm()
    # Multiplier is 1.0 with no policy regardless of inventory.
    assert mm._skew_multiplier(50, total_spread=2.0) == 1.0


def test_boost_zero_is_noop(tmp_path) -> None:
    wp, npth = _write_policy(tmp_path, terminal_bias=10.0)  # tanh(10)≈1
    mm = _mm(policy_path=wp, policy_normalizer_path=npth, max_skew_boost=0.0)
    # max_skew_boost=0 short-circuits before loading → exactly 1.0.
    assert mm._skew_multiplier(50, total_spread=2.0) == 1.0


def test_saturated_policy_applies_full_boost(tmp_path) -> None:
    wp, npth = _write_policy(tmp_path, terminal_bias=10.0)
    mm = _mm(policy_path=wp, policy_normalizer_path=npth, max_skew_boost=0.5)
    mult = mm._skew_multiplier(50, total_spread=2.0)
    assert math.isclose(mult, 1.5, rel_tol=1e-4)  # 1 + ~1.0 * 0.5


def test_half_utilization(tmp_path) -> None:
    bias = math.atanh(0.5)
    wp, npth = _write_policy(tmp_path, terminal_bias=bias)
    mm = _mm(policy_path=wp, policy_normalizer_path=npth, max_skew_boost=0.4)
    mult = mm._skew_multiplier(50, total_spread=2.0)
    assert math.isclose(mult, 1.0 + 0.5 * 0.4, rel_tol=1e-4)


def test_missing_file_falls_back(tmp_path) -> None:
    mm = _mm(
        policy_path=str(tmp_path / "nope.json"),
        policy_normalizer_path=str(tmp_path / "nope2.json"),
        max_skew_boost=0.5,
    )
    assert mm._skew_multiplier(50, total_spread=2.0) == 1.0


def test_multiplier_at_least_one(tmp_path) -> None:
    # Negative-bias policy still yields |tanh| utilization → multiplier ≥ 1.
    wp, npth = _write_policy(tmp_path, terminal_bias=-10.0)
    mm = _mm(policy_path=wp, policy_normalizer_path=npth, max_skew_boost=0.5)
    assert mm._skew_multiplier(50, total_spread=2.0) >= 1.0
