"""Tests for NHL prediction model."""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.nhl.model import NHLPredictionModel, _normal_cdf


@pytest.fixture
def model() -> NHLPredictionModel:
    return NHLPredictionModel()


def _make_meta(
    contract_type: str,
    team: str = "BOS",
    **extra_kwargs,
) -> ContractMetadata:
    extra: dict = {"team": team, "season": 2026, **extra_kwargs}
    return ContractMetadata(
        domain="nhl",
        contract_type=contract_type,
        raw_id=f"KXNHL-26-{team}",
        extra=extra,
    )


class TestNormalCdf:
    def test_median_is_half(self) -> None:
        assert _normal_cdf(0.0) == pytest.approx(0.5, abs=1e-9)

    def test_symmetric(self) -> None:
        assert _normal_cdf(1.0) == pytest.approx(1.0 - _normal_cdf(-1.0), abs=1e-9)

    def test_scale_parameter(self) -> None:
        assert _normal_cdf(2.0, loc=2.0, scale=1.0) == pytest.approx(0.5, abs=1e-9)

    def test_large_positive_approaches_one(self) -> None:
        assert _normal_cdf(10.0) > 0.99

    def test_large_negative_approaches_zero(self) -> None:
        assert _normal_cdf(-10.0) < 0.01

    def test_known_value_1_96(self) -> None:
        assert _normal_cdf(1.96) == pytest.approx(0.975, abs=0.001)


class TestPredictBasic:
    def test_returns_float(self, model: NHLPredictionModel) -> None:
        meta = _make_meta("moneyline", is_home=True)
        result = model.predict("test", meta)
        assert isinstance(result, float)

    def test_probability_in_unit_interval(self, model: NHLPredictionModel) -> None:
        for ct in ("moneyline", "puck_line", "total"):
            meta = _make_meta(ct, is_home=True, line=1.5, direction="over")
            prob = model.predict("test", meta)
            assert 0.0 <= prob <= 1.0, f"Out-of-range probability for {ct}: {prob}"

    def test_unloaded_model_returns_half(self, model: NHLPredictionModel) -> None:
        meta = _make_meta("moneyline", is_home=True)
        assert model.predict("test", meta) == pytest.approx(0.5)


class TestPredictFull:
    def test_returns_dict(self, model: NHLPredictionModel) -> None:
        meta = _make_meta("moneyline", is_home=True)
        result = model.predict_full("test", meta)
        assert isinstance(result, dict)

    def test_has_probability_key(self, model: NHLPredictionModel) -> None:
        meta = _make_meta("moneyline", is_home=True)
        result = model.predict_full("test", meta)
        assert "probability" in result

    def test_has_confidence_key(self, model: NHLPredictionModel) -> None:
        meta = _make_meta("moneyline", is_home=True)
        result = model.predict_full("test", meta)
        assert "confidence" in result

    def test_probability_is_float(self, model: NHLPredictionModel) -> None:
        meta = _make_meta("moneyline", is_home=True)
        result = model.predict_full("test", meta)
        assert isinstance(result["probability"], float)

    def test_unloaded_model_returns_half_zero(self, model: NHLPredictionModel) -> None:
        meta = _make_meta("moneyline", is_home=True)
        result = model.predict_full("test", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)


class TestFuturesContracts:
    def test_stanley_cup(self, model: NHLPredictionModel) -> None:
        meta = _make_meta("stanley_cup")
        result = model.predict_full("test", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)

    def test_conference(self, model: NHLPredictionModel) -> None:
        meta = _make_meta("conference", conference="E")
        result = model.predict_full("test", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)

    def test_division(self, model: NHLPredictionModel) -> None:
        meta = _make_meta("division", division="ATL")
        result = model.predict_full("test", meta)
        assert result["probability"] == pytest.approx(0.5)
        assert result["confidence"] == pytest.approx(0.0)

    def test_futures_with_model_dir_still_returns_half(self) -> None:
        model = NHLPredictionModel(model_dir="/nonexistent")
        meta = _make_meta("stanley_cup")
        result = model.predict_full("test", meta)
        assert result["probability"] == pytest.approx(0.5)


class TestLoadMissingDir:
    def test_load_missing_pinned_dir_raises(self) -> None:
        model = NHLPredictionModel(model_dir="/nonexistent/path")
        with pytest.raises(RuntimeError, match="configured.*not exist"):
            model.load()
        assert not model._loaded

    def test_load_empty_model_dir_is_noop(self) -> None:
        model = NHLPredictionModel(model_dir="")
        model.load()
        assert not model._loaded

    def test_unloaded_after_failed_load(self) -> None:
        model = NHLPredictionModel(model_dir="/nonexistent")
        with pytest.raises(RuntimeError, match="configured.*not exist"):
            model.load()
        meta = _make_meta("moneyline", is_home=True)
        assert model.predict("test", meta) == pytest.approx(0.5)

    def test_load_idempotent(self) -> None:
        model = NHLPredictionModel(model_dir="")
        model.load()
        model.load()  # second call should be a no-op
        assert not model._loaded


class TestContractProbability:
    def test_moneyline_home(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "moneyline",
            home_win_prob=0.65,
            home_spread=0.0,
            total_goals=6.0,
            extra={"is_home": True},
        )
        assert prob == pytest.approx(0.65)

    def test_moneyline_away(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "moneyline",
            home_win_prob=0.65,
            home_spread=0.0,
            total_goals=6.0,
            extra={"is_home": False},
        )
        assert prob == pytest.approx(0.35)

    def test_moneyline_clamped_at_max(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "moneyline",
            home_win_prob=1.0,
            home_spread=0.0,
            total_goals=6.0,
            extra={"is_home": True},
        )
        assert prob <= 0.99

    def test_moneyline_clamped_at_min(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "moneyline",
            home_win_prob=0.0,
            home_spread=0.0,
            total_goals=6.0,
            extra={"is_home": True},
        )
        assert prob >= 0.01

    def test_puck_line_covers_when_spread_exceeds_line(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "puck_line",
            home_win_prob=0.5,
            home_spread=2.0,
            total_goals=6.0,
            extra={"line": 0.0, "is_home": True},
        )
        assert prob > 0.5

    def test_puck_line_does_not_cover(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "puck_line",
            home_win_prob=0.5,
            home_spread=-2.0,
            total_goals=6.0,
            extra={"line": 0.0, "is_home": True},
        )
        assert prob < 0.5

    def test_puck_line_at_line_is_near_half(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "puck_line",
            home_win_prob=0.5,
            home_spread=1.5,
            total_goals=6.0,
            extra={"line": 1.5, "is_home": True},
        )
        assert prob == pytest.approx(0.5, abs=0.01)

    def test_puck_line_away_team(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "puck_line",
            home_win_prob=0.5,
            home_spread=2.0,
            total_goals=6.0,
            extra={"line": 0.0, "is_home": False},
        )
        # Away team with home spread of +2 means away is losing, so low prob
        assert prob < 0.5

    def test_total_over_high_when_exceeds_line(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_goals=10.0,
            extra={"line": 6.0, "direction": "over"},
        )
        assert prob > 0.5

    def test_total_under_high_when_below_line(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_goals=4.0,
            extra={"line": 6.0, "direction": "under"},
        )
        assert prob > 0.5

    def test_total_over_and_under_complement(self, model: NHLPredictionModel) -> None:
        p_over = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_goals=6.5,
            extra={"line": 6.0, "direction": "over"},
        )
        p_under = model._contract_probability(
            "total",
            home_win_prob=0.5,
            home_spread=0.0,
            total_goals=6.5,
            extra={"line": 6.0, "direction": "under"},
        )
        assert p_over + p_under == pytest.approx(1.0, abs=0.01)

    def test_unknown_type_returns_half(self, model: NHLPredictionModel) -> None:
        prob = model._contract_probability(
            "stanley_cup",
            home_win_prob=0.5,
            home_spread=0.0,
            total_goals=6.0,
            extra={},
        )
        assert prob == pytest.approx(0.5)

    def test_all_types_in_bounds(self, model: NHLPredictionModel) -> None:
        for ct in ("moneyline", "puck_line", "total"):
            extra = {"line": 6.0, "direction": "over", "is_home": True}
            prob = model._contract_probability(
                ct,
                home_win_prob=0.5,
                home_spread=0.0,
                total_goals=6.0,
                extra=extra,
            )
            assert 0.01 <= prob <= 0.99, f"Out of bounds for {ct}: {prob}"


class TestUnload:
    def test_unload_clears_state(self, model: NHLPredictionModel) -> None:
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
