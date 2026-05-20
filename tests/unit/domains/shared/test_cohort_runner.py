"""Tests for the shared TabularCohortShadowRunner (W5.2)."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from sibyl.domains.shared.cohort_runner import (
    CohortRecordResult,
    TabularCohortShadowRunner,
)


class _FakePrediction:
    def __init__(self, probability: float, model_id: str, architecture: str) -> None:
        self.probability = probability
        self.model_id = model_id
        self.architecture = architecture
        self.metadata = {
            "model_id": model_id,
            "architecture": architecture,
        }


class _FakeTabularPredictor:
    def __init__(self, *, model_id: str, architecture: str, prob: float) -> None:
        self.model_id = model_id
        self.architecture = architecture
        self._prob = prob

    def predict(self, features: dict[str, float]) -> _FakePrediction:
        return _FakePrediction(self._prob, self.model_id, self.architecture)


class TestDomainStamping:
    """The runner stamps ``signal.domain`` from the constructor arg —
    this is the load-bearing differentiation between NFL/MLB/NHL/etc."""

    def test_domain_stamped_into_signal(self) -> None:
        p = _FakeTabularPredictor(model_id="mlb_v1", architecture="xgboost", prob=0.6)
        runner = TabularCohortShadowRunner(domain="mlb", predictors=[p])

        captured: list[Any] = []
        with patch.object(
            runner, "_write_decision", side_effect=lambda s: captured.append(s) or True
        ):
            runner.record_contract(
                contract_id="KXMLBGAME-X",
                features={"mlb_v1": {"a": 1.0}},
                base_signal={"side": "yes", "price_cents": 45},
                strategy="mlb_cohort_shadow",
            )

        assert len(captured) == 1
        assert captured[0].domain == "mlb"
        assert captured[0].strategy == "mlb_cohort_shadow"

    def test_distinct_domain_per_runner(self) -> None:
        nfl_p = _FakeTabularPredictor(model_id="nfl_v3", architecture="xgb", prob=0.6)
        nhl_p = _FakeTabularPredictor(model_id="nhl_v1", architecture="xgb", prob=0.55)
        nfl_runner = TabularCohortShadowRunner(domain="nfl", predictors=[nfl_p])
        nhl_runner = TabularCohortShadowRunner(domain="nhl", predictors=[nhl_p])

        nfl_sigs: list[Any] = []
        nhl_sigs: list[Any] = []
        with patch.object(
            nfl_runner, "_write_decision", side_effect=lambda s: nfl_sigs.append(s) or True
        ):
            with patch.object(
                nhl_runner, "_write_decision", side_effect=lambda s: nhl_sigs.append(s) or True
            ):
                nfl_runner.record_contract(
                    contract_id="KXNFLGAME-X",
                    features={"nfl_v3": {"a": 1.0}},
                    base_signal={"side": "yes", "price_cents": 45},
                    strategy="nfl_cohort_shadow",
                )
                nhl_runner.record_contract(
                    contract_id="KXNHLGAME-Y",
                    features={"nhl_v1": {"a": 1.0}},
                    base_signal={"side": "yes", "price_cents": 60},
                    strategy="nhl_cohort_shadow",
                )

        assert nfl_sigs[0].domain == "nfl"
        assert nhl_sigs[0].domain == "nhl"


class TestConstructionInvariants:
    def test_requires_at_least_one_predictor(self) -> None:
        with pytest.raises(ValueError, match="requires at least one predictor"):
            TabularCohortShadowRunner(domain="nfl", predictors=[])

    def test_rejects_duplicate_model_ids(self) -> None:
        p1 = _FakeTabularPredictor(model_id="dup", architecture="xgb", prob=0.5)
        p2 = _FakeTabularPredictor(model_id="dup", architecture="bayesian", prob=0.6)
        with pytest.raises(ValueError, match="duplicate predictor model_id"):
            TabularCohortShadowRunner(domain="mlb", predictors=[p1, p2])

    def test_record_contract_returns_one_result_per_predictor(self) -> None:
        p1 = _FakeTabularPredictor(model_id="a", architecture="xgb", prob=0.5)
        p2 = _FakeTabularPredictor(model_id="b", architecture="bayesian", prob=0.7)
        runner = TabularCohortShadowRunner(domain="nhl", predictors=[p1, p2])
        with patch.object(runner, "_write_decision", return_value=True):
            results = runner.record_contract(
                contract_id="X",
                features={"a": {"x": 1.0}, "b": {"x": 1.0}},
                base_signal={"side": "yes"},
                strategy="nhl_cohort_shadow",
            )
        assert len(results) == 2
        assert all(isinstance(r, CohortRecordResult) for r in results)
        assert all(r.recorded for r in results)
