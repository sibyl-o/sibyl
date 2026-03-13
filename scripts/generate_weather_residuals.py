#!/usr/bin/env python3
"""Generate weather training residuals CSV for Bayesian bias model.

Produces data/weather/training_residuals.csv with columns:
    city, season, forecast_temp, observed_temp

If live GFS/Open-Meteo data is unavailable, generates a realistic synthetic
dataset based on known GFS bias patterns:
  - GFS over-predicts summer highs in desert cities (PHX, DFW)
  - GFS under-predicts winter lows in northern cities (MSP, CHI, BOS)
  - Marine-layer cities (SFO, SEA) have consistent warm bias

Replace with real data when available by fetching historical GFS forecasts
paired with Open-Meteo actuals.

Usage:
    python scripts/generate_weather_residuals.py [--output path] [--n-per-cell 30]
"""

from __future__ import annotations

import argparse
import csv
import random
from pathlib import Path

# Match the weather domain's city list (bias_correction.py)
CITIES = [
    "NYC",
    "CHI",
    "LAX",
    "DFW",
    "DEN",
    "MIA",
    "PHX",
    "SEA",
    "ATL",
    "BOS",
    "MSP",
    "DTW",
    "STL",
    "SFO",
    "DCA",
]

# Realistic city-level GFS bias (positive = GFS over-predicts)
# Based on known NWP patterns for CONUS cities
CITY_BIAS: dict[str, float] = {
    "NYC": 0.8,
    "CHI": -1.2,
    "LAX": 0.5,
    "DFW": 1.8,
    "DEN": -0.3,
    "MIA": 0.6,
    "PHX": 2.5,
    "SEA": 1.0,
    "ATL": 0.4,
    "BOS": -0.8,
    "MSP": -1.5,
    "DTW": -0.9,
    "STL": 0.3,
    "SFO": 1.2,
    "DCA": 0.7,
}

# Seasonal bias offset (GFS tends to over-predict in summer, under in winter)
SEASON_BIAS: dict[str, float] = {
    "summer": 1.2,  # GFS warm bias in summer
    "winter": -0.8,  # GFS cold bias in winter
}

# Typical forecast temperature ranges by city x season (mean, std)
FORECAST_TEMP: dict[str, dict[str, tuple[float, float]]] = {
    city: {
        "summer": (85.0 + (5 if city in ("PHX", "DFW", "MIA") else 0), 8.0),
        "winter": (
            35.0
            - (10 if city in ("MSP", "CHI", "DTW", "BOS") else 0)
            + (15 if city in ("MIA", "PHX", "LAX") else 0),
            10.0,
        ),
    }
    for city in CITIES
}


def generate_residuals(
    n_per_cell: int = 30,
    seed: int = 42,
) -> list[dict[str, str | float]]:
    """Generate synthetic GFS forecast-vs-observed residual data."""
    rng = random.Random(seed)
    rows: list[dict[str, str | float]] = []

    for city in CITIES:
        city_b = CITY_BIAS[city]
        for season in ("winter", "summer"):
            season_b = SEASON_BIAS[season]
            mean_temp, std_temp = FORECAST_TEMP[city][season]

            for _ in range(n_per_cell):
                forecast = rng.gauss(mean_temp, std_temp)
                # observed = forecast - total_bias + noise
                total_bias = city_b + season_b
                noise = rng.gauss(0, 2.5)
                observed = forecast - total_bias + noise

                rows.append(
                    {
                        "city": city,
                        "season": season,
                        "forecast_temp": round(forecast, 1),
                        "observed_temp": round(observed, 1),
                    }
                )

    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate weather training residuals")
    parser.add_argument(
        "--output",
        default="data/weather/training_residuals.csv",
        help="Output CSV path",
    )
    parser.add_argument(
        "--n-per-cell",
        type=int,
        default=30,
        help="Observations per city x season cell",
    )
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    rows = generate_residuals(n_per_cell=args.n_per_cell, seed=args.seed)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with open(out_path, "w", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=["city", "season", "forecast_temp", "observed_temp"],
        )
        writer.writeheader()
        writer.writerows(rows)

    print(f"Wrote {len(rows)} rows to {out_path}")
    print(f"  Cities: {len(CITIES)}, Seasons: 2, Per cell: {args.n_per_cell}")


if __name__ == "__main__":
    main()
