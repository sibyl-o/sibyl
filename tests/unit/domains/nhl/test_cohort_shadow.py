"""Tests for NHLCohortShadowRunner (W5.3)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from sibyl.domains.nhl.cohort_shadow import (
    NHLCohortRecordResult,
    NHLCohortShadowRunner,
)


class _FakePrediction:
    def __init__(self, probability: float, model_id: str, architecture: str) -> None:
        self.probability = probability
        self.model_id = model_id
        self.architecture = architecture
        self.metadata = {"model_id": model_id, "architecture": architecture, "domain": "nhl"}


class _FakeTabularPredictor:
    def __init__(self, *, model_id: str, architecture: str, prob: float) -> None:
        self.model_id = model_id
        self.architecture = architecture
        self._prob = prob

    def predict(self, features: dict[str, float]) -> _FakePrediction:
        return _FakePrediction(self._prob, self.model_id, self.architecture)


class TestNHLCohortRunner:
    def test_domain_stamped_nhl(self) -> None:
        p = _FakeTabularPredictor(model_id="nhl_v1", architecture="xgb", prob=0.58)
        runner = NHLCohortShadowRunner(predictors=[p])
        assert runner.domain == "nhl"
        captured: list[Any] = []
        with patch.object(
            runner, "_write_decision", side_effect=lambda s: captured.append(s) or True
        ):
            runner.record_contract(
                contract_id="KXNHLGAME-X",
                features={"nhl_v1": {"a": 1.0}},
                base_signal={"side": "yes", "price_cents": 60},
            )
        assert captured[0].domain == "nhl"
        assert captured[0].strategy == "nhl_cohort_shadow"

    def test_records_per_predictor(self) -> None:
        p1 = _FakeTabularPredictor(model_id="nhl_v1", architecture="xgb", prob=0.58)
        p2 = _FakeTabularPredictor(model_id="nhl_bayesian_v1", architecture="bayesian", prob=0.55)
        runner = NHLCohortShadowRunner(predictors=[p1, p2])
        with patch.object(runner, "_write_decision", return_value=True):
            results = runner.record_contract(
                contract_id="KXNHLGAME-X",
                features={"nhl_v1": {"a": 1.0}, "nhl_bayesian_v1": {"a": 1.0}},
                base_signal={"side": "yes"},
            )
        assert len(results) == 2
        assert all(isinstance(r, NHLCohortRecordResult) for r in results)
        assert all(r.recorded for r in results)
