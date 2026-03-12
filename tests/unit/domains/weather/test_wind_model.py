"""Tests for KXWIND contract support — parser, Weibull model, arb scanning."""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.weather.data.bias_correction import BiasCorrector
from sibyl.domains.weather.market_scanner import WeatherScanResult
from sibyl.domains.weather.model import WeatherPredictionModel
from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.domains.weather.threshold_arb import ThresholdArbScanner


# -------------------------------------------------------------------
# Parser tests
# -------------------------------------------------------------------


class TestWindParser:
    """KXWIND contract ID parsing."""

    def test_can_handle(self) -> None:
        parser = WeatherContractParser()
        assert parser.can_handle("KXWIND-26JAN15-CHI-W25")

    def test_parse_basic(self) -> None:
        parser = WeatherContractParser()
        meta = parser.parse("KXWIND-26JAN15-CHI-W25")
        assert meta is not None
        assert meta.domain == "weather"
        assert meta.contract_type == "wind_speed"
        assert meta.extra["city"] == "CHI"
        assert meta.extra["threshold"] == 25
        assert meta.extra["target_date"] == "2026-01-15"

    def test_parse_high_threshold(self) -> None:
        parser = WeatherContractParser()
        meta = parser.parse("KXWIND-26MAR01-DEN-W40")
        assert meta is not None
        assert meta.extra["threshold"] == 40
        assert meta.extra["city"] == "DEN"

    def test_cannot_handle_nonweather(self) -> None:
        parser = WeatherContractParser()
        assert not parser.can_handle("KXBTC-260220-T95000")
        assert parser.parse("KXWIND-INVALID") is None

    def test_game_key_format(self) -> None:
        parser = WeatherContractParser()
        meta = parser.parse("KXWIND-26JAN15-CHI-W25")
        assert meta is not None
        assert meta.extra["game_key"] == "2026-01-15-CHI-wind_speed-W25"


# -------------------------------------------------------------------
# Weibull model tests
# -------------------------------------------------------------------


class TestWeibullWindModel:
    """Wind speed prediction using Weibull CDF."""

    @pytest.fixture
    def model(self) -> WeatherPredictionModel:
        return WeatherPredictionModel(bias_corrector=BiasCorrector())

    def _meta(self, threshold: int = 25, city: str = "CHI") -> ContractMetadata:
        return ContractMetadata(
            domain="weather",
            contract_type="wind_speed",
            raw_id=f"KXWIND-26JAN15-{city}-W{threshold}",
            extra={
                "city": city,
                "target_date": "2026-01-15",
                "threshold": threshold,
                "year": 2026,
                "game_key": f"2026-01-15-{city}-wind_speed-W{threshold}",
            },
        )

    def test_basic_prediction(self, model: WeatherPredictionModel) -> None:
        """Weibull model returns valid probability."""
        result = model.predict_full(
            "KXWIND-26JAN15-CHI-W25",
            self._meta(25),
            wind_speed_max_mph=20.0,
        )
        assert 0.01 <= result["probability"] <= 0.99
        assert result["model_type"] == "weather_wind_weibull"

    def test_low_threshold_high_prob(self, model: WeatherPredictionModel) -> None:
        """Low wind threshold → high probability of exceeding it."""
        result = model.predict_full(
            "KXWIND-26JAN15-CHI-W5",
            self._meta(5),
            wind_speed_max_mph=20.0,
        )
        assert result["probability"] > 0.8

    def test_high_threshold_low_prob(self, model: WeatherPredictionModel) -> None:
        """High wind threshold → low probability of exceeding it."""
        result = model.predict_full(
            "KXWIND-26JAN15-CHI-W40",
            self._meta(40),
            wind_speed_max_mph=15.0,
        )
        assert result["probability"] < 0.3

    def test_monotonically_decreasing(self, model: WeatherPredictionModel) -> None:
        """P(wind > X) should decrease as X increases."""
        probs = []
        for threshold in [10, 15, 20, 25, 30, 35, 40]:
            result = model.predict_full(
                f"KXWIND-26JAN15-CHI-W{threshold}",
                self._meta(threshold),
                wind_speed_max_mph=20.0,
            )
            probs.append(result["probability"])
        for i in range(len(probs) - 1):
            assert probs[i] >= probs[i + 1]

    def test_no_wind_forecast(self, model: WeatherPredictionModel) -> None:
        """Missing wind forecast → no prediction."""
        result = model.predict_full(
            "KXWIND-26JAN15-CHI-W25",
            self._meta(25),
        )
        assert result["probability"] == 0.5

    def test_weibull_params_in_output(self, model: WeatherPredictionModel) -> None:
        """Output should include Weibull parameters."""
        result = model.predict_full(
            "KXWIND-26JAN15-CHI-W25",
            self._meta(25),
            wind_speed_max_mph=20.0,
        )
        assert "weibull_k" in result
        assert "weibull_lambda" in result
        assert result["weibull_k"] == 2.0

    def test_zero_threshold(self, model: WeatherPredictionModel) -> None:
        """Zero threshold → 0.99 probability."""
        result = model.predict_full(
            "KXWIND-26JAN15-CHI-W0",
            self._meta(0),
            wind_speed_max_mph=20.0,
        )
        assert result["probability"] == pytest.approx(0.99)

    def test_confidence_lower_than_temp(self, model: WeatherPredictionModel) -> None:
        """Wind forecasts should have lower confidence than temperature."""
        result = model.predict_full(
            "KXWIND-26JAN15-CHI-W25",
            self._meta(25),
            wind_speed_max_mph=20.0,
        )
        assert result["confidence"] < 0.5


# -------------------------------------------------------------------
# Threshold arb — wind_speed
# -------------------------------------------------------------------


class TestWindThresholdArb:
    """Wind contracts should be scanned for monotonicity violations."""

    def _make_result(
        self,
        threshold: int = 25,
        yes_bid: int = 50,
        yes_ask: int = 52,
        ticker: str = "",
    ) -> WeatherScanResult:
        return WeatherScanResult(
            ticker=ticker or f"KXWIND-26JAN15-CHI-W{threshold}",
            title=f"Wind > {threshold} mph",
            city="CHI",
            target_date="2026-01-15",
            threshold=threshold,
            contract_type="wind_speed",
            yes_bid=yes_bid,
            yes_ask=yes_ask,
        )

    def test_no_violation_decreasing(self) -> None:
        """Wind prices should decrease with higher thresholds."""
        results = [
            self._make_result(threshold=15, yes_bid=59, yes_ask=61),
            self._make_result(threshold=25, yes_bid=39, yes_ask=41),
            self._make_result(threshold=35, yes_bid=14, yes_ask=16),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 0

    def test_violation_detected(self) -> None:
        """Higher threshold priced higher → violation."""
        results = [
            self._make_result(threshold=20, yes_bid=30, yes_ask=32),
            self._make_result(threshold=30, yes_bid=38, yes_ask=40),
        ]
        scanner = ThresholdArbScanner()
        arbs = scanner.scan(results)
        assert len(arbs) == 1
        assert arbs[0].contract_type == "wind_speed"
