"""Bootstrap bias corrections from historical forecast-observation pairs.

Fetches historical forecast aggregates and NWS/METAR extrema, computes per-city
per-season research bias statistics and saves a fresh bundle. Original forecast
issue times and final-report label products are unverified; this does not emit
the compatibility manifest required by compact venue targets.

Usage:
    import asyncio
    from sibyl.domains.weather.bias_trainer import train_bias
    result = asyncio.run(train_bias(n_days=90, output_dir="models/weather_v1"))
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.domains.weather.data.bias_correction import BiasCorrector, _get_season
from sibyl.domains.weather.data.nws_fetcher import NWSFetcher
from sibyl.domains.weather.data.openmeteo_fetcher import CITY_COORDS, OpenMeteoFetcher
from sibyl.domains.weather.training_contract import (
    fresh_artifact_directory,
    require_fresh_output,
    write_training_receipt,
)

logger = logging.getLogger(__name__)

# Exclude unreliable cities
_SKIP_CITIES: set[str] = {"SFO"}


async def train_bias(
    n_days: int = 90,
    output_dir: str = "models/weather_v1",
    cities: list[str] | None = None,
    rate_limit_delay: float = 0.2,
) -> dict[str, Any]:
    """Train bias corrections from historical data.

    For each city × each day in the lookback window:
    1. Fetch historical GFS forecast (what the model predicted)
    2. Fetch NWS observation (what actually happened)
    3. Compute residuals grouped by city × season
    4. Train BiasCorrector and save to output_dir

    Args:
        n_days: Number of historical days to fetch.
        output_dir: Directory for output artifacts.
        cities: Cities to train. None = all except unreliable.
        rate_limit_delay: Seconds between API requests.

    Returns:
        Dict with training summary: cities_trained, total_pairs,
        skipped_pairs, output_path.
    """
    target_cities = cities or [c for c in CITY_COORDS if c not in _SKIP_CITIES]
    output_path = Path(output_dir)
    require_fresh_output(output_path)

    meteo = OpenMeteoFetcher()
    nws = NWSFetcher()

    # Collect (city, season) -> (forecasts, observations)
    pairs: dict[tuple[str, str], tuple[list[float], list[float]]] = {}
    total_fetched = 0
    skipped = 0
    observations: list[dict] = []

    today = datetime.now(UTC).date()

    try:
        for city in target_cities:
            for day_offset in range(2, n_days + 2):  # Start 2 days ago (NWS needs settlement time)
                target_date = (today - timedelta(days=day_offset)).isoformat()
                season = _get_season(target_date)

                try:
                    forecast = await meteo.fetch_historical_forecast(city, target_date)
                    if rate_limit_delay > 0:
                        await asyncio.sleep(rate_limit_delay)

                    obs = await nws.fetch_observation(city, target_date)
                    if rate_limit_delay > 0:
                        await asyncio.sleep(rate_limit_delay)
                except Exception:
                    logger.debug("Fetch error for %s/%s, skipping", city, target_date)
                    skipped += 1
                    continue

                # Need both forecast and observation for high temperature
                if forecast.forecast_high_f is not None and obs.observed_high_f is not None:
                    if not all(
                        math.isfinite(value)
                        for value in (forecast.forecast_high_f, obs.observed_high_f)
                    ):
                        raise ValueError("Weather bias training requires finite temperature pairs")
                    key = (city, season)
                    if key not in pairs:
                        pairs[key] = ([], [])
                    pairs[key][0].append(forecast.forecast_high_f)
                    pairs[key][1].append(obs.observed_high_f)
                    observations.append(
                        {
                            "city": city,
                            "target_date": target_date,
                            "forecast_high_f": forecast.forecast_high_f,
                            "observed_high_f": obs.observed_high_f,
                            "forecast_date": "",
                            "forecast_vintage": "unverified_historical_archive",
                            "forecast_location_basis": forecast.location_basis,
                            "observation_source": obs.source,
                        }
                    )
                    total_fetched += 1
                else:
                    skipped += 1

        # Train bias corrections
        corrector = BiasCorrector()
        cities_trained = 0

        for (city, season), (forecasts, observed_values) in pairs.items():
            if len(forecasts) >= 5:  # Minimum samples for meaningful bias
                corrector.train(city, forecasts, observed_values, season)
                cities_trained += 1
            else:
                logger.info(
                    "Skipping %s/%s: only %d pairs (need >= 5)",
                    city,
                    season,
                    len(forecasts),
                )

        # Save
        bias_path = output_path / "bias_corrections.json"
        with fresh_artifact_directory(output_path) as staged:
            corrector.save(staged / "bias_corrections.json")
            write_training_receipt(
                staged,
                sorted(observations, key=lambda obs: (obs["target_date"], obs["city"])),
                partitions={"fit": sorted({obs["target_date"] for obs in observations})},
                metric_role="no_validation_metrics",
            )

        summary = {
            "cities_trained": cities_trained,
            "total_pairs": total_fetched,
            "skipped_pairs": skipped,
            "output_path": str(bias_path),
            "n_days": n_days,
            "city_season_groups": len(pairs),
            "training_scope": "research_only",
            "compact_target_eligible": False,
            "metric_role": "no_validation_metrics",
        }
        logger.info(
            "Bias training complete: %d city-season groups, %d pairs, %d skipped",
            cities_trained,
            total_fetched,
            skipped,
        )
        return summary

    finally:
        await meteo.close()
        await nws.close()


def train_bias_from_corpus(
    corpus_path: str | Path,
    output_dir: str | Path,
    *,
    holdout_fraction: float = 0.2,
) -> dict[str, Any]:
    """Fit an offline review candidate from revalidated captured source documents.

    No API fallback, injected parameters, registry update or production promotion.
    Only the narrow supported NWS daily-high/forecast basis can be admitted.
    """
    from sibyl.domains.weather.corpus_training import train_corpus

    return train_corpus(Path(corpus_path), Path(output_dir), holdout_fraction=holdout_fraction)
