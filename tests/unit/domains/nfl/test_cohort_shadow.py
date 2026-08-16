"""Tests for NFLCohortShadowRunner (W5.1 of 2026-05-18 roadmap)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from sibyl.domains.nfl.cohort_shadow import (
    NFLCohortShadowRunner,
)


@pytest.fixture(autouse=True)
def _no_alpha_ledger_io() -> Any:
    """Block _mirror_to_alpha_ledger from touching PG in unit tests.

    record_contract calls _mirror_to_alpha_ledger after a successful
    _write_decision, which lazily creates AlphaEventLedger and writes a
    row. The ambient-pool write guard raises AmbientDbWriteUnderTest in
    unit-test context. Patch at the class level so all tests in this
    module stay focused on signal-stitching and stats behaviour.
    """
    with patch(
        "sibyl.domains.shared.cohort_runner.TabularCohortShadowRunner._mirror_to_alpha_ledger"
    ):
        yield


# ─────────────────────────────────────────────────────────────────────
# Fake predictor — duck-types TabularSingleExpertPredictor
# ─────────────────────────────────────────────────────────────────────


class _FakePrediction:
    def __init__(self, probability: float, model_id: str, architecture: str) -> None:
        self.probability = probability
        self.model_id = model_id
        self.architecture = architecture
        self.metadata = {
            "model_id": model_id,
            "architecture": architecture,
            "domain": "nfl",
        }


class _FakeTabularPredictor:
    def __init__(self, *, model_id: str, architecture: str, prob: float) -> None:
        self.model_id = model_id
        self.architecture = architecture
        self._prob = prob

    def predict(self, features: dict[str, float]) -> _FakePrediction:
        return _FakePrediction(self._prob, self.model_id, self.architecture)


class _BrokenPredictor:
    def __init__(self, *, model_id: str) -> None:
        self.model_id = model_id
        self.architecture = "xgboost_binary"

    def predict(self, features: dict[str, float]) -> _FakePrediction:
        raise RuntimeError(f"{self.model_id} blew up")


# ─────────────────────────────────────────────────────────────────────
# Construction invariants
# ─────────────────────────────────────────────────────────────────────


class TestConstruction:
    def test_requires_at_least_one_predictor(self) -> None:
        with pytest.raises(ValueError, match="at least one predictor"):
            NFLCohortShadowRunner(predictors=[])

    def test_rejects_duplicate_model_ids(self) -> None:
        p1 = _FakeTabularPredictor(model_id="nfl_v3", architecture="xgb", prob=0.5)
        p2 = _FakeTabularPredictor(model_id="nfl_v3", architecture="bayesian", prob=0.6)
        with pytest.raises(ValueError, match="duplicate predictor"):
            NFLCohortShadowRunner(predictors=[p1, p2])

    def test_model_ids_and_architectures_preserved(self) -> None:
        p1 = _FakeTabularPredictor(model_id="nfl_v3", architecture="xgboost_binary", prob=0.5)
        p2 = _FakeTabularPredictor(model_id="nfl_bayesian", architecture="bayesian", prob=0.7)
        r = NFLCohortShadowRunner(predictors=[p1, p2])
        assert r.model_ids == ("nfl_v3", "nfl_bayesian")
        assert r.architectures == ("xgboost_binary", "bayesian")


# ─────────────────────────────────────────────────────────────────────
# record_contract orchestration
# ─────────────────────────────────────────────────────────────────────


class TestRecordContract:
    def _runner(self, predictors: list[Any]) -> NFLCohortShadowRunner:
        return NFLCohortShadowRunner(predictors=predictors)

    def test_records_one_row_per_predictor(self) -> None:
        p1 = _FakeTabularPredictor(model_id="nfl_v3", architecture="xgboost_binary", prob=0.6)
        p2 = _FakeTabularPredictor(model_id="nfl_v4", architecture="xgboost_binary", prob=0.55)
        r = self._runner([p1, p2])

        with patch.object(r, "_write_decision", return_value=True) as mock_write:
            results = r.record_contract(
                contract_id="KXNFLGAME-X-Y-Z-KC",
                features={
                    "nfl_v3": {"a": 1.0},
                    "nfl_v4": {"a": 1.0},
                },
                base_signal={"side": "yes", "price_cents": 45, "edge_cents": 5},
            )

        assert len(results) == 2
        assert all(r.recorded for r in results)
        assert mock_write.call_count == 2
        assert r.stats.contracts_processed == 1
        assert r.stats.rows_recorded == 2
        assert r.stats.rows_skipped == 0

    def test_missing_features_marks_skipped(self) -> None:
        p1 = _FakeTabularPredictor(model_id="nfl_v3", architecture="xgb", prob=0.6)
        p2 = _FakeTabularPredictor(model_id="nfl_v4", architecture="xgb", prob=0.55)
        r = self._runner([p1, p2])

        with patch.object(r, "_write_decision", return_value=True):
            results = r.record_contract(
                contract_id="KXNFLGAME-X-Y",
                features={"nfl_v3": {"a": 1.0}},  # nfl_v4 omitted
                base_signal={"side": "yes", "price_cents": 45},
            )

        by_id = {r.model_id: r for r in results}
        assert by_id["nfl_v3"].recorded is True
        assert by_id["nfl_v4"].recorded is False
        assert by_id["nfl_v4"].reason == "no_features"
        assert r.stats.rows_recorded == 1
        assert r.stats.rows_skipped == 1

    def test_predictor_failure_isolated_to_one_row(self) -> None:
        p1 = _FakeTabularPredictor(model_id="nfl_v3", architecture="xgb", prob=0.6)
        p2 = _BrokenPredictor(model_id="nfl_v4")
        r = self._runner([p1, p2])

        with patch.object(r, "_write_decision", return_value=True):
            results = r.record_contract(
                contract_id="KXNFLGAME-Z",
                features={"nfl_v3": {"a": 1.0}, "nfl_v4": {"a": 1.0}},
                base_signal={"side": "yes", "price_cents": 45},
            )

        by_id = {r.model_id: r for r in results}
        assert by_id["nfl_v3"].recorded is True
        assert by_id["nfl_v4"].recorded is False
        assert by_id["nfl_v4"].reason.startswith("predict_failed:")
        assert r.stats.errors_by_model.get("nfl_v4") == 1
        assert r.stats.rows_recorded == 1

    def test_ledger_write_failure_marked(self) -> None:
        p1 = _FakeTabularPredictor(model_id="nfl_v3", architecture="xgb", prob=0.6)
        r = self._runner([p1])

        with patch.object(r, "_write_decision", return_value=False):
            results = r.record_contract(
                contract_id="KXNFLGAME-W",
                features={"nfl_v3": {"a": 1.0}},
                base_signal={"side": "yes", "price_cents": 45},
            )

        assert results[0].recorded is False
        assert results[0].reason == "ledger_write_failed"
        assert r.stats.rows_skipped == 1


# ─────────────────────────────────────────────────────────────────────
# Signal stitching — model_id is load-bearing
# ─────────────────────────────────────────────────────────────────────


class TestSignalStitching:
    def test_synthetic_signal_carries_model_id_in_metadata(self) -> None:
        p1 = _FakeTabularPredictor(model_id="nfl_v3", architecture="xgboost_binary", prob=0.62)
        r = NFLCohortShadowRunner(predictors=[p1])

        captured: list[Any] = []

        def _capture(signal: Any) -> bool:
            captured.append(signal)
            return True

        with patch.object(r, "_write_decision", side_effect=_capture):
            r.record_contract(
                contract_id="KXNFLGAME-X",
                features={"nfl_v3": {"a": 1.0}},
                base_signal={"side": "yes", "price_cents": 45, "edge_cents": 5},
            )

        assert len(captured) == 1
        sig = captured[0]
        assert sig.contract_id == "KXNFLGAME-X"
        assert sig.domain == "nfl"
        assert sig.metadata["model_id"] == "nfl_v3"
        assert sig.metadata["architecture"] == "xgboost_binary"
        assert sig.model_prob == pytest.approx(0.62)

    def test_caller_metadata_cannot_override_model_id(self) -> None:
        """Even if caller passes stale model_id in base_signal.metadata,
        the prediction's metadata must win — tournament scoring depends
        on the correct model_id stamp."""
        p1 = _FakeTabularPredictor(model_id="nfl_v3", architecture="xgb", prob=0.5)
        r = NFLCohortShadowRunner(predictors=[p1])

        captured: list[Any] = []
        with patch.object(r, "_write_decision", side_effect=lambda s: captured.append(s) or True):
            r.record_contract(
                contract_id="KXNFLGAME-X",
                features={"nfl_v3": {"a": 1.0}},
                base_signal={
                    "side": "yes",
                    "price_cents": 45,
                    "metadata": {"model_id": "STALE_VALUE"},
                },
            )

        assert captured[0].metadata["model_id"] == "nfl_v3"
