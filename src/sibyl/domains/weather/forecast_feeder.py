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
        # (norm_city, date) -> previous-run forecast high, for shift deltas
        self._prev_highs: dict[tuple[str, str], float] = {}

    async def feed(
        self,
        strategies: list[Any],
        cities: set[str],
        contracts: list[tuple[str, str, str, str]],  # (raw_city, norm_city, date, contract_type)
    ) -> None:
        """Drive one fetch cycle.

        ``cities`` must already be CITY_COORDS keys (normalized) — used for
        the service ``refresh()`` call.

        ``contracts`` is a list of 4-tuples ``(raw_city, norm_city, date, ctype)``:
        - ``norm_city`` (CITY_COORDS key) is used for service look-ups.
        - ``raw_city`` (Kalshi compact code) is forwarded to every side-channel
          dispatch (``record_forecast``, ``update_shifts``, ``set_hourly_precip``)
          so that strategy-internal dicts keyed by raw code get a cache hit.
        """
        # 1. snapshot current highs BEFORE refresh (for inter-run deltas)
        keys = {(norm, d) for (_raw, norm, d, _t) in contracts}
        snapshot: dict[tuple[str, str], float] = {}
        for norm_city, date in keys:
            fc = self._svc.get_forecast(norm_city, date)
            if fc is not None and fc.forecast_high_f is not None:
                snapshot[(norm_city, date)] = fc.forecast_high_f

        # 2. THE missing call — populate the cache for these cities
        if cities:
            try:
                await self._svc.refresh(sorted(cities))
            except Exception:  # noqa: BLE001 — refresh is best-effort; never wedge the cycle
                logger.exception("weather forecast refresh failed")

        # 3-5. push side-channels per contract; accumulate shift deltas by date
        # side-channel keys use raw_city; service look-ups use norm_city.
        shifts_by_date: dict[str, dict[str, float]] = {}
        for raw_city, norm_city, date, ctype in contracts:
            fc = self._svc.get_forecast(norm_city, date)
            high = fc.forecast_high_f if fc is not None else None
            if high is not None:
                self._dispatch(strategies, "record_forecast", raw_city, high)
                prev = snapshot.get((norm_city, date), self._prev_highs.get((norm_city, date)))
                if prev is not None:
                    shifts_by_date.setdefault(date, {})[raw_city] = high - prev
                self._prev_highs[(norm_city, date)] = high
            if ctype == "precipitation" and self._fetcher is not None:
                try:
                    hourly = await self._fetcher.fetch_hourly_precip(norm_city, date)
                except Exception:  # noqa: BLE001
                    hourly = []
                if hourly:
                    self._dispatch(strategies, "set_hourly_precip", raw_city, date, hourly)

        for date, city_shifts in shifts_by_date.items():
            self._dispatch(strategies, "update_shifts", city_shifts, date)

    async def warm_if_missing(self, norm_city: str, date: str) -> bool:
        """Cold-start warm-up: targeted single-city refresh when a (city, date)
        forecast is absent from the service cache.

        The per-cycle ``feed()`` refresh only covers cities observed in a
        PREVIOUS cycle, so the first cycle after every restart scored against a
        cold cache — every weather prediction stubbed ``no_forecast_data`` and
        the feature-starvation tripwire fired (live-diagnosed 2026-07-01). A
        full default refresh here would blast all ``CITY_COORDS`` (~14 cities ×
        7 days × 4 fetchers); the targeted form stays scoped to the book's real
        universe. Returns True when a refresh was attempted (hit or not), False
        when the cache was already warm. Best-effort: never raises.

        Horizon guard (2026-07-02): the service's ``refresh()`` only fetches
        ``today .. today + horizon_days - 1``, so a contract dated beyond that
        horizon can NEVER be warmed — attempting it would fire a futile
        full-city refresh every single cycle. When the service exposes
        ``horizon_days`` and the date is beyond the horizon, skip with a debug
        log (returns False — no refresh attempted). A service without the
        attribute, or an unparseable date, keeps the old always-attempt
        behavior (fail-open).
        """
        readiness = getattr(self._svc, "has_prediction_forecast", None)
        ready = (
            readiness(norm_city, date)
            if callable(readiness)
            else self._svc.get_forecast(norm_city, date) is not None
        )
        if ready:
            return False
        if self._beyond_refresh_horizon(date):
            logger.debug(
                "weather cold-start warm-up skipped for %s %s: date beyond the "
                "forecast service refresh horizon — a refresh cannot warm it",
                norm_city,
                date,
            )
            return False
        try:
            await self._svc.refresh([norm_city])
        except Exception:  # noqa: BLE001 — warm-up is best-effort; never wedge scoring
            logger.exception("weather cold-start warm-up failed for %s", norm_city)
        return True

    def _beyond_refresh_horizon(self, date: str) -> bool:
        """True when ``date`` lies beyond the LAST day the service's ``refresh()``
        can fetch (``today + horizon_days - 1``). False when the service exposes
        no ``horizon_days`` or the date does not parse (fail-open — attempt)."""
        horizon = getattr(self._svc, "horizon_days", None)
        if horizon is None:
            return False
        try:
            from datetime import UTC, datetime, timedelta
            from datetime import date as _date

            target = _date.fromisoformat(date)
            last_refreshable = datetime.now(UTC).date() + timedelta(days=int(horizon) - 1)
            return target > last_refreshable
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _dispatch(strategies: list[Any], method: str, *args: Any) -> None:
        for s in strategies:
            fn = getattr(s, method, None)
            if callable(fn):
                try:
                    fn(*args)
                except Exception:  # noqa: BLE001 — one bad child must not break the rest
                    logger.exception("weather side-channel %s failed", method)
