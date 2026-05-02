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
