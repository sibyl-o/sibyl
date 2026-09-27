"""GFS Cycle Sniper — exploit data freshness advantage over market.

GFS runs every 6h at 00Z/06Z/12Z/18Z. Market prices often embed the prior
run. When the newest run shifts the forecast >=2F, we have a 1-3 cycle
advantage worth 0-3c edge bonus.

Usage:
    sniper = CycleSniperStrategy(config=CycleSniperConfig(), registry=registry)
    signals = await sniper.on_market_data(contract_id, market_data)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.domains.weather.data.staleness import forecast_cycle_advantage
from sibyl.domains.weather.touchable import touchable_entry
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


@dataclass
class CycleSniperConfig(StrategyConfig):
    """Configuration for GFS cycle sniper strategy."""

    min_temp_shift_f: float = 2.0
    max_bonus_cents: int = 3
    min_edge_cents: int = 3
    kelly_fraction_cap: float = 0.15
    bankroll_cents: int = 100_000
    cooldown_seconds: int = 300


class CycleSniperStrategy(TradingStrategy):
    """Trade on GFS data freshness advantage.

    Wraps forecast_cycle_advantage() from staleness module. Tracks previous
    forecast per city to detect inter-run temperature shifts.
    """

    def __init__(
        self,
        config: CycleSniperConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
    ) -> None:
        cfg = config or CycleSniperConfig()
        super().__init__(cfg)
        self._config: CycleSniperConfig = cfg
        self._registry = registry
        self._prev_forecasts: dict[str, float] = {}
        self._last_refresh: datetime | None = None
        self._last_signal_time: dict[str, datetime] = {}

    @property
    def name(self) -> str:
        return "cycle_sniper"

    def record_forecast(self, city: str, forecast_high_f: float) -> None:
        """Record a forecast for later shift detection."""
        self._prev_forecasts[city.upper()] = forecast_high_f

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

        # Cooldown check
        now = datetime.now(UTC)
        last = self._last_signal_time.get(contract_id)
        if last and (now - last).total_seconds() < self._config.cooldown_seconds:
            return []

        # Get prediction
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

        # Compute cycle advantage
        city = metadata.extra.get("city", "").upper()
        current_high = context.get("forecast_high_f")
        prev_high = self._prev_forecasts.get(city)
        cycle_bonus = 0.0

        if current_high is not None and self._last_refresh is not None:
            adv = forecast_cycle_advantage(
                self._last_refresh,
                current_high,
                prev_high,
                reference_time=now,
                min_temp_shift_f=self._config.min_temp_shift_f,
            )
            cycle_bonus = min(adv["edge_bonus_cents"], self._config.max_bonus_cents)

            # Update previous forecast
            self._prev_forecasts[city] = current_high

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

        # Edge calculation
        prob = prediction.get("probability", 0.5)
        model_cents = round(prob * 100)
        base_edge = abs(model_cents - market_cents)
        # The gate moves BELOW the touch calculation: `base_edge` is measured
        # against the mid, so gating on it admits trades whose executable edge is
        # zero or negative — the mid-vs-touch error re-entering through the
        # threshold after being removed from the sizing.

        # Kelly sizing against the EXECUTABLE price, not the mid.
        #
        # A YES buy pays the ask and a NO buy costs `100 - bid`, so sizing off the
        # mid overstates edge by half the spread on every entry. That cost
        # nothing while the spread was synthetic (`mid ± half_spread` around a
        # model-derived mid — the spread was invented), but weather books carry a
        # real two-sided quote now and are routinely 10-15c wide near resolution,
        # where half the spread can be the entire "edge".
        #
        # `touchable_entry` also returns None for the case the mid version
        # invents: a model INSIDE the spread, profitable against a price neither
        # side can trade.
        entry = touchable_entry(
            model_prob=prob,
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
        total_edge = entry.edge_cents + cycle_bonus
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
                edge_cents=int(total_edge),
                # SIDE-RELATIVE, as the settle bus and the ensemble read it; the P(YES) rides in
                # `forecast_prob`, which the ledger records (#2165).
                model_prob=entry.side_prob(prob),
                confidence=prediction.get("confidence", 0.5),
                strategy=self.name,
                metadata={
                    "cycle_bonus_cents": cycle_bonus,
                    "base_edge_cents": base_edge,
                    "city": city,
                    "forecast_prob": float(prob),
                },
            )
        ]
