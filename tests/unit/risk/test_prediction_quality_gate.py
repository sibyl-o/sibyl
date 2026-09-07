"""Tests for the Prediction Quality Gateway."""

from sibyl.risk.prediction_quality_gate import (
    PredictionQualityConfig,
    PredictionQualityGate,
)


class TestPredictionQualityGate:
    def _gate(self, **overrides):
        config = PredictionQualityConfig(**overrides)
        return PredictionQualityGate(config)

    # -- should_trade flag --

    def test_passes_normal_prediction(self):
        gate = self._gate()
        result = gate.check({"probability": 0.70, "model_type": "crypto_ml"})
        assert result.passed
        assert result.quality_score == 1.0

    def test_blocks_should_trade_false(self):
        gate = self._gate()
        result = gate.check(
            {
                "probability": 0.50,
                "model_type": "crypto_baseline",
                "should_trade": False,
            }
        )
        assert not result.passed
        assert "model_should_trade=False" in result.reason

    def test_should_trade_not_enforced(self):
        gate = self._gate(enforce_should_trade=False)
        result = gate.check({"probability": 0.50, "should_trade": False})
        assert result.passed

    # -- Confidence floor (2026-07-13 fake-confidence backstop) --

    def test_blocks_zero_confidence(self):
        # conf=0 is the model reporting no information (starved / no-edge stub).
        gate = self._gate()
        result = gate.check({"probability": 0.51, "confidence": 0.0, "model_type": "mlb"})
        assert not result.passed
        assert "confidence" in result.reason

    def test_blocks_none_confidence(self):
        gate = self._gate()
        result = gate.check({"probability": 0.51, "confidence": None, "model_type": "mlb"})
        assert not result.passed

    def test_blocks_nan_confidence(self):
        # A NaN confidence is MORE uninformed than 0.0 — must block, not slip
        # through (float('nan') <= floor is False, so this is the fail-closed path).
        gate = self._gate()
        result = gate.check({"probability": 0.51, "confidence": float("nan"), "model_type": "mlb"})
        assert not result.passed

    def test_blocks_non_numeric_confidence(self):
        # A malformed (non-numeric) confidence must block, never raise past the
        # gate's fail-open wrapper into the trade path.
        gate = self._gate()
        result = gate.check({"probability": 0.51, "confidence": "N/A", "model_type": "mlb"})
        assert not result.passed

    def test_passes_real_confidence(self):
        # A legit ~50/50 sports call WITH real confidence must still trade — the
        # gate floor only catches conf~0, not a genuine near-even prediction.
        gate = self._gate()
        result = gate.check({"probability": 0.51, "confidence": 0.55, "model_type": "mlb"})
        assert result.passed

    def test_confidence_check_skipped_when_absent(self):
        # Back-compat: a prediction with no confidence key is unaffected.
        gate = self._gate()
        result = gate.check({"probability": 0.70, "model_type": "crypto_ml"})
        assert result.passed

    # -- Data freshness --

    def test_stale_critical_data_blocks(self):
        gate = self._gate(max_stale_critical_s=3600.0)
        result = gate.check(
            {"probability": 0.70},
            context={"data_freshness": {"ohlcv": 7200.0, "implied_vol": 100.0}},
        )
        assert not result.passed
        assert "stale_critical_data" in result.reason
        assert "ohlcv=7200s" in result.reason

    def test_fresh_data_passes(self):
        gate = self._gate(max_stale_critical_s=3600.0)
        result = gate.check(
            {"probability": 0.70},
            context={"data_freshness": {"ohlcv": 100.0, "implied_vol": 200.0}},
        )
        assert result.passed

    def test_missing_freshness_passes(self):
        """No freshness data = no check (backward compatible)."""
        gate = self._gate()
        result = gate.check({"probability": 0.70}, context={})
        assert result.passed

    # -- Dead zone --

    def test_dead_zone_blocks(self):
        gate = self._gate(enforce_dead_zone=True)
        result = gate.check({"probability": 0.50})
        assert not result.passed
        assert "dead_zone" in result.reason

    def test_outside_dead_zone_passes(self):
        gate = self._gate(enforce_dead_zone=True)
        result = gate.check({"probability": 0.70})
        assert result.passed

    def test_dead_zone_disabled_by_default(self):
        gate = self._gate()
        result = gate.check({"probability": 0.50})
        assert result.passed

    # -- Expert failures --

    def test_expert_failures_blocked(self):
        gate = self._gate(max_expert_failure_ratio=0.5)
        result = gate.check(
            {
                "probability": 0.70,
                "expert_failures": 10,
                "active_experts": ["ml"],
            }
        )
        assert not result.passed
        assert "expert_failures" in result.reason

    def test_expert_failures_within_threshold(self):
        gate = self._gate(max_expert_failure_ratio=0.8)
        result = gate.check(
            {
                "probability": 0.70,
                "expert_failures": 3,
                "active_experts": ["ml", "bs", "options", "tft"],
            }
        )
        assert result.passed

    def test_expert_gate_skipped_when_all_expected_absent(self):
        """When expert_failures_unexpected=0 and active_experts=[], total_experts=0
        and the expert check is skipped entirely (does not block).

        This is the designed-empty configuration: every DL expert is unavailable
        (no artifact → counted in expert_failures but filtered out of the
        *unexpected* set), and nothing else reported a failure. total_experts=0
        means there is no ratio to compute, so the check never runs.
        """
        gate = self._gate()
        result = gate.check(
            {
                "probability": 0.70,
                "confidence": 0.8,
                "expert_failures": 13,  # DL experts all unavailable (expected)
                "expert_failures_unexpected": 0,  # options absent, not a failure
                "active_experts": [],
            }
        )
        assert result.passed
        assert "expert_health" not in result.details  # gate was not run

    def test_expert_gate_blocked_when_options_unexpectedly_fails(self):
        """The PRODUCTION gate blocks a lone unexpected options failure.

        The model records ``{"options": options_prob}`` unconditionally, so an
        absent chain lands as ``{"options": None}`` → expert_failures_unexpected=1
        with active_experts=[], i.e. total_experts=1 and failure_ratio=100%.
        Against the production 50% cap that is > threshold → blocked.

        This is exactly why backtesting injects a gate with
        max_expert_failure_ratio=1.0 (OPS #2924): the comparison is a strict
        ``>``, so a 1.0 cap tolerates the same 100% ratio instead of silencing
        every BT prediction. See tests/unit/backtesting/test_bt_quality_gate.py.
        """
        gate = self._gate(max_expert_failure_ratio=0.5)
        result = gate.check(
            {
                "probability": 0.70,
                "confidence": 0.8,
                "expert_failures": 14,  # 13 DL + 1 options
                "expert_failures_unexpected": 1,  # options counted as unexpected
                "active_experts": [],
            }
        )
        assert not result.passed
        assert "expert_failures" in result.reason

    # -- Quality score --

    def test_quality_score_perfect(self):
        gate = self._gate()
        result = gate.check({"probability": 0.70})
        assert result.quality_score == 1.0

    def test_quality_score_degraded(self):
        gate = self._gate(
            enforce_dead_zone=True,
            max_expert_failure_ratio=0.5,
        )
        result = gate.check(
            {
                "probability": 0.50,
                "expert_failures": 10,
                "active_experts": ["ml"],
            }
        )
        assert result.quality_score < 1.0
        assert result.checks_failed >= 2

    # -- Stats --

    def test_stats_tracking(self):
        gate = self._gate()
        gate.check({"probability": 0.70})
        gate.check({"probability": 0.50, "should_trade": False})
        gate.check({"probability": 0.60})

        stats = gate.stats()
        assert stats["total_checks"] == 3
        assert stats["total_blocks"] == 1
        assert stats["block_rate"] > 0

    # -- Feature NaN ratio scope (Stream D1, 2026-05-27) --

    def test_nan_ratio_uses_model_feature_names_when_present(self):
        """Gate denominator is the model's input set, not the extractor's
        full output. With 65 model features (5 NaN = 8%) and 149 extra
        extractor-declared features (all NaN), the gate must pass when
        max_nan_ratio=0.30 — the 8% is well under the threshold even
        though the extractor-scope ratio is 71%."""
        gate = self._gate(max_nan_ratio=0.30)
        model_features = [f"model_feat_{i}" for i in range(65)]
        extra_features = [f"extra_feat_{i}" for i in range(149)]
        # 5 of the 65 model features are NaN (8%); every extractor-extra
        # feature is NaN.
        features = {name: 1.0 for name in model_features[5:]}
        features.update({name: float("nan") for name in model_features[:5]})
        features.update({name: float("nan") for name in extra_features})
        result = gate.check(
            {
                "probability": 0.70,
                "model_type": "crypto_ml",
                "_features": features,
                "_model_feature_names": tuple(model_features),
            }
        )
        assert result.passed, f"expected pass; reason={result.reason!r}"
        assert "nan_ratio" in result.details
        assert result.details["nan_ratio"] == "OK"

    def test_nan_ratio_falls_back_to_extractor_scope_without_model_features(self):
        """Pre-D1 callers (no `_model_feature_names`) get the old behaviour:
        denominator = full extractor output. With 130/214 NaN that's 61% —
        well over the 30% threshold."""
        gate = self._gate(max_nan_ratio=0.30)
        features = {
            **{f"good_{i}": 1.0 for i in range(84)},
            **{f"bad_{i}": float("nan") for i in range(130)},
        }
        result = gate.check(
            {
                "probability": 0.70,
                "model_type": "crypto_ml",
                "_features": features,
                # No _model_feature_names — falls back to extractor scope
            }
        )
        assert not result.passed
        assert "feature_nan_ratio" in result.reason
        assert "extractor-scope" in result.reason

    def test_nan_ratio_model_declares_feature_extractor_omits(self):
        """If the model declares a feature the extractor didn't produce,
        that's an upstream bug — it counts as NaN against the model
        denominator. Don't silently shrink to the intersection."""
        gate = self._gate(max_nan_ratio=0.10)
        model_features = ["a", "b", "c", "d"]
        # Extractor only produced 3 of 4 model features; "d" is missing.
        features = {"a": 1.0, "b": 1.0, "c": 1.0}
        result = gate.check(
            {
                "probability": 0.70,
                "model_type": "crypto_ml",
                "_features": features,
                "_model_feature_names": tuple(model_features),
            }
        )
        # 1/4 = 25% > 10% threshold → blocked
        assert not result.passed
        assert "1/4" in result.reason
        assert "model-scope" in result.reason

    # -- Multiple failures --

    def test_multiple_failures_all_reported(self):
        gate = self._gate(
            enforce_dead_zone=True,
            max_expert_failure_ratio=0.5,
        )
        result = gate.check(
            {
                "probability": 0.50,
                "should_trade": False,
                "model_type": "crypto_baseline",
                "expert_failures": 14,
                "active_experts": [],
            },
            context={"data_freshness": {"ohlcv": 99999.0}},
        )
        assert not result.passed
        assert result.checks_failed >= 3
        assert len(result.details) >= 3

    # -- Interval width gate (Check 5) --

    def test_interval_width_disabled_by_default_passes_wide(self):
        # Default max_interval_width=1.0 means the check is opt-in.
        # A pre-2026-05-02 caller passing wide intervals should still pass.
        gate = self._gate()
        result = gate.check(
            {
                "probability": 0.70,
                "prob_lower": 0.10,
                "prob_upper": 0.95,  # width=0.85, but check disabled
            }
        )
        assert result.passed
        assert "interval_width" not in result.details

    def test_interval_width_blocks_when_too_wide(self):
        gate = self._gate(max_interval_width=0.20)
        result = gate.check(
            {
                "probability": 0.70,
                "prob_lower": 0.55,
                "prob_upper": 0.95,  # width=0.40 > 0.20
            }
        )
        assert not result.passed
        assert "interval_width" in result.reason
        assert result.details["interval_width"] == "BLOCKED"

    def test_interval_width_passes_when_tight(self):
        gate = self._gate(max_interval_width=0.20)
        result = gate.check(
            {
                "probability": 0.70,
                "prob_lower": 0.65,
                "prob_upper": 0.78,  # width=0.13 < 0.20
            }
        )
        assert result.passed
        assert result.details["interval_width"] == "OK"

    def test_interval_width_prefers_conformal_over_venn_abers(self):
        # Both conformal and venn-abers intervals are present; the gate
        # must read the conformal pair (typically tighter and more
        # adaptive). If the conformal interval is tight, the gate passes
        # even when the Venn-ABERS interval is wider.
        gate = self._gate(max_interval_width=0.20)
        result = gate.check(
            {
                "probability": 0.70,
                "prob_lower": 0.40,  # Venn-ABERS, width=0.50
                "prob_upper": 0.90,
                "conformal_lower": 0.65,  # tight conformal, width=0.10
                "conformal_upper": 0.75,
            }
        )
        assert result.passed
        assert result.details["interval_width"] == "OK"

    def test_interval_width_skipped_when_intervals_missing(self):
        # No interval fields → check skipped (no false-block on prediction
        # paths that don't compute intervals at all, e.g. baseline BS).
        gate = self._gate(max_interval_width=0.20)
        result = gate.check({"probability": 0.70})
        assert result.passed
        assert "interval_width" not in result.details
