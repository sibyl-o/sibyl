"""Park factor feature extractor for MLB game prediction.

Provides venue-level park factors (runs, HR, hits) and altitude
using a static JSON lookup.  Factors are 2023-2024 averages from
ESPN/FanGraphs.
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from types import MappingProxyType
from typing import Any

logger = logging.getLogger(__name__)

_DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "park_factors.json"

# Lazily loaded and cached at module level.
_PARK_CACHE: dict[str, dict[str, Any]] | None = None


def _load_park_factors() -> dict[str, dict[str, Any]]:
    """Load park factors JSON, building team→factors and venue→factors lookups."""
    global _PARK_CACHE  # noqa: PLW0603
    if _PARK_CACHE is not None:
        return _PARK_CACHE

    _PARK_CACHE = {}
    try:
        raw = json.loads(_DATA_PATH.read_text())
        venues = raw.get("venues", {})
        for venue_name, data in venues.items():
            team = data.get("team", "")
            entry = {
                "runs": data.get("runs", 1.0),
                "hr": data.get("hr", 1.0),
                "hits": data.get("hits", 1.0),
                "handedness_lr": data.get("handedness_lr", 1.0),
                "altitude_ft": data.get("altitude_ft", 0),
            }
            # Index by team abbreviation AND venue name for flexible lookup
            _PARK_CACHE[team] = entry
            _PARK_CACHE[venue_name] = entry
    except Exception:
        logger.warning("Failed to load park factors from %s", _DATA_PATH, exc_info=True)

    return _PARK_CACHE


class ParkExtractor:
    """Extract park-factor features for an MLB game.

    Lookup order: venue name from game dict → home_team abbreviation.
    """

    def __init__(self, *, resource_bytes: bytes | None = None) -> None:
        self._frozen_factors = None
        if resource_bytes is not None:
            raw = json.loads(resource_bytes)
            venues = raw["venues"]
            if not isinstance(venues, dict) or not venues:
                raise ValueError("park resource requires venue definitions")
            factors = {}
            for venue, data in venues.items():
                team = data["team"]
                if not isinstance(venue, str) or not venue or not isinstance(team, str) or not team:
                    raise ValueError("invalid park venue/team")
                entry = {}
                for key, default in (
                    ("runs", 1.0),
                    ("hr", 1.0),
                    ("hits", 1.0),
                    ("handedness_lr", 1.0),
                    ("altitude_ft", 0.0),
                ):
                    value = data.get(key, default)
                    if (
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                    ):
                        raise ValueError("invalid park factor")
                    entry[key] = float(value)
                frozen = MappingProxyType(entry)
                factors[team] = frozen
                factors[venue] = frozen
            self._frozen_factors = MappingProxyType(factors)

    def extract(self, game: dict) -> dict[str, float | None]:
        """Extract park factor features for a game.

        Args:
            game: Dict with keys: home_team, venue (optional).

        Returns:
            Dict of feature_name -> float | None.
        """
        nan = float("nan")
        features: dict[str, float | None] = {n: nan for n in self._feature_names()}

        factors = self._frozen_factors if self._frozen_factors is not None else _load_park_factors()
        if not factors:
            return features

        # Try venue name first, fall back to home_team abbreviation
        venue = game.get("venue", "")
        home_team = game.get("home_team", "")
        entry = factors.get(venue) or factors.get(home_team)

        if entry is None:
            return features

        features["park_factor_runs"] = float(entry["runs"])
        features["park_factor_hr"] = float(entry["hr"])
        features["park_factor_hits"] = float(entry["hits"])
        features["park_handedness_lr"] = float(entry["handedness_lr"])
        # Normalize altitude: Coors (5280 ft) → 1.0, sea level → ~0.0
        features["park_altitude"] = float(entry["altitude_ft"]) / 5280.0

        return features

    def _feature_names(self) -> list[str]:
        return [
            "park_factor_runs",
            "park_factor_hr",
            "park_factor_hits",
            "park_handedness_lr",
            "park_altitude",
        ]
