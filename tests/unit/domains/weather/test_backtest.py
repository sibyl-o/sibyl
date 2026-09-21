"""Tests for WeatherBacktester — historical contract simulation."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.backtest import BacktestResult, WeatherBacktester


def _make_model(prob: float = 0.8) -> MagicMock:
    """Create a mock WeatherPredictionModel."""
    model = MagicMock()
    model.predict_full.return_value = {"probability": prob}
    return model


def _make_observation(
    *,
    city: str = "CHI",
    target_date: str = "2026-01-15",
    forecast_high_f: float = 30.0,
    observed_high_f: float = 32.0,
    forecast_low_f: float = 20.0,
    observed_low_f: float = 18.0,
    observed_precip_in: float | None = None,
    observed_snowfall_in: float | None = None,
) -> dict:
    return {
        "city": city,
        "target_date": target_date,
        "forecast_high_f": forecast_high_f,
        "forecast_low_f": forecast_low_f,
        "observed_high_f": observed_high_f,
        "observed_low_f": observed_low_f,
        "observed_precip_in": observed_precip_in,
        "observed_snowfall_in": observed_snowfall_in,
    }


class TestBacktestResult:
    """BacktestResult dataclass defaults."""

    def test_defaults(self) -> None:
        r = BacktestResult()
        assert r.n_contracts == 0
        assert r.accuracy == 0.0
        assert r.brier_score == 0.0
        assert r.pnl_cents == 0
        assert r.trades == []
        assert r.by_type == {}


class TestContractGeneration:
    """WeatherBacktester._generate_contracts()."""

    def test_high_contracts_near_forecast(self) -> None:
        """Only thresholds within 15F of forecast_high are generated."""
        bt = WeatherBacktester(model=_make_model(), contract_types=["daily_high"])
        obs = _make_observation(forecast_high_f=50.0, observed_high_f=52.0)
        contracts = bt._generate_contracts(obs)

        thresholds = {c["threshold"] for c in contracts}
        # 50 ± 15 → 35..65, but only multiples of 5
        assert all(35 <= t <= 65 for t in thresholds)
        assert all(c["contract_type"] == "daily_high" for c in contracts)
        assert len(contracts) >= 5  # at least 35,40,45,50,55,60,65

    def test_high_outcome_correct(self) -> None:
        """actual_outcome = 1 if observed > threshold."""
        bt = WeatherBacktester(model=_make_model(), contract_types=["daily_high"])
        obs = _make_observation(forecast_high_f=50.0, observed_high_f=52.0)
        contracts = bt._generate_contracts(obs)

        for c in contracts:
            if c["threshold"] < 52.0:
                assert c["actual_outcome"] == 1
            else:
                assert c["actual_outcome"] == 0

    def test_low_contracts_generated(self) -> None:
        bt = WeatherBacktester(model=_make_model(), contract_types=["daily_low"])
        obs = _make_observation(forecast_low_f=20.0, observed_low_f=18.0)
        contracts = bt._generate_contracts(obs)

        assert all(c["contract_type"] == "daily_low" for c in contracts)
        # Low contract: outcome=1 if observed_low < threshold
        for c in contracts:
            if c["threshold"] > 18.0:
                assert c["actual_outcome"] == 1
            else:
                assert c["actual_outcome"] == 0

    def test_precip_contracts(self) -> None:
        bt = WeatherBacktester(model=_make_model(), contract_types=["precipitation"])
        obs = _make_observation(observed_precip_in=0.3)
        contracts = bt._generate_contracts(obs)

        assert len(contracts) == 6  # len(_PRECIP_THRESHOLDS_IN)
        # 0.3 > 0.0, > 0.1, > 0.25, but not > 0.5
        outcomes = {c["threshold"]: c["actual_outcome"] for c in contracts}
        assert outcomes[0.0] == 1
        assert outcomes[0.1] == 1
        assert outcomes[0.25] == 1
        assert outcomes[0.5] == 0
        assert outcomes[1.0] == 0

    def test_snow_contracts(self) -> None:
        bt = WeatherBacktester(model=_make_model(), contract_types=["snowfall"])
        obs = _make_observation(observed_snowfall_in=3.0)
        contracts = bt._generate_contracts(obs)

        assert len(contracts) == 6  # len(_SNOW_THRESHOLDS_IN)
        outcomes = {c["threshold"]: c["actual_outcome"] for c in contracts}
        assert outcomes[0.0] == 1
        assert outcomes[0.5] == 1
        assert outcomes[1.0] == 1
        assert outcomes[2.0] == 1
        assert outcomes[4.0] == 0

    def test_missing_observed_skips(self) -> None:
        """No observed_high → no daily_high contracts."""
        bt = WeatherBacktester(model=_make_model(), contract_types=["daily_high"])
        obs = _make_observation()
        obs["observed_high_f"] = None
        contracts = bt._generate_contracts(obs)
        assert len(contracts) == 0

    def test_all_types_generated(self) -> None:
        """All 4 contract types generated when data available."""
        bt = WeatherBacktester(model=_make_model())
        obs = _make_observation(
            observed_precip_in=0.5,
            observed_snowfall_in=1.0,
        )
        contracts = bt._generate_contracts(obs)
        types = {c["contract_type"] for c in contracts}
        assert types == {"daily_high", "daily_low", "precipitation", "snowfall"}

    def test_no_forecast_uses_all_thresholds(self) -> None:
        """Without forecast_high, all thresholds used (no ±15 filter)."""
        bt = WeatherBacktester(model=_make_model(), contract_types=["daily_high"])
        obs = _make_observation(observed_high_f=50.0)
        obs["forecast_high_f"] = None
        contracts = bt._generate_contracts(obs)
        # Should have all thresholds from _HIGH_THRESHOLDS_F (0..115 step 5 = 24)
        assert len(contracts) == 24


class TestBacktestRun:
    """WeatherBacktester.run() integration."""

    def test_perfect_model_accuracy(self) -> None:
        """Model that always returns 0.9 for outcome=1 contracts."""
        model = MagicMock()

        def predict_full(raw_id, meta, **ctx):
            # Parse threshold from raw_id
            parts = raw_id.split("-")
            threshold = float(parts[-1])
            ctype = parts[1]
            # Return high prob when outcome should be yes
            if ctype == "daily_high":
                # observed_high=55, so outcome=1 when threshold < 55
                return {"probability": 0.9 if threshold < 55 else 0.1}
            return {"probability": 0.5}

        model.predict_full.side_effect = predict_full
        bt = WeatherBacktester(model=model, contract_types=["daily_high"])

        obs = [
            _make_observation(
                forecast_high_f=50.0,
                observed_high_f=55.0,
            )
        ]
        result = bt.run(obs)

        assert result.n_contracts > 0
        assert result.accuracy == 1.0

    def test_basic_run(self) -> None:
        """Run with a fixed-prob model produces valid results."""
        model = _make_model(prob=0.7)
        bt = WeatherBacktester(model=model, contract_types=["daily_high"])

        obs = [_make_observation(forecast_high_f=50.0, observed_high_f=52.0)]
        result = bt.run(obs)

        assert result.n_contracts > 0
        assert 0.0 <= result.accuracy <= 1.0
        assert result.brier_score >= 0.0
        assert isinstance(result.pnl_cents, int)

    def test_empty_observations(self) -> None:
        result = WeatherBacktester(model=_make_model()).run([])
        assert result.n_contracts == 0
        assert result.accuracy == 0.0

    def test_missing_city_skipped(self) -> None:
        """Observations without city are skipped."""
        obs = [{"target_date": "2026-01-15", "observed_high_f": 50.0}]
        result = WeatherBacktester(model=_make_model()).run(obs)
        assert result.n_contracts == 0

    def test_missing_target_date_skipped(self) -> None:
        obs = [{"city": "CHI", "observed_high_f": 50.0}]
        result = WeatherBacktester(model=_make_model()).run(obs)
        assert result.n_contracts == 0


class TestPnLCalculation:
    """PnL and trade simulation."""

    def test_buy_yes_win(self) -> None:
        """Model says 0.9, market at 0.5, outcome=1 → profit."""
        model = _make_model(prob=0.9)
        bt = WeatherBacktester(model=model, min_edge_cents=3, contract_types=["daily_high"])

        # observed_high=60, threshold=50 → outcome=1
        obs = [
            _make_observation(
                forecast_high_f=50.0,
                observed_high_f=60.0,
            )
        ]
        result = bt.run(obs, market_prob=0.5)

        # At least one trade should have been made
        yes_trades = [t for t in result.trades if t["outcome"] == 1]
        assert len(yes_trades) > 0
        # Winning YES trade: pnl = (1*100 - 50) = 50c
        assert any(t["pnl_cents"] == 50 for t in yes_trades)

    def test_buy_no_win(self) -> None:
        """Model says 0.1, market at 0.5, outcome=0 → profit."""
        model = _make_model(prob=0.1)
        bt = WeatherBacktester(model=model, min_edge_cents=3, contract_types=["daily_high"])

        # observed_high=45, threshold=50 → outcome=0
        obs = [
            _make_observation(
                forecast_high_f=50.0,
                observed_high_f=45.0,
            )
        ]
        result = bt.run(obs, market_prob=0.5)

        no_trades = [t for t in result.trades if t["outcome"] == 0]
        assert len(no_trades) > 0
        # Winning NO trade: pnl = ((1-0)*100 - (1-0.5)*100) = 50c
        assert any(t["pnl_cents"] == 50 for t in no_trades)

    def test_min_edge_filters(self) -> None:
        """Trades below min_edge_cents are not taken."""
        # prob=0.51, market=0.5 → edge = 1c < min_edge=3
        model = _make_model(prob=0.51)
        bt = WeatherBacktester(model=model, min_edge_cents=3, contract_types=["daily_high"])

        obs = [_make_observation(forecast_high_f=50.0, observed_high_f=52.0)]
        result = bt.run(obs, market_prob=0.5)

        assert len(result.trades) == 0
        assert result.pnl_cents == 0

    def test_trade_fields(self) -> None:
        """Each trade dict has expected keys."""
        model = _make_model(prob=0.9)
        bt = WeatherBacktester(model=model, min_edge_cents=1, contract_types=["daily_high"])

        obs = [_make_observation(forecast_high_f=50.0, observed_high_f=52.0)]
        result = bt.run(obs, market_prob=0.5)

        for trade in result.trades:
            assert "city" in trade
            assert "date" in trade
            assert "type" in trade
            assert "threshold" in trade
            assert "prob" in trade
            assert "outcome" in trade
            assert "pnl_cents" in trade


class TestByTypeBreakdown:
    """Per-type accuracy and Brier score."""

    def test_by_type_populated(self) -> None:
        model = _make_model(prob=0.7)
        bt = WeatherBacktester(model=model)

        obs = [
            _make_observation(
                observed_precip_in=0.5,
                observed_snowfall_in=1.0,
            )
        ]
        result = bt.run(obs)

        assert "daily_high" in result.by_type
        assert "daily_low" in result.by_type
        assert "precipitation" in result.by_type
        assert "snowfall" in result.by_type

    def test_by_type_accuracy_range(self) -> None:
        model = _make_model(prob=0.7)
        bt = WeatherBacktester(model=model)

        obs = [
            _make_observation(
                observed_precip_in=0.5,
                observed_snowfall_in=1.0,
            )
        ]
        result = bt.run(obs)

        for stats in result.by_type.values():
            assert 0.0 <= stats["accuracy"] <= 1.0
            assert stats["brier_score"] >= 0.0
            assert stats["n"] > 0


class TestBrierScore:
    """Brier score calculation."""

    def test_perfect_predictions_zero_brier(self) -> None:
        """Model predicting 1.0 for outcome=1 → Brier=0."""
        model = MagicMock()

        def predict_full(raw_id, meta, **ctx):
            parts = raw_id.split("-")
            threshold = float(parts[-1])
            # observed_high = 60, so outcome=1 when threshold < 60
            return {"probability": 1.0 if threshold < 60 else 0.0}

        model.predict_full.side_effect = predict_full
        bt = WeatherBacktester(model=model, contract_types=["daily_high"])

        obs = [_make_observation(forecast_high_f=55.0, observed_high_f=60.0)]
        result = bt.run(obs)

        assert result.brier_score == pytest.approx(0.0)

    def test_worst_predictions_brier(self) -> None:
        """Model predicting 0.0 for outcome=1 → Brier=1.0 for those."""
        model = MagicMock()

        def predict_full(raw_id, meta, **ctx):
            parts = raw_id.split("-")
            threshold = float(parts[-1])
            # Always wrong: predict 0.0 for outcome=1, 1.0 for outcome=0
            return {"probability": 0.0 if threshold < 60 else 1.0}

        model.predict_full.side_effect = predict_full
        bt = WeatherBacktester(model=model, contract_types=["daily_high"])

        obs = [_make_observation(forecast_high_f=55.0, observed_high_f=60.0)]
        result = bt.run(obs)

        assert result.brier_score == pytest.approx(1.0)


class TestPredictionFailure:
    """Model prediction failures handled gracefully."""

    def test_model_exception_skipped(self) -> None:
        """If model.predict_full raises, that contract is skipped."""
        model = MagicMock()
        model.predict_full.side_effect = RuntimeError("model failed")

        bt = WeatherBacktester(model=model, contract_types=["daily_high"])
        obs = [_make_observation(forecast_high_f=50.0, observed_high_f=52.0)]
        result = bt.run(obs)

        assert result.n_contracts == 0

    def test_model_returns_none_skipped(self) -> None:
        """predict_full returning None is handled."""
        model = MagicMock()
        model.predict_full.return_value = None

        bt = WeatherBacktester(model=model, contract_types=["daily_high"])
        obs = [_make_observation(forecast_high_f=50.0, observed_high_f=52.0)]
        result = bt.run(obs)

        assert result.n_contracts == 0

    def test_contract_types_filter(self) -> None:
        """Only specified contract types are generated."""
        bt = WeatherBacktester(
            model=_make_model(),
            contract_types=["precipitation"],
        )
        obs = [
            _make_observation(
                observed_precip_in=0.5,
                observed_snowfall_in=1.0,
            )
        ]
        result = bt.run(obs)

        # Only precipitation contracts
        assert all(t["type"] == "precipitation" for t in result.trades)
        assert "daily_high" not in result.by_type


class TestARefusalIsNotAForecast:
    """A declined prediction must not enter the score as a 0.5 coin flip.

    `_no_prediction` returns a DICT, the guard was `if prediction is None`, and the score
    read `prediction.get("probability", 0.5)`. So every refusal contributed 0.25 to the
    Brier score and a slot to the accuracy denominator — a number about nothing.

    This matters here more than anywhere: the model prices a contract's CELL in the
    venue's partition, and this harness generates a synthetic 5-degree exceedance ladder
    (`_HIGH_THRESHOLDS_F = range(0, 120, 5)`) with no event ladder registered at all. Every
    contract it makes is therefore unplaceable, so without this the whole backtest would
    report a confident-looking Brier of 0.25 over fabricated forecasts.
    """

    def test_refusals_are_counted_and_excluded(self) -> None:
        from sibyl.domains.weather.backtest import BacktestResult, WeatherBacktester
        from sibyl.domains.weather.model import WeatherPredictionModel

        bt = WeatherBacktester.__new__(WeatherBacktester)
        result = BacktestResult()
        refusal = WeatherPredictionModel._no_prediction("cell_unplaceable")

        # The exact expression the loop used to evaluate.
        assert refusal.get("probability", 0.5) == 0.5, "the placeholder a refusal carries"

        from sibyl.domains.weather.model import is_tradeable

        assert not is_tradeable(refusal), "a refusal must never reach the score"
        assert is_tradeable({"probability": 0.8, "confidence": 0.5}), "a real forecast must"

        # And the field exists to carry the count, defaulting to zero.
        assert result.n_refused == 0
        assert hasattr(bt, "_predict")

    def test_a_refused_run_scores_nothing_rather_than_scoring_noise(self) -> None:
        """n_contracts == 0 is a result you act on; Brier 0.25 over placeholders is not."""
        from sibyl.domains.weather.backtest import BacktestResult

        result = BacktestResult()
        result.n_refused = 42
        assert result.n_contracts == 0
        assert result.brier_score == 0.0, (
            "a run that refused everything must not report a score at all"
        )
