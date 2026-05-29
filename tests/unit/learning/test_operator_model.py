"""Tests for the operator model (Honcho analog) — advisory approval profile."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.learning.operator_model import OperatorModel, annotate_promotion_payload


def _rows():
    # equities promotions: denied at high corr_vs_v7, approved at low.
    return [
        (
            "PROMOTE",
            {"domain": "equities", "corr_vs_v7": 0.90, "mean_ic": 0.12},
            "denied",
            "op",
            None,
        ),
        (
            "PROMOTE",
            {"domain": "equities", "corr_vs_v7": 0.88, "mean_ic": 0.11},
            "denied",
            "op",
            None,
        ),
        (
            "PROMOTE",
            {"domain": "equities", "corr_vs_v7": 0.50, "mean_ic": 0.14},
            "confirmed",
            "op",
            None,
        ),
        (
            "PROMOTE",
            {"domain": "equities", "corr_vs_v7": 0.45, "mean_ic": 0.15},
            "confirmed",
            "op",
            None,
        ),
        # auto-executed: excluded from learning.
        (
            "PROMOTE",
            {"domain": "equities", "corr_vs_v7": 0.99},
            "consumed",
            "auto",
            {"auto_executed": True},
        ),
    ]


@pytest.fixture
def fit_model(tmp_path):
    db = MagicMock()
    db.fetch_all.return_value = _rows()
    cache = tmp_path / "operator_model.json"
    with patch("sibyl.db.get_db", return_value=db):
        m = OperatorModel(cache_path=cache)
        m.fit()
    return m


class TestFit:
    def test_excludes_auto_executed(self, fit_model) -> None:
        assert fit_model._profile["n_decisions"] == 4

    def test_per_domain_approval_rate(self, fit_model) -> None:
        eq = fit_model._profile["by_domain"]["equities"]
        assert eq["approval_rate"] == 0.5
        assert eq["n_confirmed"] == 2
        assert eq["n_denied"] == 2

    def test_cache_written(self, fit_model) -> None:
        assert fit_model._cache_path.is_file()


class TestPredict:
    def test_high_discriminative_feature_leans_deny(self, fit_model) -> None:
        prob, rationale = fit_model.predict_approval({"domain": "equities", "corr_vs_v7": 0.92})
        assert prob < 0.5
        assert "DENY" in rationale
        assert "corr_vs_v7" in rationale

    def test_low_discriminative_feature_leans_approve(self, fit_model) -> None:
        prob, rationale = fit_model.predict_approval({"domain": "equities", "corr_vs_v7": 0.4})
        assert prob > 0.5
        assert "APPROVE" in rationale

    def test_no_history_returns_neutral(self, tmp_path) -> None:
        db = MagicMock()
        db.fetch_all.return_value = []
        with patch("sibyl.db.get_db", return_value=db):
            m = OperatorModel(cache_path=tmp_path / "m.json")
            m.fit()
            prob, rationale = m.predict_approval({"domain": "crypto"})
        assert prob == 0.5
        assert "No prior" in rationale


class TestAnnotate:
    def test_adds_prediction_keys(self, tmp_path) -> None:
        db = MagicMock()
        db.fetch_all.return_value = _rows()
        with (
            patch("sibyl.db.get_db", return_value=db),
            patch("sibyl.learning.operator_model.DEFAULT_CACHE_PATH", tmp_path / "m.json"),
        ):
            payload = {"domain": "equities", "corr_vs_v7": 0.92}
            out = annotate_promotion_payload(payload)
        assert "predicted_approval" in out
        assert "predicted_rationale" in out

    def test_fail_soft_on_error(self) -> None:
        with patch(
            "sibyl.learning.operator_model.OperatorModel.predict_approval",
            side_effect=RuntimeError("boom"),
        ):
            payload = {"domain": "equities"}
            out = annotate_promotion_payload(payload)
        # Must not raise; payload returned unmodified-ish.
        assert "predicted_approval" not in out
