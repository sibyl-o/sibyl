"""Precipitation Timing Scanner — exploit hourly distribution patterns.

GFS provides hourly precipitation forecasts. Daily rain contracts can't
distinguish between concentrated thunderstorms (>80% in 3 hours) and
steady all-day rain (<30% in any 3 hours). This strategy:
- Fades (sells) expensive rain contracts when rain is concentrated (thunderstorm)
- Buys cheap rain contracts when rain is steady (reliable accumulation)

Usage:
    scanner = PrecipTimingScanner(config=PrecipTimingConfig(), registry=registry)
    signals = await scanner.on_market_data(contract_id, market_data)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.domains.weather.touchable import touchable_entry
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


@dataclass
class PrecipTimingConfig(StrategyConfig):
    """Configuration for precipitation timing scanner."""

    concentration_threshold: float = 0.8  # 3h max / daily total
    steady_threshold: float = 0.3
    fade_min_market_cents: int = 55  # Only fade expensive
    buy_max_market_cents: int = 45  # Only buy cheap
    min_daily_precip_in: float = 0.1  # Ignore trace amounts
    kelly_fraction_cap: float = 0.08
    bankroll_cents: int = 100_000
    cooldown_seconds: int = 600
    min_edge_cents: int = 3


class PrecipTimingScanner(TradingStrategy):
    """Exploit hourly precipitation concentration patterns."""

    def __init__(
        self,
        config: PrecipTimingConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
    ) -> None:
        cfg = config or PrecipTimingConfig()
        super().__init__(cfg)
        self._config: PrecipTimingConfig = cfg
        self._registry = registry
        self._hourly_cache: dict[str, list[float]] = {}  # city-date -> hourly precip
        self._last_signal_time: dict[str, datetime] = {}

    @property
    def name(self) -> str:
        return "precip_timing"

    def set_hourly_precip(self, city: str, target_date: str, hourly: list[float]) -> None:
        """Inject hourly precipitation data (called externally)."""
        self._hourly_cache[f"{city.upper()}-{target_date}"] = hourly

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        if self._registry is None:
            return []

        metadata = self._registry.parse_contract(contract_id)
        if metadata is None or metadata.domain != "weather":
            return []
        if metadata.contract_type != "precipitation":
            return []

        # Cooldown
        now = datetime.now(UTC)
        last = self._last_signal_time.get(contract_id)
        if last and (now - last).total_seconds() < self._config.cooldown_seconds:
            return []

        city = metadata.extra.get("city", "").upper()
        target_date = metadata.extra.get("target_date", "")
        cache_key = f"{city}-{target_date}"

        hourly = self._hourly_cache.get(cache_key, [])
        if not hourly or len(hourly) < 6:
            return []

        daily_total = sum(hourly)
        if daily_total < self._config.min_daily_precip_in:
            return []

        concentration = concentration_ratio(hourly)

        # Market price
        if market_data.yes_bid_cents is not None and market_data.yes_ask_cents is not None:
            market_cents = (market_data.yes_bid_cents + market_data.yes_ask_cents) // 2
        elif market_data.last_price_cents is not None:
            # Kept only for the diagnostic `base_edge_cents`. It must NOT reach
            # sizing: a last trade is not a price you can take, and `touchable_entry`
            # refuses it, so a signal can never be emitted from this branch.
            market_cents = market_data.last_price_cents
        else:
            return []

        # Get model prediction for edge calculation
        model = self._registry.get_model_for_contract(contract_id)
        if model is None:
            return []
        plugin = self._registry.get_plugin_by_name("weather")
        context: dict[str, Any] = {}
        if plugin and hasattr(plugin, "get_prediction_context"):
            context = plugin.get_prediction_context(metadata)
        from sibyl.domains.weather.model import is_tradeable

        prediction = model.predict_full(contract_id, metadata, **context)
        # `is None` is not the refusal test: `_no_prediction` returns a DICT carrying a
        # 0.5 placeholder, so this guard used to pass a declined contract through and
        # read that placeholder as a forecast. Against a market at 10c, a 40-cent edge
        # invented out of "I cannot place this contract in the venue's partition".
        if not is_tradeable(prediction):
            return []

        prob = prediction.get("probability", 0.5)
        side: Side | None = None

        if concentration > self._config.concentration_threshold:
            # Thunderstorm: concentrated rain. Fade expensive rain contracts.
            if market_cents < self._config.fade_min_market_cents:
                return []
            # Concentrated rain is less likely to hit daily total threshold
            adjusted_prob = max(0.05, prob * 0.7)
            side = Side.NO
        elif concentration < self._config.steady_threshold:
            # Steady rain: reliable accumulation. Buy cheap rain contracts.
            if market_cents > self._config.buy_max_market_cents:
                return []
            adjusted_prob = min(0.95, prob * 1.3)
            side = Side.YES
        else:
            return []

        # Edge calculation
        model_cents = round(adjusted_prob * 100)
        if side == Side.YES:
            edge = model_cents - market_cents
        else:
            edge = market_cents - model_cents
        if edge < self._config.min_edge_cents:
            return []

        # Kelly sizing
        # Price against the touch, not the mid: a YES buy pays the ask and a NO
        # buy costs `100 - bid`. See `weather/touchable.py` — harmless while the
        # spread was synthetic, wrong now the book carries a real quote.
        entry = touchable_entry(
            model_prob=adjusted_prob,
            bid_cents=market_data.yes_bid_cents,
            ask_cents=market_data.yes_ask_cents,
        )
        if entry is None:
            return []
        side = Side.YES if entry.side_yes else Side.NO

        # Gate and record the edge the trade ACTUALLY has. Recording the
        # mid-based figure while sizing against the touch would put an edge in
        # the ledger that no order could ever have captured — the exact
        # measurement inconsistency this work exists to remove.
        total_edge = entry.edge_cents
        if total_edge < self._config.min_edge_cents:
            return []

        kelly = min(entry.kelly_fraction, self._config.kelly_fraction_cap)
        bankroll_dollars = self._config.bankroll_cents / 100.0
        price = entry.price_cents / 100.0
        quantity = int(kelly * bankroll_dollars / max(price, 0.01))
        quantity = max(0, min(quantity, 50))
        if quantity <= 0:
            return []

        self._last_signal_time[contract_id] = now

        return [
            Signal(
                contract_id=contract_id,
                side=side,
                quantity=quantity,
                price_cents=entry.price_cents,
                edge_cents=edge,
                # SIDE-RELATIVE, as the settle bus and the ensemble read it; the P(YES) rides in
                # `forecast_prob`, which the ledger records (#2165).
                model_prob=entry.side_prob(adjusted_prob),
                confidence=prediction.get("confidence", 0.5),
                strategy=self.name,
                metadata={
                    "concentration_ratio": round(concentration, 3),
                    "daily_precip_in": round(daily_total, 3),
                    "pattern": (
                        "thunderstorm"
                        if concentration > self._config.concentration_threshold
                        else "steady"
                    ),
                    "city": city,
                    "forecast_prob": float(adjusted_prob),
                },
            )
        ]


def concentration_ratio(hourly: list[float]) -> float:
    """Compute 3-hour concentration ratio: max(3h window sum) / daily total.

    Returns 0.0 if daily total is zero.
    """
    total = sum(hourly)
    if total <= 0:
        return 0.0
    max_3h = 0.0
    for i in range(len(hourly) - 2):
        window = sum(hourly[i : i + 3])
        if window > max_3h:
            max_3h = window
    return max_3h / total
