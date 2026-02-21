"""Per-city GFS forecast bias correction.

GFS has systematic biases that vary by city and season:
- Under-predicts summer highs in desert cities (PHX, DFW)
- Over-predicts lows in cities with strong marine influence (SFO, SEA)
- Seasonal shift: bias differs between summer and winter

Bias model:
    corrected_temp = forecast_temp - bias_mean
    σ_corrected = bias_std  (uncertainty from residuals)

The bias is trained from historical (GFS forecast, NWS observed) pairs
and stored as a JSON file per city.

Usage:
    corrector = BiasCorrector()
    corrector.load("data/weather/bias/")
    corrected, sigma = corrector.correct("CHI", 35.0, season="winter")
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class CityBias:
    """Bias correction parameters for a single city and season."""

    city: str
    season: str           # "summer" or "winter"
    bias_mean: float      # Mean(GFS - NWS) in Fahrenheit
    bias_std: float       # Std(GFS - NWS)
    n_observations: int   # Number of training observations


# Default bias estimates (from literature / common GFS tendencies).
# These are conservative — per-city training data will override.
DEFAULT_BIASES: dict[str, dict[str, CityBias]] = {
    city: {
        "summer": CityBias(
            city=city, season="summer", bias_mean=0.0, bias_std=3.5, n_observations=0,
        ),
        "winter": CityBias(
            city=city, season="winter", bias_mean=0.0, bias_std=4.5, n_observations=0,
        ),
    }
    for city in [
        "NYC", "CHI", "LAX", "DFW", "DEN", "MIA", "PHX", "SEA", "ATL", "BOS",
        "MSP", "DTW", "STL", "SFO", "DCA",
    ]
}


def _get_season(date_str: str) -> str:
    """Classify a date as 'summer' or 'winter' for bias lookup."""
    month = int(date_str.split("-")[1])
    return "summer" if 5 <= month <= 9 else "winter"


class BiasCorrector:
    """Apply per-city, per-season bias correction to GFS forecasts."""

    def __init__(self) -> None:
        self._biases: dict[str, dict[str, CityBias]] = {}
        # Initialize with defaults
        for city, seasons in DEFAULT_BIASES.items():
            self._biases[city] = {
                s: CityBias(**asdict(bias)) for s, bias in seasons.items()
            }

    def correct(
        self,
        city: str,
        forecast_temp_f: float,
        target_date: str = "",
        season: str | None = None,
    ) -> tuple[float, float]:
        """Apply bias correction to a GFS forecast temperature.

        Args:
            city: Kalshi city code.
            forecast_temp_f: Raw GFS forecast in Fahrenheit.
            target_date: ISO date for auto season detection.
            season: Explicit season override ("summer" or "winter").

        Returns:
            Tuple of (corrected_temp_f, uncertainty_std_f).
        """
        if season is None:
            season = _get_season(target_date) if target_date else "winter"

        city_upper = city.upper()
        city_biases = self._biases.get(city_upper)
        if city_biases is None:
            # Unknown city: no correction, high uncertainty
            return forecast_temp_f, 5.0

        bias = city_biases.get(season)
        if bias is None:
            return forecast_temp_f, 5.0

        corrected = forecast_temp_f - bias.bias_mean
        return corrected, bias.bias_std

    def train(
        self,
        city: str,
        forecast_temps: list[float],
        observed_temps: list[float],
        season: str,
    ) -> CityBias:
        """Train bias correction from forecast-observation pairs.

        Args:
            city: City code.
            forecast_temps: GFS forecast temperatures (°F).
            observed_temps: NWS observed temperatures (°F).
            season: "summer" or "winter".

        Returns:
            Updated CityBias for this city/season.
        """
        import math

        if len(forecast_temps) != len(observed_temps) or len(forecast_temps) < 2:
            logger.warning(
                "Not enough data to train bias for %s/%s (%d pairs)",
                city, season, len(forecast_temps),
            )
            return self._biases.get(city.upper(), {}).get(
                season,
                CityBias(city=city, season=season, bias_mean=0.0, bias_std=5.0, n_observations=0),
            )

        residuals = [f - o for f, o in zip(forecast_temps, observed_temps)]
        n = len(residuals)
        mean = sum(residuals) / n
        variance = sum((r - mean) ** 2 for r in residuals) / (n - 1)
        std = math.sqrt(variance) if variance > 0 else 1.0

        bias = CityBias(
            city=city.upper(),
            season=season,
            bias_mean=round(mean, 2),
            bias_std=round(std, 2),
            n_observations=n,
        )

        self._biases.setdefault(city.upper(), {})[season] = bias
        logger.info(
            "Trained bias for %s/%s: mean=%.2f°F std=%.2f°F n=%d",
            city, season, mean, std, n,
        )
        return bias

    def save(self, path: str | Path) -> None:
        """Save all bias corrections to a JSON file."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, dict[str, dict]] = {}
        for city, seasons in self._biases.items():
            data[city] = {s: asdict(b) for s, b in seasons.items()}
        p.write_text(json.dumps(data, indent=2))
        logger.info("Bias corrections saved to %s", p)

    def load(self, path: str | Path) -> None:
        """Load bias corrections from a JSON file."""
        p = Path(path)
        if not p.exists():
            logger.info("No bias file at %s, using defaults", p)
            return
        data = json.loads(p.read_text())
        for city, seasons in data.items():
            self._biases[city] = {
                s: CityBias(**params) for s, params in seasons.items()
            }
        logger.info("Loaded bias corrections from %s (%d cities)", p, len(data))
