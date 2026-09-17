"""Bootstrap bias corrections from historical forecast-observation pairs.

Fetches historical GFS forecasts and NWS observations, computes per-city
per-season bias statistics, and saves them for the prediction model.

Usage:
    import asyncio
    from sibyl.domains.weather.bias_trainer import train_bias
    result = asyncio.run(train_bias(n_days=90, output_dir="models/weather_v1"))
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.domains.weather.data.bias_correction import BiasCorrector, _get_season
from sibyl.domains.weather.data.nws_fetcher import (
    OBSERVATION_PUBLICATION_LAG_DAYS,
    NWSFetcher,
)
from sibyl.domains.weather.data.openmeteo_fetcher import CITY_COORDS, OpenMeteoFetcher
from sibyl.domains.weather.station_tz import latest_closed_local_day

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
    output_path.mkdir(parents=True, exist_ok=True)

    meteo = OpenMeteoFetcher()
    nws = NWSFetcher()

    # Collect (city, season) -> (forecasts, observations)
    pairs: dict[tuple[str, str], tuple[list[float], list[float]]] = {}
    total_fetched = 0
    skipped = 0

    # ONE ANCHOR PER CITY — see `trainer.train_from_api` for the full reasoning.
    # `target_date` is read by both fetchers as the STATION's local calendar day,
    # so it must be counted back from that station's own newest closed day, not
    # from a single UTC day shared by six timezones. The old `range(2, ...)` was
    # paying for the station's UTC offset AND for the observation publication lag
    # with one number; `latest_closed_local_day` pays the first structurally and
    # `OBSERVATION_PUBLICATION_LAG_DAYS` names the second.
    now = datetime.now(UTC)

    try:
        for city in target_cities:
            anchor = latest_closed_local_day(city, now=now)
            if anchor is None:
                # Fail closed: no calendar for this station means no window.
                logger.warning(
                    "No station timezone for weather city %r — EXCLUDED from bias "
                    "training rather than anchored on UTC",
                    city,
                )
                continue
            for day_offset in range(
                OBSERVATION_PUBLICATION_LAG_DAYS,
                n_days + OBSERVATION_PUBLICATION_LAG_DAYS,
            ):
                target_date = (anchor - timedelta(days=day_offset)).isoformat()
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
                    key = (city, season)
                    if key not in pairs:
                        pairs[key] = ([], [])
                    pairs[key][0].append(forecast.forecast_high_f)
                    pairs[key][1].append(obs.observed_high_f)
                    total_fetched += 1
                else:
                    skipped += 1

        # Train bias corrections
        corrector = BiasCorrector()
        cities_trained = 0

        for (city, season), (forecasts, observations) in pairs.items():
            if len(forecasts) >= 5:  # Minimum samples for meaningful bias
                corrector.train(city, forecasts, observations, season)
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
        corrector.save(bias_path)

        summary = {
            "cities_trained": cities_trained,
            "total_pairs": total_fetched,
            "skipped_pairs": skipped,
            "output_path": str(bias_path),
            "n_days": n_days,
            "city_season_groups": len(pairs),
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
