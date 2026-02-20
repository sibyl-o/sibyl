"""Tests for MLB prediction model."""

from __future__ import annotations

import math
import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.mlb.model import MLBPredictionModel, _normal_cdf


@pytest.fixture
def model() -> MLBPredictionModel:
    return MLBPredictionModel()


def _make_meta(
    contract_type: str,
    team: str = "NYY",
    **extra_kwargs,
) -> ContractMetadata:
    extra: dict = {"team": team, "season": 2026, **extra_kwargs}
    return ContractMetadata(
        domain="mlb",
        contract_type=contract_type,
        raw_id=f"KXMLB-26-{contract_type.upper()}-{team}",
        extra=extra,
    )


class TestNormalCdf:
    def test_median_is_half(self) -> None:
        assert _normal_cdf(0.0) == pytest.approx(0.5, abs=1e-9)

    def test_symmetric(self) -> None:
        assert _normal_cdf(1.0) == pytest.approx(1.0 - _normal_cdf(-1.0), abs=1e-9)

    def test_scale_parameter(self) -> None:
        # P(x=2 | loc=2, scale=1) = 0.5
        assert _normal_cdf(2.0, loc=2.0, scale=1.0) == pytest.approx(0.5, abs=1e-9)

    def test_large_positive_approaches_one(self) -> None:
        assert _normal_cdf(10.0) > 0.99

    def test_large_negative_approaches_zero(self) -> None:
        assert _normal_cdf(-10.0) < 0.01


class TestPredictBasic:
    def test_returns_float(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict("KXMLB-26-WIN-NYY", meta)
        assert isinstance(result, float)

    def test_probability_in_unit_interval(self, model: MLBPredictionModel) -> None:
        for contract_type in ("win", "spread", "total"):
            meta = _make_meta(contract_type, line=1.5, direction="over")
            prob = model.predict(f"KXMLB-26-{contract_type.upper()}-NYY", meta)
            assert 0.0 <= prob <= 1.0, f"Out-of-range probability for {contract_type}: {prob}"

    def test_unloaded_model_returns_half(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        assert model.predict("KXMLB-26-WIN-NYY", meta) == pytest.approx(0.5)


class TestPredictFull:
    def test_returns_dict(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert isinstance(result, dict)

    def test_has_probability_key(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert "probability" in result

    def test_has_confidence_key(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert "confidence" in result

    def test_probability_is_float(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert isinstance(result["probability"], float)

    def test_confidence_is_float(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert isinstance(result["confidence"], float)

    def test_unloaded_model_returns_half_zero(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("win")
        result = model.predict_full("KXMLB-26-WIN-NYY", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)


class TestFuturesContracts:
    """Futures contracts should always return 0.5 / 0.0 (no model)."""

    def test_world_series_probability(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("world_series")
        result = model.predict_full("KXMLB-26-WS-NYY", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)

    def test_pennant_probability(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("pennant", league="AL")
        result = model.predict_full("KXMLB-26-PENNANT-AL-NYY", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)

    def test_division_probability(self, model: MLBPredictionModel) -> None:
        meta = _make_meta("division", division="ALE")
        result = model.predict_full("KXMLB-26-DIV-ALE-NYY", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)

    def test_futures_returns_half_even_with_model_dir(self) -> None:
        """Futures return 0.5 regardless of whether models are loaded."""
        model = MLBPredictionModel(model_dir="/nonexistent")
        meta = _make_meta("world_series")
        result = model.predict_full("KXMLB-26-WS-NYY", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)


class TestLoadMissingDir:
    def test_load_missing_dir_is_noop(self) -> None:
        model = MLBPredictionModel(model_dir="/nonexistent/path/that/doesnt/exist")
        model.load()  # Should not raise
        assert not model._loaded

    def test_load_empty_model_dir_is_noop(self) -> None:
        model = MLBPredictionModel(model_dir="")
        model.load()
        assert not model._loaded

    def test_unloaded_after_failed_load(self) -> None:
        model = MLBPredictionModel(model_dir="/nonexistent")
        model.load()
        # Still not loaded — predict should still return 0.5
        meta = _make_meta("win")
        assert model.predict("KXMLB-26-WIN-NYY", meta) == pytest.approx(0.5)


class TestContractProbability:
    """Unit tests for the _contract_probability dispatch method."""

    def test_win_returns_win_prob_directly(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "win",
            home_win_prob=0.65,
            home_spread=0.0,
            total_runs=8.5,
            extra={},
        )
        assert prob == pytest.approx(0.65)

    def test_win_clamped_at_max(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "win",
            home_win_prob=1.0,
            home_spread=0.0,
            total_runs=8.5,
            extra={},
        )
        assert prob <= 0.99

    def test_win_clamped_at_min(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "win",
            home_win_prob=0.0,
            home_spread=0.0,
            total_runs=8.5,
            extra={},
        )
        assert prob >= 0.01

    def test_spread_covers_when_spread_exceeds_line(self, model: MLBPredictionModel) -> None:
        # home_spread=2.0 >> line=0.0 → high probability of covering
        prob = model._contract_probability(
            "spread",
            home_win_prob=0.5,
            home_spread=2.0,
            total_runs=8.5,
            extra={"line": 0.0},
        )
        assert prob > 0.5

    def test_spread_does_not_cover_when_below_line(self, model: MLBPredictionModel) -> None:
        # home_spread=-2.0, line=0.0 → low probability of covering
        prob = model._contract_probability(
            "spread",
            home_win_prob=0.5,
            home_spread=-2.0,
            total_runs=8.5,
            extra={"line": 0.0},
        )
        assert prob < 0.5

    def test_spread_at_line_is_near_half(self, model: MLBPredictionModel) -> None:
        # home_spread exactly equals line → ~50%
        prob = model._contract_probability(
            "spread",
            home_win_prob=0.5,
            home_spread=1.5,
            total_runs=8.5,
            extra={"line": 1.5},
        )
        assert prob == pytest.approx(0.5, abs=0.01)

    def test_total_over_high_when_total_exceeds_line(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_runs=12.0,
            extra={"line": 8.5, "direction": "over"},
        )
        assert prob > 0.5

    def test_total_under_high_when_total_below_line(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_runs=5.0,
            extra={"line": 8.5, "direction": "under"},
        )
        assert prob > 0.5

    def test_total_over_and_under_complement(self, model: MLBPredictionModel) -> None:
        p_over = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_runs=9.0,
            extra={"line": 8.5, "direction": "over"},
        )
        p_under = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_runs=9.0,
            extra={"line": 8.5, "direction": "under"},
        )
        assert p_over + p_under == pytest.approx(1.0, abs=0.01)

    def test_unknown_type_returns_half(self, model: MLBPredictionModel) -> None:
        prob = model._contract_probability(
            "world_series",
            home_win_prob=0.5,
            home_spread=0.0,
            total_runs=8.5,
            extra={},
        )
        assert prob == pytest.approx(0.5)

    def test_probability_always_in_bounds(self, model: MLBPredictionModel) -> None:
        for contract_type in ("win", "spread", "total"):
            extra = {"line": 8.5, "direction": "over"}
            prob = model._contract_probability(
                contract_type,
                home_win_prob=0.5,
                home_spread=0.0,
                total_runs=8.5,
                extra=extra,
            )
            assert 0.01 <= prob <= 0.99, f"Out of bounds for {contract_type}: {prob}"


class TestUnload:
    def test_unload_clears_state(self, model: MLBPredictionModel) -> None:
        model._loaded = True
        model._win_prob_model = object()
        model._spread_model = object()
        model._total_model = object()
        model._feature_names = ["f1", "f2"]

        model.unload()

        assert not model._loaded
        assert model._win_prob_model is None
        assert model._spread_model is None
        assert model._total_model is None
        assert model._feature_names is None
