"""Tests for MLBCohortShadowRunner (W5.3)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from sibyl.domains.mlb.cohort_shadow import (
    MLBCohortRecordResult,
    MLBCohortShadowRunner,
)


class _FakePrediction:
    def __init__(self, probability: float, model_id: str, architecture: str) -> None:
        self.probability = probability
        self.model_id = model_id
        self.architecture = architecture
        self.metadata = {
            "model_id": model_id,
            "architecture": architecture,
            "domain": "mlb",
        }


class _FakeTabularPredictor:
    def __init__(self, *, model_id: str, architecture: str, prob: float) -> None:
        self.model_id = model_id
        self.architecture = architecture
        self._prob = prob

    def predict(self, features: dict[str, float]) -> _FakePrediction:
        return _FakePrediction(self._prob, self.model_id, self.architecture)


class TestMLBCohortRunner:
    def test_domain_stamped_mlb(self) -> None:
        p = _FakeTabularPredictor(model_id="mlb_v1", architecture="xgb", prob=0.6)
        runner = MLBCohortShadowRunner(predictors=[p])
        assert runner.domain == "mlb"
        captured: list[Any] = []
        # Patch both _write_decision (decisions JSONL) and _mirror_to_alpha_ledger
        # (alpha_event_ledger INSERT).  When SIBYL_REGISTRY_BACKEND=pg is set in
        # the environment the constructor resolves a real version from PG, which
        # enables the ledger mirror path — and AmbientDbWriteUnderTest blocks the
        # INSERT.  Mirror is measurement plumbing; these tests verify cohort
        # routing/tagging, not ledger writes.
        with (
            patch.object(
                runner, "_write_decision", side_effect=lambda s: captured.append(s) or True
            ),
            patch.object(runner, "_mirror_to_alpha_ledger", return_value=None),
        ):
            runner.record_contract(
                contract_id="KXMLBGAME-X",
                features={"mlb_v1": {"a": 1.0}},
                base_signal={"side": "yes", "price_cents": 45},
            )
        assert captured[0].domain == "mlb"
        assert captured[0].strategy == "mlb_cohort_shadow"

    def test_records_per_predictor(self) -> None:
        p1 = _FakeTabularPredictor(model_id="mlb_v1", architecture="xgb", prob=0.6)
        p2 = _FakeTabularPredictor(model_id="mlb_bayesian_v1", architecture="bayesian", prob=0.55)
        runner = MLBCohortShadowRunner(predictors=[p1, p2])
        with (
            patch.object(runner, "_write_decision", return_value=True),
            patch.object(runner, "_mirror_to_alpha_ledger", return_value=None),
        ):
            results = runner.record_contract(
                contract_id="KXMLBGAME-X",
                features={"mlb_v1": {"a": 1.0}, "mlb_bayesian_v1": {"a": 1.0}},
                base_signal={"side": "yes"},
            )
        assert len(results) == 2
        assert all(isinstance(r, MLBCohortRecordResult) for r in results)
        assert all(r.recorded for r in results)
