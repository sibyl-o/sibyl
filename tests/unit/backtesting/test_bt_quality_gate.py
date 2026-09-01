"""Regression tests for OPS #2924: BT walk-forward quality gate.

During autopilot retrain the crypto walk-forward was timing out because the
production PredictionQualityGate blocked every BT prediction:
  1. 28/71 options-derived model features are structurally NaN in historical
     replay (no Deribit options chain captured at BT time), exceeding the
     default 30% NaN-ratio threshold.
  2. In BT the 'options' pseudo-expert has no chain data, so the model records
     ``{"options": None}`` and reports expert_failures_unexpected=1 with no
     active experts — a 1/1 = 100% failure ratio against the default 50% cap.

Both silenced the walk-forward, which then consumed the full 12h systemd budget.

Fix (injection only — LIVE model semantics are unchanged):
  1. directional.py: DirectionalStrategy accepts an injected quality_gate.
  2. walk_forward_live.py: _build_trading_stack installs a permissive gate
     (max_nan_ratio=1.0, max_expert_failure_ratio=1.0) so BT predictions are
     scored by the model rather than silenced.

Note the model still records ``{"options": options_prob}`` unconditionally, so
a BT run really does report a 1/1 unexpected-failure ratio. That is fine: the
gate compares ``failure_ratio > max_expert_failure_ratio`` (STRICT), so the
BT cap of 1.0 tolerates exactly 100% and the check passes. Likewise
max_nan_ratio=1.0 short-circuits the NaN check entirely
(``if features and self.config.max_nan_ratio < 1.0``).
"""

from __future__ import annotations

from sibyl.risk.prediction_quality_gate import PredictionQualityConfig, PredictionQualityGate
from sibyl.trading.directional import DirectionalStrategy


class TestDirectionalStrategyQualityGateInjection:
    """DirectionalStrategy accepts a caller-supplied quality gate."""

    def _permissive_gate(self) -> PredictionQualityGate:
        return PredictionQualityGate(
            PredictionQualityConfig(max_nan_ratio=1.0, max_expert_failure_ratio=1.0)
        )

    def test_default_gate_is_default_config(self):
        strategy = DirectionalStrategy()
        gate = strategy._quality_gate
        assert gate.config.max_nan_ratio == 0.30
        assert gate.config.max_expert_failure_ratio == 0.50

    def test_injected_gate_is_used(self):
        permissive = self._permissive_gate()
        strategy = DirectionalStrategy(quality_gate=permissive)
        assert strategy._quality_gate is permissive

    def test_injected_gate_has_permissive_thresholds(self):
        permissive = self._permissive_gate()
        strategy = DirectionalStrategy(quality_gate=permissive)
        assert strategy._quality_gate.config.max_nan_ratio == 1.0
        assert strategy._quality_gate.config.max_expert_failure_ratio == 1.0

    def test_injected_gate_still_checks_confidence(self):
        """Permissive gate still blocks zero-confidence (starved) predictions."""
        permissive = self._permissive_gate()
        # Zero confidence is the starved-feature stub — must always block
        result = permissive.check({"probability": 0.70, "confidence": 0.0, "model_type": "crypto"})
        assert not result.passed
        assert "confidence" in result.reason


class TestBTWalkForwardUsesPermissiveGate:
    """WalkForwardLiveBacktester._build_trading_stack installs a permissive gate.

    Verifies fix 3: the strategy built for backtesting does not use the
    production quality gate thresholds that would silence all BT predictions.
    """

    def test_bt_strategy_has_permissive_nan_ratio(self):
        from sibyl.backtesting.walk_forward_live import (
            LiveBacktestConfig,
            WalkForwardLiveBacktester,
            _FixedProbModel,
        )

        cfg = LiveBacktestConfig(
            start_date="2026-01-01",
            end_date="2026-01-31",
            domain="crypto",
            model_dir="",
        )
        bt = WalkForwardLiveBacktester(cfg)
        model = _FixedProbModel(0.60)
        client, strategy, _rm, _ex, _pnl, _bus = bt._build_trading_stack(model)
        assert strategy._quality_gate.config.max_nan_ratio == 1.0

    def test_bt_strategy_has_permissive_expert_failure_ratio(self):
        from sibyl.backtesting.walk_forward_live import (
            LiveBacktestConfig,
            WalkForwardLiveBacktester,
            _FixedProbModel,
        )

        cfg = LiveBacktestConfig(
            start_date="2026-01-01",
            end_date="2026-01-31",
            domain="crypto",
            model_dir="",
        )
        bt = WalkForwardLiveBacktester(cfg)
        model = _FixedProbModel(0.60)
        client, strategy, _rm, _ex, _pnl, _bus = bt._build_trading_stack(model)
        assert strategy._quality_gate.config.max_expert_failure_ratio == 1.0

    def test_bt_gate_does_not_block_high_nan_prediction(self):
        """The full OPS #2924 BT prediction shape passes the permissive gate.

        39% NaN features AND a 1/1 (100%) unexpected expert-failure ratio — the
        latter is what a real BT run emits, because the model unconditionally
        records ``{"options": None}`` when no chain data is in context. Both
        thresholds are 1.0 here, and the expert check is a STRICT ``>``, so
        100% is tolerated.
        """
        from sibyl.backtesting.walk_forward_live import (
            LiveBacktestConfig,
            WalkForwardLiveBacktester,
            _FixedProbModel,
        )

        cfg = LiveBacktestConfig(
            start_date="2026-01-01",
            end_date="2026-01-31",
            domain="crypto",
            model_dir="",
        )
        bt = WalkForwardLiveBacktester(cfg)
        model = _FixedProbModel(0.60)
        _, strategy, _rm, _ex, _pnl, _bus = bt._build_trading_stack(model)

        # 28 of 71 model features are NaN — the exact OPS #2924 ratio
        model_features = [f"feat_{i}" for i in range(71)]
        features: dict = {name: 1.0 for name in model_features[28:]}
        features.update({name: float("nan") for name in model_features[:28]})

        prediction = {
            "probability": 0.70,
            "confidence": 0.8,
            "_features": features,
            "_model_feature_names": tuple(model_features),
            "expert_failures": 14,  # 13 unavailable DL experts + options
            "expert_failures_unexpected": 1,  # options recorded as None in BT
            "active_experts": [],
        }
        result = strategy._quality_gate.check(prediction)
        assert result.passed, f"BT gate unexpectedly blocked: {result.reason}"
