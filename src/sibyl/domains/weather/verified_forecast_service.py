"""Capture admitted original GFS runs on refresh; synchronously serve frozen bytes."""

from __future__ import annotations

import copy
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from sibyl.domains.weather.corpus import (
    PRODUCT,
    STATIONS,
    day_start,
    digest,
    forecast_url,
    instant,
    materialize_forecast,
    source_document,
)
from sibyl.domains.weather.data.bias_correction import _get_season
from sibyl.domains.weather.source_capture import fetch_capture, save_capture

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ForecastRequest:
    station: str
    city: str
    target_date: str
    product: str = PRODUCT
    metric: str = "daily_high"


class VerifiedForecastService:
    """Configured only from source-revalidated model bases, never arbitrary config."""

    def __init__(self, bases: list[dict], directory: Path):
        self._bases = copy.deepcopy(bases)
        self._directory = directory
        self._captures: dict[tuple[str, str], dict] = {}
        self._retained: list[dict] = []
        for path in sorted(directory.glob("*.json")):
            try:
                if path.is_symlink():
                    continue
                capture = json.loads(path.read_bytes())
                source_document(capture)
                if path.stem != digest(capture):
                    raise ValueError("capture filename does not bind source envelope")
                self._retained.append(capture)
            except (OSError, ValueError, KeyError, TypeError):
                logger.warning("Ignoring invalid retained weather source: %s", path.name)
        self._retained.sort(key=lambda c: (instant(c["captured_at"]), digest(c)))

    async def refresh(
        self,
        dates: list[str],
        *,
        now: datetime | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        now = now or datetime.now(UTC)
        for basis in self._bases:
            station = basis["station"]
            city = STATIONS[station][0]
            for target_date in dates:
                if _get_season(target_date) != basis["season"]:
                    continue
                target = ForecastRequest(station, city, target_date)
                start = day_start(target)
                run = start - timedelta(hours=basis["run_lead_hours"])
                if not run <= now < start:
                    continue
                key = (city, target_date)
                # One immutable original-run response per day; retries may fill
                # absence, never silently rewrite a captured training vintage.
                if key in self._captures:
                    continue
                for retained in self._retained:
                    try:
                        restored = materialize_forecast(retained, target, decision_at=now)
                        if all(
                            restored[k] == basis[k]
                            for k in (
                                "predictor_basis",
                                "run_lead_hours",
                                "grid_latitude",
                                "grid_longitude",
                            )
                        ):
                            self._captures[key] = retained
                            break
                    except (ValueError, KeyError, TypeError, OverflowError):
                        continue
                if key in self._captures:
                    continue
                try:
                    capture = await fetch_capture(forecast_url(city, run), client=client)
                    context = materialize_forecast(
                        capture, target, decision_at=max(now, datetime.now(UTC))
                    )
                    if any(
                        context[k] != basis[k]
                        for k in (
                            "predictor_basis",
                            "run_lead_hours",
                            "grid_latitude",
                            "grid_longitude",
                        )
                    ):
                        raise ValueError("source grid/horizon differs from fitted basis")
                    save_capture(capture, self._directory)
                    self._captures[key] = capture
                except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError):
                    logger.warning(
                        "Verified weather source unavailable for %s/%s", city, target_date
                    )

    def get(self, city: str, target_date: str) -> dict | None:
        return copy.deepcopy(self._captures.get((city, target_date)))
