"""Wraps a weather strategy so the WeatherForecastFeeder runs each cycle.

The same wrapper serves both books: the directional strategy (which only reads
plugin context -> needs the refresh) and the ensemble (whose 5 children also
need side-channels). Children are discovered by unwrapping `.strategies` when
present (a SignalEnsembleStrategy), else `[child]`. The refresh city/date set
is accumulated from observed on_market_data contracts.

Cold start: the observed set is empty on the first cycle after every restart,
so ``on_cycle_start``'s feed refreshes nothing and scoring would run against a
cold cache — every prediction stubbed ``no_forecast_data`` for exactly one
cycle (live-diagnosed 2026-07-01). ``on_market_data`` therefore lazily warms
each newly-observed city (``feeder.warm_if_missing``) before delegating to the
child, at most once per (city, date) per cycle.
"""

from __future__ import annotations

import logging
from typing import Any

from sibyl.domains.weather.city_codes import normalize_city
from sibyl.domains.weather.station_tz import latest_closed_local_day
from sibyl.trading.strategy import TradingStrategy

logger = logging.getLogger(__name__)


class WeatherStrategyWrapper(TradingStrategy):
    def __init__(self, child: TradingStrategy, feeder: Any, registry: Any) -> None:
        super().__init__()
        self._child = child
        self._feeder = feeder
        self._registry = registry
        # cid -> (raw_city, norm_city, date, type)
        self._observed: dict[str, tuple[str, str, str, str]] = {}
        # (city, date) pairs already cold-start-warmed THIS cycle (reset each
        # on_cycle_start) — bounds a down forecast API to one targeted attempt per
        # (city, date) per cycle. Keyed by the PAIR (2026-07-02): a city-only key
        # let the first observed date consume the city's single attempt, so a
        # second contract on a DIFFERENT (colder) date for the same city stubbed
        # no_forecast_data for the whole cycle.
        self._warm_attempted: set[tuple[str, str]] = set()

    @property
    def name(self) -> str:
        return f"weather_fed:{getattr(self._child, 'name', 'child')}"

    def _children(self) -> list[Any]:
        subs = getattr(self._child, "strategies", None)
        return list(subs) if subs else [self._child]

    def _observe(self, contract_id: str) -> None:
        if contract_id in self._observed:
            return
        plugin = self._registry.get_plugin_by_name("weather") if self._registry else None
        parser = plugin.get_parser() if plugin else None
        meta = parser.parse(contract_id) if parser else None
        if meta is None:
            return
        raw = meta.extra.get("city", "")
        norm = normalize_city(raw)
        date = meta.extra.get("target_date")
        if norm and date:
            # Store both keys: raw for side-channel dispatch, norm for service look-ups.
            self._observed[contract_id] = (
                raw,
                norm,
                date,
                getattr(meta, "contract_type", "") or "",
            )

    async def on_cycle_start(self, positions: list[Any] | None = None) -> None:
        from datetime import UTC, datetime, timedelta

        # Evict per CITY, on that station's calendar. `d` is the contract's
        # target date, which Kalshi settles on the STATION's local civil day, so
        # comparing it against a single `datetime.now(UTC).date()` compared two
        # different calendars — for up to EIGHT hours a day the UTC date is one
        # ahead of a Pacific station's (7 under PDT, 8 under PST), and the entry
        # was evicted that much early.
        #
        # Early eviction is the harmful direction and late eviction is not: an
        # entry dropped while its contract is still live stops that city being
        # fed for the rest of the session (the cold-start defect this wrapper
        # exists to prevent), whereas an entry kept an extra day costs one
        # redundant refresh. Both the per-station anchor and the unresolvable-city
        # branch below therefore err toward KEEPING.
        now = datetime.now(UTC)
        kept: dict[str, tuple[str, str, str, str]] = {}
        for cid, (raw, norm, d, t) in self._observed.items():
            anchor = latest_closed_local_day(norm, now=now)
            if anchor is None or d >= (anchor - timedelta(days=1)).isoformat():
                kept[cid] = (raw, norm, d, t)
        self._observed = kept
        contracts = list(self._observed.values())  # [(raw, norm, date, type), ...]
        # Cities set uses CITY_COORDS keys for the service refresh call.
        cities = {norm for (_raw, norm, _d, _t) in contracts}
        self._warm_attempted.clear()
        try:
            await self._feeder.feed(self._children(), cities, contracts)
        except Exception:  # noqa: BLE001 — feeder must never wedge the cycle
            logger.exception("weather feeder.feed failed")
        await self._child.on_cycle_start(positions)

    async def on_market_data(
        self,
        contract_id: str,
        market_data: Any,
        orderbook: Any | None = None,
        positions: Any | None = None,
    ) -> list[Any]:
        self._observe(contract_id)
        # Cold-start warm-up (see module docstring): the cycle-start feed only
        # refreshes PREVIOUSLY-observed cities, so a just-observed city's
        # forecasts may be absent — warm it before the child scores, else the
        # whole first cycle stubs no_forecast_data.
        tup = self._observed.get(contract_id)
        if tup is not None:
            _raw, norm, date, _t = tup
            if (norm, date) not in self._warm_attempted:
                self._warm_attempted.add((norm, date))
                try:
                    warmed = await self._feeder.warm_if_missing(norm, date)
                    if warmed:
                        logger.info("weather cold-start warm-up: refreshed %s %s", norm, date)
                except Exception:  # noqa: BLE001 — warm-up must never wedge scoring
                    logger.exception("weather cold-start warm-up failed for %s", norm)
        return await self._child.on_market_data(contract_id, market_data, orderbook, positions)

    async def generate_cycle_signals(
        self,
        positions: Any | None = None,
        equity_cents: int | None = None,
    ) -> list[Any]:
        return await self._child.generate_cycle_signals(positions, equity_cents)

    def set_theta_server(self, server: Any) -> bool:
        """Forward the θ serving sidecar (RSI S3) to the child that prices. True only when
        the child applies it: a child without the hook would trade the incumbent while the
        book reported θ served, so the factory refuses that book."""
        hook = getattr(self._child, "set_theta_server", None)
        return bool(hook(server)) if callable(hook) else False

    def update_bankroll(self, equity_cents: int) -> None:
        self._child.update_bankroll(equity_cents)

    async def on_fill(self, contract_id: str, side: str, price_cents: int, quantity: int) -> None:
        await self._child.on_fill(contract_id, side, price_cents, quantity)

    async def on_start(self) -> None:
        await super().on_start()
        await self._child.on_start()

    async def on_stop(self) -> None:
        await super().on_stop()
        await self._child.on_stop()
