"""Tests for weather bias trainer."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.domains.weather.bias_trainer import train_bias
from sibyl.domains.weather.data.nws_fetcher import ObservationData
from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData


def _make_forecast(city: str, date: str, high: float = 40.0) -> ForecastData:
    return ForecastData(
        city=city,
        target_date=date,
        forecast_high_f=high,
        forecast_low_f=high - 15,
        forecast_date=date,
    )


def _make_observation(city: str, date: str, high: float = 38.0) -> ObservationData:
    return ObservationData(
        city=city,
        target_date=date,
        observed_high_f=high,
        observed_low_f=high - 15,
        precipitation_in=None,
        snowfall_in=None,
    )


class TestTrainBias:
    @pytest.mark.asyncio
    async def test_basic_training(self, tmp_path):
        """Should train bias corrections and save to output dir."""
        with (
            patch("sibyl.domains.weather.bias_trainer.OpenMeteoFetcher") as MockMeteo,
            patch("sibyl.domains.weather.bias_trainer.NWSFetcher") as MockNWS,
        ):
            mock_meteo = MagicMock()
            mock_meteo.fetch_historical_forecast = AsyncMock(
                side_effect=lambda city, date: _make_forecast(city, date),
            )
            mock_meteo.close = AsyncMock()
            MockMeteo.return_value = mock_meteo

            mock_nws = MagicMock()
            mock_nws.fetch_observation = AsyncMock(
                side_effect=lambda city, date: _make_observation(city, date),
            )
            mock_nws.close = AsyncMock()
            MockNWS.return_value = mock_nws

            result = await train_bias(
                n_days=10,
                output_dir=str(tmp_path),
                cities=["CHI"],
                rate_limit_delay=0,
            )

            assert result["total_pairs"] > 0
            assert result["cities_trained"] > 0
            assert (tmp_path / "bias_corrections.json").exists()

    @pytest.mark.asyncio
    async def test_handles_fetch_errors(self, tmp_path):
        """Should skip failed fetches and continue."""
        with (
            patch("sibyl.domains.weather.bias_trainer.OpenMeteoFetcher") as MockMeteo,
            patch("sibyl.domains.weather.bias_trainer.NWSFetcher") as MockNWS,
        ):
            mock_meteo = MagicMock()
            mock_meteo.fetch_historical_forecast = AsyncMock(side_effect=Exception("timeout"))
            mock_meteo.close = AsyncMock()
            MockMeteo.return_value = mock_meteo

            mock_nws = MagicMock()
            mock_nws.fetch_observation = AsyncMock(
                return_value=_make_observation("CHI", "2026-01-01")
            )
            mock_nws.close = AsyncMock()
            MockNWS.return_value = mock_nws

            result = await train_bias(
                n_days=5,
                output_dir=str(tmp_path),
                cities=["CHI"],
                rate_limit_delay=0,
            )

            assert result["total_pairs"] == 0
            assert result["skipped_pairs"] > 0

    @pytest.mark.asyncio
    async def test_none_forecast_skipped(self, tmp_path):
        """Forecasts with None high should be skipped."""
        with (
            patch("sibyl.domains.weather.bias_trainer.OpenMeteoFetcher") as MockMeteo,
            patch("sibyl.domains.weather.bias_trainer.NWSFetcher") as MockNWS,
        ):
            mock_meteo = MagicMock()
            mock_meteo.fetch_historical_forecast = AsyncMock(
                return_value=ForecastData(
                    city="CHI",
                    target_date="2026-01-01",
                    forecast_high_f=None,
                    forecast_low_f=None,
                    forecast_date="",
                ),
            )
            mock_meteo.close = AsyncMock()
            MockMeteo.return_value = mock_meteo

            mock_nws = MagicMock()
            mock_nws.fetch_observation = AsyncMock(
                return_value=_make_observation("CHI", "2026-01-01"),
            )
            mock_nws.close = AsyncMock()
            MockNWS.return_value = mock_nws

            result = await train_bias(
                n_days=5,
                output_dir=str(tmp_path),
                cities=["CHI"],
                rate_limit_delay=0,
            )

            assert result["total_pairs"] == 0

    @pytest.mark.asyncio
    async def test_minimum_samples_enforced(self, tmp_path):
        """Need >= 5 pairs to train (skip if fewer)."""
        call_count = 0

        async def limited_forecast(city, date):
            nonlocal call_count
            call_count += 1
            if call_count <= 3:  # Only 3 successful
                return _make_forecast(city, date)
            return ForecastData(
                city=city,
                target_date=date,
                forecast_high_f=None,
                forecast_low_f=None,
                forecast_date="",
            )

        with (
            patch("sibyl.domains.weather.bias_trainer.OpenMeteoFetcher") as MockMeteo,
            patch("sibyl.domains.weather.bias_trainer.NWSFetcher") as MockNWS,
        ):
            mock_meteo = MagicMock()
            mock_meteo.fetch_historical_forecast = AsyncMock(side_effect=limited_forecast)
            mock_meteo.close = AsyncMock()
            MockMeteo.return_value = mock_meteo

            mock_nws = MagicMock()
            mock_nws.fetch_observation = AsyncMock(
                side_effect=lambda city, date: _make_observation(city, date),
            )
            mock_nws.close = AsyncMock()
            MockNWS.return_value = mock_nws

            result = await train_bias(
                n_days=10,
                output_dir=str(tmp_path),
                cities=["CHI"],
                rate_limit_delay=0,
            )

            # Only 3 pairs — below minimum of 5, so 0 cities trained
            assert result["cities_trained"] == 0

    @pytest.mark.asyncio
    async def test_closes_clients(self, tmp_path):
        """Should close both HTTP clients even on success."""
        with (
            patch("sibyl.domains.weather.bias_trainer.OpenMeteoFetcher") as MockMeteo,
            patch("sibyl.domains.weather.bias_trainer.NWSFetcher") as MockNWS,
        ):
            mock_meteo = MagicMock()
            mock_meteo.fetch_historical_forecast = AsyncMock(
                side_effect=lambda city, date: _make_forecast(city, date),
            )
            mock_meteo.close = AsyncMock()
            MockMeteo.return_value = mock_meteo

            mock_nws = MagicMock()
            mock_nws.fetch_observation = AsyncMock(
                side_effect=lambda city, date: _make_observation(city, date),
            )
            mock_nws.close = AsyncMock()
            MockNWS.return_value = mock_nws

            await train_bias(
                n_days=5,
                output_dir=str(tmp_path),
                cities=["CHI"],
                rate_limit_delay=0,
            )

            mock_meteo.close.assert_called_once()
            mock_nws.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_output_dir_created(self, tmp_path):
        """Should create output directory if it doesn't exist."""
        nested = tmp_path / "deep" / "nested" / "dir"

        with (
            patch("sibyl.domains.weather.bias_trainer.OpenMeteoFetcher") as MockMeteo,
            patch("sibyl.domains.weather.bias_trainer.NWSFetcher") as MockNWS,
        ):
            mock_meteo = MagicMock()
            mock_meteo.fetch_historical_forecast = AsyncMock(
                side_effect=lambda city, date: _make_forecast(city, date),
            )
            mock_meteo.close = AsyncMock()
            MockMeteo.return_value = mock_meteo

            mock_nws = MagicMock()
            mock_nws.fetch_observation = AsyncMock(
                side_effect=lambda city, date: _make_observation(city, date),
            )
            mock_nws.close = AsyncMock()
            MockNWS.return_value = mock_nws

            await train_bias(
                n_days=10,
                output_dir=str(nested),
                cities=["CHI"],
                rate_limit_delay=0,
            )

            assert nested.exists()
