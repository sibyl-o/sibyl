"""HRRR Short-Range Override — exploit 3km resolution advantage.

For same-day and next-day contracts, HRRR (3km) is superior to GFS (25km)
for convective events. When HRRR disagrees with GFS by >=3F, override the
probability blend to weight HRRR at 80%.

Usage:
    strategy = HRRROverrideStrategy(config=HRRROverrideConfig(), registry=registry)
    signals = await strategy.on_market_data(contract_id, market_data)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.domains.weather.model import _safe_clamp
from sibyl.domains.weather.touchable import touchable_entry
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


@dataclass
class HRRROverrideConfig(StrategyConfig):
    """Configuration for HRRR short-range override strategy."""

    trigger_disagreement_f: float = 3.0
    hrrr_weight: float = 0.8
    max_lead_days: int = 1
    min_edge_cents: int = 4
    kelly_fraction_cap: float = 0.12
    bankroll_cents: int = 100_000
    cooldown_seconds: int = 300
    sigma_default_f: float = 3.5  # Default forecast uncertainty


class HRRROverrideStrategy(TradingStrategy):
    """Override model probability with HRRR-weighted blend for short-range.

    Only fires when:
    1. lead_days <= max_lead_days
    2. |hrrr_temp - gfs_temp| >= trigger_disagreement_f
    3. HRRR data is available in prediction context
    """

    def __init__(
        self,
        config: HRRROverrideConfig | None = None,
        *,
        registry: DomainRegistry | None = None,
    ) -> None:
        cfg = config or HRRROverrideConfig()
        super().__init__(cfg)
        self._config: HRRROverrideConfig = cfg
        self._registry = registry
        self._last_signal_time: dict[str, datetime] = {}

    @property
    def name(self) -> str:
        return "hrrr_override"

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
        if metadata.contract_type not in ("daily_high", "daily_low"):
            return []

        # Get prediction and context
        model = self._registry.get_model_for_contract(contract_id)
        if model is None:
            return []
        plugin = self._registry.get_plugin_by_name("weather")
        context: dict[str, Any] = {}
        if plugin and hasattr(plugin, "get_prediction_context"):
            context = plugin.get_prediction_context(metadata)

        prediction = model.predict_full(contract_id, metadata, **context)
        if prediction is None:
            return []

        # Lead time filter
        lead_days = prediction.get("lead_days")
        if lead_days is not None and lead_days > self._config.max_lead_days:
            return []

        # HRRR data required
        hrrr = context.get("hrrr")
        if hrrr is None:
            return []

        # Compare HRRR vs GFS
        threshold = metadata.extra.get("threshold", 0)
        if metadata.contract_type == "daily_high":
            hrrr_temp = getattr(hrrr, "forecast_high_f", None)
            gfs_temp = context.get("forecast_high_f")
        else:  # daily_low
            hrrr_temp = getattr(hrrr, "forecast_low_f", None)
            gfs_temp = context.get("forecast_low_f")

        if hrrr_temp is None or gfs_temp is None:
            return []

        disagreement = abs(hrrr_temp - gfs_temp)
        if disagreement < self._config.trigger_disagreement_f:
            return []

        # Cooldown
        now = datetime.now(UTC)
        last = self._last_signal_time.get(contract_id)
        if last and (now - last).total_seconds() < self._config.cooldown_seconds:
            return []

        # Compute HRRR-weighted probability using normal CDF
        sigma = self._config.sigma_default_f
        base_prob = prediction.get("probability", 0.5)

        # CDF-based probability from HRRR forecast
        z_hrrr = (threshold - hrrr_temp) / max(sigma, 0.1)
        if metadata.contract_type == "daily_high":
            # P(high > threshold) = 1 - Phi(z) = erfc(z/sqrt(2))/2
            hrrr_prob = 0.5 * math.erfc(z_hrrr / math.sqrt(2.0))
        else:
            # P(low < threshold) = Phi(z)
            hrrr_prob = 0.5 * math.erfc(-z_hrrr / math.sqrt(2.0))

        # Blend: HRRR dominates
        w = self._config.hrrr_weight
        blended_prob = w * hrrr_prob + (1.0 - w) * base_prob
        blended_prob = _safe_clamp(blended_prob)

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

        # Edge
        model_cents = round(blended_prob * 100)
        edge = abs(model_cents - market_cents)
        if edge < self._config.min_edge_cents:
            return []

        # Kelly sizing
        # Price against the touch, not the mid: a YES buy pays the ask and a NO
        # buy costs `100 - bid`. See `weather/touchable.py` — harmless while the
        # spread was synthetic, wrong now the book carries a real quote.
        entry = touchable_entry(
            model_prob=blended_prob,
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
                model_prob=blended_prob,
                confidence=prediction.get("confidence", 0.5),
                strategy=self.name,
                metadata={
                    # The touch THIS decision priced against, recorded here rather
                    # than left to the trader's later re-sample of `quote_quality()`
                    # — that second sample can disagree, and the dangerous direction
                    # is a synthetic-priced trade whose ledger row claims a real
                    # basis. `setdefault` in `_stamp_quote_metadata` preserves this.
                    "quote_bid_cents": entry.bid_cents,
                    "quote_ask_cents": entry.ask_cents,
                    "hrrr_override": True,
                    "hrrr_temp": hrrr_temp,
                    "gfs_temp": gfs_temp,
                    "disagreement_f": round(disagreement, 1),
                    "hrrr_weight": w,
                    "base_prob": base_prob,
                },
            )
        ]
