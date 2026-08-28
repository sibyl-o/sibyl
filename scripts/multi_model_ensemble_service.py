#!/usr/bin/env python3
"""Multi-source weather ensemble IPC writer (WX1 substrate, PR-1).

Loops over a city universe, fetches 4-source ensembles for the next-day
target, atomic-writes the keyed-by-city payload to
`/tmp/sibyl-dx/weather_ensemble.json` for the OCaml / Python consumers.

Universe: `configs/weather_cities.txt` if present, else the fifteen Kalshi
weather cities mirrored from `nws_fetcher.CITY_STATIONS`. Matches the
`scripts/spot_prices_service.py` IPC-writer shape so the systemd unit can
be a near-copy of `sibyl-spot-prices-service.service` (system scope).

Usage:
    .venv/bin/python scripts/multi_model_ensemble_service.py             # loop, 1h tick
    .venv/bin/python scripts/multi_model_ensemble_service.py --city SEA --once
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IPC_DIR = Path(os.environ.get("IPC_BASE_DIR", "/tmp/sibyl-dx"))
ENSEMBLE_FILE = IPC_DIR / "weather_ensemble.json"
UNIVERSE_FILE = PROJECT_ROOT / "configs" / "weather_cities.txt"

# Default universe = the same 15 cities NWS settlement covers (mirror of
# sibyl.domains.weather.data.nws_fetcher.CITY_STATIONS). Kept inline so this
# script can boot without importing the (heavier) weather domain just for
# a city list.
DEFAULT_CITIES = (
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
)


def _load_universe() -> list[str]:
    """Read universe from configs/weather_cities.txt (one code per line)."""
    if not UNIVERSE_FILE.exists():
        return list(DEFAULT_CITIES)
    tickers: list[str] = []
    for line in UNIVERSE_FILE.read_text().splitlines():
        t = line.strip()
        if t and not t.startswith("#"):
            tickers.append(t.upper())
    return tickers or list(DEFAULT_CITIES)


def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
    """tmp + rename atomic write, matching `Bridge.atomic_write` semantics."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    tmp.replace(path)


async def run_once(cities: list[str], target_date: str) -> dict[str, Any]:
    """Fetch ensembles for all cities, return the merged payload."""
    from sibyl.domains.weather.data.multi_model_ensemble import (
        MultiSourceEnsembleAggregator,
    )

    aggregator = MultiSourceEnsembleAggregator()
    try:
        results = await asyncio.gather(
            *(aggregator.fetch(city, target_date) for city in cities),
            return_exceptions=True,
        )
    finally:
        await aggregator.close()

    payload: dict[str, Any] = {
        "as_of": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "target_date": target_date,
        "source": "multi_model_ensemble",
        "cities": {},
    }
    for city, ensemble in zip(cities, results, strict=True):
        if isinstance(ensemble, BaseException):
            logger.warning("ensemble fetch crashed for %s: %s", city, ensemble)
            payload["cities"][city] = {"error": f"{type(ensemble).__name__}: {ensemble}"}
            continue
        payload["cities"][city] = ensemble.to_json()
    return payload


async def write_cycle(cities: list[str], target_date: str) -> int:
    """Fetch + atomic-write one full cycle. Returns count of cities written."""
    payload = await run_once(cities, target_date)
    _atomic_write(ENSEMBLE_FILE, payload)
    n_ok = sum(1 for v in payload["cities"].values() if isinstance(v, dict) and "error" not in v)
    logger.info(
        "weather-ensemble: wrote %d/%d cities to %s (target=%s)",
        n_ok,
        len(cities),
        ENSEMBLE_FILE,
        target_date,
    )
    return n_ok


async def run_loop(cities: list[str], interval_seconds: float) -> None:
    stop = asyncio.Event()

    def _handle_sig(*_: Any) -> None:
        logger.info("Signal received — shutting down")
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _handle_sig)

    while not stop.is_set():
        target_date = (datetime.now(UTC) + timedelta(days=1)).date().isoformat()
        try:
            await write_cycle(cities, target_date)
        except Exception as exc:  # noqa: BLE001 — fail-soft, retry on next tick
            logger.warning("weather-ensemble cycle failed: %s", exc)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
        except TimeoutError:
            pass


async def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--city", help="Run for a single city (overrides universe file)")
    parser.add_argument(
        "--target-date",
        help="ISO date to forecast (default: tomorrow UTC)",
    )
    parser.add_argument("--once", action="store_true", help="Run one cycle and exit")
    parser.add_argument(
        "--interval",
        type=float,
        default=3600.0,
        help="Poll interval seconds (default: 3600 = 1h)",
    )
    args = parser.parse_args(argv)

    cities = [args.city.upper()] if args.city else _load_universe()
    target = args.target_date or (datetime.now(UTC) + timedelta(days=1)).date().isoformat()

    if args.once:
        n = await write_cycle(cities, target)
        return 0 if n > 0 else 1
    await run_loop(cities, args.interval)
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(_main(argv))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
