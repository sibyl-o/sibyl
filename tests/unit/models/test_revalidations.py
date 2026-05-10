"""Unit tests for the model_revalidations gate logic + config_hash.

The repo (RevalidationsRepository) requires a live PG and is exercised
in tests/integration. This file covers the pure-function pieces:
apply_gate's 3-tier verdict and compute_config_hash's reproducibility.
"""

from __future__ import annotations

import pytest

from sibyl.models.revalidations import (
    HALT_IC_THRESHOLD,
    PASS_HIT_THRESHOLD,
    PASS_IC_THRESHOLD,
    PASS_IR_THRESHOLD,
    RevalidationVerdict,
    apply_gate,
    compute_config_hash,
)


class TestApplyGate:
    """Verdicts from §5.1 of docs/audits/2026-05-10-v7-validation-status.md."""

    def test_pass_when_all_three_thresholds_met(self):
        v = apply_gate(new_ic=0.139, new_ic_ir=1.056, new_hit_rate=0.892)
        assert v.verdict == "PASS"

    def test_pass_at_exact_thresholds(self):
        v = apply_gate(
            new_ic=PASS_IC_THRESHOLD,
            new_ic_ir=PASS_IR_THRESHOLD,
            new_hit_rate=PASS_HIT_THRESHOLD,
        )
        assert v.verdict == "PASS"

    def test_warn_when_ic_in_band_regardless_of_ir_or_hit(self):
        # Doc says "0.08-0.111 → varies / WARN", IR/hit don't downgrade.
        v = apply_gate(new_ic=0.10, new_ic_ir=0.5, new_hit_rate=0.5)
        assert v.verdict == "WARN"

    def test_pass_strict_inequality_below_ic_falls_to_warn(self):
        # IR + hit clear, but IC just below the PASS bar.
        v = apply_gate(new_ic=PASS_IC_THRESHOLD - 1e-6, new_ic_ir=1.0, new_hit_rate=0.9)
        assert v.verdict == "WARN"

    def test_pass_requires_all_three_ir_short_falls_to_warn(self):
        v = apply_gate(new_ic=0.139, new_ic_ir=0.83, new_hit_rate=0.9)
        assert v.verdict == "WARN"

    def test_pass_requires_all_three_hit_short_falls_to_warn(self):
        v = apply_gate(new_ic=0.139, new_ic_ir=1.05, new_hit_rate=0.84)
        assert v.verdict == "WARN"

    def test_halt_when_ic_below_floor(self):
        v = apply_gate(new_ic=0.05, new_ic_ir=1.0, new_hit_rate=1.0)
        assert v.verdict == "HALT"

    def test_halt_at_ic_just_below_floor(self):
        v = apply_gate(new_ic=HALT_IC_THRESHOLD - 1e-6, new_ic_ir=1.0, new_hit_rate=1.0)
        assert v.verdict == "HALT"

    def test_warn_at_ic_exact_floor_inclusive(self):
        # Floor is inclusive: IC == 0.08 → WARN, not HALT.
        v = apply_gate(new_ic=HALT_IC_THRESHOLD, new_ic_ir=0.5, new_hit_rate=0.5)
        assert v.verdict == "WARN"

    def test_threshold_pass_carries_metric_floor(self):
        v = apply_gate(new_ic=0.139, new_ic_ir=1.056, new_hit_rate=0.892)
        assert v.threshold_pass == {
            "ic": PASS_IC_THRESHOLD,
            "ir": PASS_IR_THRESHOLD,
            "hit": PASS_HIT_THRESHOLD,
            "halt_ic": HALT_IC_THRESHOLD,
        }

    def test_returned_metrics_round_trip(self):
        v = apply_gate(new_ic=0.123, new_ic_ir=0.95, new_hit_rate=0.88)
        assert v.new_ic == pytest.approx(0.123)
        assert v.new_ic_ir == pytest.approx(0.95)
        assert v.new_hit_rate == pytest.approx(0.88)


class TestComputeConfigHash:
    def test_deterministic(self):
        h1 = compute_config_hash(
            horizon_days=90,
            ranker="lambdarank",
            features_sha="abc123",
            sample_freq="weekly",
        )
        h2 = compute_config_hash(
            horizon_days=90,
            ranker="lambdarank",
            features_sha="abc123",
            sample_freq="weekly",
        )
        assert h1 == h2

    def test_changes_when_horizon_changes(self):
        h1 = compute_config_hash(
            horizon_days=90, ranker="lambdarank", features_sha="abc", sample_freq="weekly"
        )
        h2 = compute_config_hash(
            horizon_days=30, ranker="lambdarank", features_sha="abc", sample_freq="weekly"
        )
        assert h1 != h2

    def test_changes_when_features_change(self):
        h1 = compute_config_hash(
            horizon_days=90, ranker="lambdarank", features_sha="abc", sample_freq="weekly"
        )
        h2 = compute_config_hash(
            horizon_days=90, ranker="lambdarank", features_sha="def", sample_freq="weekly"
        )
        assert h1 != h2

    def test_changes_when_thresholds_change(self):
        h1 = compute_config_hash(
            horizon_days=90,
            ranker="lambdarank",
            features_sha="abc",
            sample_freq="weekly",
            thresholds={"ic": 0.111, "ir": 0.84, "hit": 0.85, "halt_ic": 0.08},
        )
        h2 = compute_config_hash(
            horizon_days=90,
            ranker="lambdarank",
            features_sha="abc",
            sample_freq="weekly",
            thresholds={"ic": 0.10, "ir": 0.84, "hit": 0.85, "halt_ic": 0.08},
        )
        assert h1 != h2

    def test_returns_64_char_sha(self):
        h = compute_config_hash(
            horizon_days=90, ranker="lambdarank", features_sha="abc", sample_freq="weekly"
        )
        assert len(h) == 64
        assert all(c in "0123456789abcdef" for c in h)


def test_revalidation_verdict_immutable():
    v = RevalidationVerdict(
        verdict="PASS",
        new_ic=0.139,
        new_ic_ir=1.056,
        new_hit_rate=0.892,
        threshold_pass={"ic": 0.111, "ir": 0.84, "hit": 0.85, "halt_ic": 0.08},
    )
    with pytest.raises(Exception):  # frozen dataclass → FrozenInstanceError
        v.verdict = "HALT"  # type: ignore[misc]
