"""Tests for model validation gates."""

from __future__ import annotations

import pytest

from sibyl.supervisor.validation import validate_candidate


class TestValidateCandidate:
    def test_passes_when_better(self):
        """Candidate with better metrics passes."""
        result = validate_candidate(
            candidate_metrics={"accuracy": 0.65, "auc": 0.70, "n_features": 30},
            production_metrics={"accuracy": 0.60, "auc": 0.65},
        )
        assert result.passed
        assert all(c["passed"] for c in result.checks)

    def test_passes_with_tolerance(self):
        """Candidate within tolerance passes."""
        result = validate_candidate(
            candidate_metrics={"accuracy": 0.59, "auc": 0.63, "n_features": 10},
            production_metrics={"accuracy": 0.60, "auc": 0.65},
            accuracy_tolerance=0.02,
            auc_tolerance=0.03,
        )
        assert result.passed

    def test_fails_accuracy(self):
        """Candidate below accuracy tolerance fails."""
        result = validate_candidate(
            candidate_metrics={"accuracy": 0.50, "auc": 0.70, "n_features": 10},
            production_metrics={"accuracy": 0.60, "auc": 0.65},
            accuracy_tolerance=0.02,
        )
        assert not result.passed
        failed = [c["name"] for c in result.checks if not c["passed"]]
        assert "accuracy" in failed

    def test_fails_auc(self):
        """Candidate below AUC tolerance fails."""
        result = validate_candidate(
            candidate_metrics={"accuracy": 0.60, "auc": 0.55, "n_features": 10},
            production_metrics={"accuracy": 0.60, "auc": 0.65},
            auc_tolerance=0.03,
        )
        assert not result.passed
        failed = [c["name"] for c in result.checks if not c["passed"]]
        assert "auc" in failed

    def test_fails_brier(self):
        """Candidate with worse Brier score fails."""
        result = validate_candidate(
            candidate_metrics={"brier_score": 0.30, "n_features": 10},
            production_metrics={"brier_score": 0.20},
            brier_tolerance=0.02,
        )
        assert not result.passed
        failed = [c["name"] for c in result.checks if not c["passed"]]
        assert "brier_score" in failed

    def test_fails_min_features(self):
        """Candidate with too few features fails."""
        result = validate_candidate(
            candidate_metrics={"accuracy": 0.70, "n_features": 2},
            production_metrics={"accuracy": 0.60},
            min_features=5,
        )
        assert not result.passed
        failed = [c["name"] for c in result.checks if not c["passed"]]
        assert "min_features" in failed

    def test_no_production_passes(self):
        """No production model → candidate passes (except min_features)."""
        result = validate_candidate(
            candidate_metrics={"accuracy": 0.40, "auc": 0.50, "n_features": 10},
            production_metrics=None,
        )
        assert result.passed

    def test_missing_metrics_skipped(self):
        """Missing metrics are skipped, not failed."""
        result = validate_candidate(
            candidate_metrics={"n_features": 10},
            production_metrics={"accuracy": 0.60},
        )
        assert result.passed
        skipped = [c for c in result.checks if "skipped" in c.get("detail", "")]
        assert len(skipped) >= 1

    def test_roc_auc_alias(self):
        """roc_auc is accepted as alias for auc."""
        result = validate_candidate(
            candidate_metrics={"roc_auc": 0.70, "n_features": 10},
            production_metrics={"roc_auc": 0.65},
        )
        assert result.passed
        auc_check = [c for c in result.checks if c["name"] == "auc"][0]
        assert auc_check["passed"]

    def test_result_contains_metrics(self):
        """ValidationResult contains both candidate and production metrics."""
        result = validate_candidate(
            candidate_metrics={"accuracy": 0.65, "n_features": 10},
            production_metrics={"accuracy": 0.60},
        )
        assert result.candidate_metrics["accuracy"] == 0.65
        assert result.production_metrics["accuracy"] == 0.60
