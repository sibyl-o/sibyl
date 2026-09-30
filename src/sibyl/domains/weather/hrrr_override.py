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
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sibyl.domains.weather.model import _safe_clamp, is_tradeable
from sibyl.domains.weather.touchable import touchable_entry
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.domains.registry import DomainRegistry

logger = logging.getLogger(__name__)


def _hrrr_cell_probability(
    *,
    strike: float,
    event_strikes: Sequence[float],
    forecast_f: float,
    sigma: float,
) -> float | None:
    """HRRR's probability for the CELL this contract settles on, or None if unplaceable.

    The strategy used to compute `P(high > strike)` for every leg, whatever the leg was.
    That is correct for exactly one shape — the `greater` top tail — and it has never
    read the leg's direction (`grep -c direction` on main: 0). On a 95F forecast against
    the 70..77 ladder it returned ~1.0 for the bottom tail, for every interval, and for
    the top tail alike: three different contracts, one number.

    Same partition the model uses (`cell_cut_points`, docs/VENUE_FACTS.md): a cell is the
    difference of the survival function at its two cuts, so the cells telescope to 1.
    Survival is metric-agnostic here — `forecast_f` is the high for a daily_high event and
    the low for a daily_low one, and `P(Y > t)` is the same expression either way.
    """
    from sibyl.domains.weather.parser import cell_cut_points

    cuts = cell_cut_points(float(strike), event_strikes)
    if cuts is None:
        return None
    lo_cut, hi_cut = cuts
    sd = max(float(sigma), 0.1)

    def survival(t: float) -> float:
        return 0.5 * math.erfc((t - float(forecast_f)) / sd / math.sqrt(2.0))

    s_lo = 1.0 if lo_cut is None else survival(lo_cut)
    s_hi = 0.0 if hi_cut is None else survival(hi_cut)
    return max(0.0, min(1.0, s_lo - s_hi))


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

    def __post_init__(self) -> None:
        # A weight outside [0, 1] EXTRAPOLATES. Checking the blend alone catches it only
        # sometimes: with equal operands (hrrr = base = 0.5) any weight yields 0.5 and
        # trades on a nonsense configuration. `not 0 <= w <= 1` also rejects NaN.
        if not 0.0 <= self.hrrr_weight <= 1.0:
            raise ValueError(f"hrrr_weight must be in [0, 1], got {self.hrrr_weight!r}")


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
        # `is None` is not the refusal test: `_no_prediction` returns a DICT carrying a
        # 0.5 placeholder, so this guard used to pass a declined contract through and
        # read that placeholder as a forecast. Against a market at 10c, a 40-cent edge
        # invented out of "I cannot place this contract in the venue's partition".
        if not is_tradeable(prediction):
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

        # HRRR's probability for the SAME CELL the contract settles on. Blending an
        # exceedance at the strike with the model's cell mass compares two different
        # events, which is the letter bug reproduced one layer downstream: on a 95F
        # forecast the old reading gave ~1.0 to the bottom tail, every interval and the
        # top tail alike.
        from sibyl.domains.weather import ladder_cache as _wx_ladder_cache

        event_strikes = _wx_ladder_cache.get(
            str(metadata.extra.get("city", "")),
            str(metadata.extra.get("target_date", "")),
            str(metadata.contract_type),
        )
        hrrr_prob = (
            _hrrr_cell_probability(
                strike=float(threshold),
                event_strikes=event_strikes,
                forecast_f=float(hrrr_temp),
                sigma=sigma,
            )
            if event_strikes
            else None
        )
        if hrrr_prob is None:
            # Unplaceable: the override has no opinion about this contract's cell, and a
            # strike-shaped guess is what this replaces. Refusing costs the override.
            return []

        # Blend: HRRR dominates. This is a BELIEF about one cell of the partition and is
        # emitted as such — NOT floored at 0.01. The floor exists for the order (Kelly and
        # `touchable_entry`, below); applied here it put 0.01 on every dead cell, and the
        # six cells of a confident 95F forecast summed to 1.04.
        w = self._config.hrrr_weight
        blended_prob = w * hrrr_prob + (1.0 - w) * base_prob
        if not 0.0 <= blended_prob <= 1.0:
            # Unreachable through a validated config: both inputs are in [0, 1] and so is
            # the weight. The dataclass is mutable, though, and the clamp that used to stand
            # here turned any such blend into a confident 0.99 — so refuse. (NaN fails `<=`.)
            logger.warning(
                "hrrr_override: blend %r outside [0, 1] for %s (hrrr_weight=%r)",
                blended_prob,
                contract_id,
                w,
            )
            return []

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
        # The tradeability floor, applied to the ORDER only. `touchable_entry` refuses
        # exactly 0 or 1, and an honest cell can be exactly 0 once erfc saturates — without
        # the floor here the override goes silent on its most certain cells. It decides the
        # side, the executable edge and the Kelly fraction, so it is recorded beside the
        # belief rather than hidden inside the call.
        order_prob = _safe_clamp(blended_prob)
        entry = touchable_entry(
            model_prob=order_prob,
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
                # The edge this order can capture — the one gated on above and sized from.
                # The mid-based `edge` is a pre-filter only; no order trades at the mid.
                edge_cents=total_edge,
                # SIDE-RELATIVE, as the settle bus and the ensemble read it; the P(YES) rides in
                # `forecast_prob`, which the ledger records (#2165).
                model_prob=entry.side_prob(blended_prob),
                confidence=prediction.get("confidence", 0.5),
                strategy=self.name,
                metadata={
                    "hrrr_override": True,
                    "hrrr_temp": hrrr_temp,
                    "gfs_temp": gfs_temp,
                    "disagreement_f": round(disagreement, 1),
                    "hrrr_weight": w,
                    "base_prob": base_prob,
                    "order_prob": order_prob,
                    "forecast_prob": float(blended_prob),
                },
            )
        ]
