"""Per-cycle weather forecast feeder.

Closes the gap that leaves weather strategies dormant: nothing in production
calls WeatherForecastService.refresh(), so the plugin context (and every
strategy reading it) is empty. This feeder is the missing driver. It also
pushes the per-cycle side-channels the side-channel strategies need
(record_forecast / update_shifts / set_hourly_precip), dispatched by
duck-typing so it is strategy-agnostic.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class WeatherForecastFeeder:
    def __init__(self, forecast_service: Any, *, fetcher: Any | None = None) -> None:
        self._svc = forecast_service
        self._fetcher = fetcher
        # (city, date) -> previous-run forecast high, for shift deltas
        self._prev_highs: dict[tuple[str, str], float] = {}

    async def feed(
        self,
        strategies: list[Any],
        cities: set[str],
        contracts: list[tuple[str, str, str]],  # (city, date, contract_type)
    ) -> None:
        # 1. snapshot current highs BEFORE refresh (for inter-run deltas)
        keys = {(c, d) for (c, d, _t) in contracts}
        snapshot: dict[tuple[str, str], float] = {}
        for city, date in keys:
            fc = self._svc.get_forecast(city, date)
            if fc is not None and fc.forecast_high_f is not None:
                snapshot[(city, date)] = fc.forecast_high_f

        # 2. THE missing call — populate the cache for these cities
        if cities:
            try:
                await self._svc.refresh(sorted(cities))
            except Exception:  # noqa: BLE001 — refresh is best-effort; never wedge the cycle
                logger.exception("weather forecast refresh failed")

        # 3-5. push side-channels per contract; accumulate shift deltas by date
        shifts_by_date: dict[str, dict[str, float]] = {}
        for city, date, ctype in contracts:
            fc = self._svc.get_forecast(city, date)
            high = fc.forecast_high_f if fc is not None else None
            if high is not None:
                self._dispatch(strategies, "record_forecast", city, high)
                prev = snapshot.get((city, date), self._prev_highs.get((city, date)))
                if prev is not None:
                    shifts_by_date.setdefault(date, {})[city] = high - prev
                self._prev_highs[(city, date)] = high
            if ctype == "precipitation" and self._fetcher is not None:
                try:
                    hourly = await self._fetcher.fetch_hourly_precip(city, date)
                except Exception:  # noqa: BLE001
                    hourly = []
                if hourly:
                    self._dispatch(strategies, "set_hourly_precip", city, date, hourly)

        for date, city_shifts in shifts_by_date.items():
            self._dispatch(strategies, "update_shifts", city_shifts, date)

    @staticmethod
    def _dispatch(strategies: list[Any], method: str, *args: Any) -> None:
        for s in strategies:
            fn = getattr(s, method, None)
            if callable(fn):
                try:
                    fn(*args)
                except Exception:  # noqa: BLE001 — one bad child must not break the rest
                    logger.exception("weather side-channel %s failed", method)
