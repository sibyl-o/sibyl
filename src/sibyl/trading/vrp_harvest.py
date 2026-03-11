"""VRP Harvesting Strategy — systematic variance risk premium collection.

Sells volatility when the VRP (VIX - Realized Vol) is elevated, capturing
the persistent premium between implied and realized volatility.

Academic basis:
    Ilmanen (2011) "Expected Returns" — VRP persistence and magnitude.
    Israelov & Nielsen (2015) — VRP decomposition, long-run ~4 vol pts.
    Bollerslev, Tauchen & Zhou (2009) — VRP predicts equity returns.
    ERN (earlyretirementnow.com) — 10-year live track record.

Signal logic:
    VRP > fat_threshold (4 vol pts)  → SELL_PUT signal (collect premium)
    VRP > spread_threshold (6)       → SELL_SPREAD signal (wider premium)
    VRP < 0 (inverted)               → No signal (market stress)
    VIX > panic_vix (35)             → No signal (regime too volatile)

Kelly sizing:
    fraction = base_kelly * vrp_percentile * vix_damping
    vix_damping = 1.0 when VIX < 20, linearly decays to 0.3 at VIX=35

Usage:
    from sibyl.trading.vrp_harvest import VRPHarvestStrategy, VRPHarvestConfig
    from sibyl.domains.equities.vrp_calculator import VRPCalculator

    strategy = VRPHarvestStrategy(
        config=VRPHarvestConfig(),
        vrp_calculator=VRPCalculator(lookback_days=21),
    )
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)


@dataclass
class VRPHarvestConfig(StrategyConfig):
    """Configuration for VRP harvesting strategy."""

    # VRP thresholds (in vol points)
    fat_threshold: float = 4.0  # Minimum VRP for sell_put signal
    spread_threshold: float = 6.0  # VRP for sell_spread signal (wider premium)

    # VIX circuit breakers
    panic_vix: float = 35.0  # No signals above this VIX level
    calm_vix: float = 20.0  # Full sizing below this VIX level

    # Kelly sizing
    base_kelly: float = 0.10  # Base Kelly fraction (conservative)
    max_kelly: float = 0.25  # Cap on Kelly fraction
    bankroll_cents: int = 10_000_00  # $10,000 default

    # Contract sizing
    default_quantity: int = 1  # Contracts per signal
    max_contracts: int = 10

    # Cooldown (seconds) between signals on the same contract
    signal_cooldown_seconds: int = 3600  # 1 hour


class VRPHarvestStrategy(TradingStrategy):
    """Systematic VRP harvesting via volatility selling.

    Monitors VRP state and generates sell signals when the premium is
    elevated. Uses VIX level as a regime filter to avoid selling vol
    during panic.

    The strategy is domain-agnostic in interface but designed for equity
    options / VIX-related contracts. It can signal on any contract_id
    that the caller routes to it.
    """

    def __init__(
        self,
        config: VRPHarvestConfig | None = None,
        *,
        vrp_calculator: object | None = None,
    ) -> None:
        cfg = config or VRPHarvestConfig()
        super().__init__(cfg)
        self._config: VRPHarvestConfig = cfg
        self._vrp_calculator = vrp_calculator

        # Current VRP state (updated externally via update_vrp_state)
        self._vrp: float = 0.0
        self._vix: float = 0.0
        self._realized_vol: float = 0.0
        self._vrp_percentile: float = 0.5
        self._is_premium_fat: bool = False

        # Live bankroll for Kelly sizing
        self._live_bankroll_cents: int = cfg.bankroll_cents

    @property
    def name(self) -> str:
        return "vrp_harvest"

    def update_vrp_state(
        self,
        vrp: float,
        vix: float,
        realized_vol: float,
        vrp_percentile: float,
        is_premium_fat: bool,
    ) -> None:
        """Inject current VRP state from external computation.

        Typically called by LiveTrader or a scheduler that computes VRP
        from VIX + SPY prices via VRPCalculator.
        """
        self._vrp = vrp
        self._vix = vix
        self._realized_vol = realized_vol
        self._vrp_percentile = vrp_percentile
        self._is_premium_fat = is_premium_fat
        logger.debug(
            "VRP state updated: vrp=%.2f vix=%.2f rvol=%.2f pct=%.2f fat=%s",
            vrp, vix, realized_vol, vrp_percentile, is_premium_fat,
        )

    def update_vrp_from_state(self, vrp_state: object) -> None:
        """Update from a VRPState dataclass (convenience wrapper)."""
        self.update_vrp_state(
            vrp=getattr(vrp_state, "vrp", 0.0),
            vix=getattr(vrp_state, "vix", 0.0),
            realized_vol=getattr(vrp_state, "realized_vol", 0.0),
            vrp_percentile=getattr(vrp_state, "vrp_percentile", 0.5),
            is_premium_fat=getattr(vrp_state, "is_premium_fat", False),
        )

    def update_bankroll(self, equity_cents: int) -> None:
        """Update live bankroll for Kelly sizing."""
        self._live_bankroll_cents = equity_cents

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Generate VRP-based signals.

        Signal logic:
          1. Check VIX panic circuit breaker
          2. Check VRP fat premium threshold
          3. Compute Kelly fraction with VIX damping
          4. Size position and generate Signal
        """
        signals: list[Signal] = []

        # Circuit breaker: panic VIX
        if self._vix >= self._config.panic_vix:
            logger.debug(
                "VRP harvest: VIX %.1f >= panic %.1f, no signal",
                self._vix, self._config.panic_vix,
            )
            return signals

        # No signal if VRP is negative (inverted — market stress)
        if self._vrp <= 0:
            return signals

        # Check cooldown
        if not self._check_cooldown(contract_id):
            return signals

        # Determine signal type based on VRP level
        if self._vrp >= self._config.spread_threshold:
            signal_type = "sell_spread"
        elif self._vrp >= self._config.fat_threshold:
            signal_type = "sell_put"
        else:
            return signals

        # Compute Kelly fraction
        kelly = self._compute_kelly()

        # Compute quantity from Kelly and bankroll
        mid_cents = int(market_data.mid_cents)
        if mid_cents <= 0:
            mid_cents = int(market_data.last_price_cents)
        if mid_cents <= 0:
            return signals

        quantity = self._compute_quantity(kelly, mid_cents)
        if quantity <= 0:
            return signals

        # Model probability: VRP percentile as proxy for win probability
        model_prob = min(0.85, 0.5 + self._vrp_percentile * 0.35)

        # Edge: model thinks YES is worth model_prob, market says mid_cents
        model_cents = int(round(model_prob * 100))
        edge_cents = model_cents - mid_cents

        signal = Signal(
            contract_id=contract_id,
            side=Side.YES if edge_cents > 0 else Side.NO,
            quantity=quantity,
            price_cents=mid_cents,
            edge_cents=abs(edge_cents),
            model_prob=model_prob,
            confidence=min(0.90, self._vrp_percentile),
            strategy=self.name,
            domain="equities",
            kelly_fraction=kelly,
            metadata={
                "signal_type": signal_type,
                "vrp": self._vrp,
                "vix": self._vix,
                "realized_vol": self._realized_vol,
                "vrp_percentile": self._vrp_percentile,
                "vix_damping": self._vix_damping(),
            },
        )
        signals.append(signal)
        self._last_signal_time[contract_id] = datetime.now(UTC)

        logger.info(
            "VRP harvest signal: %s %s qty=%d edge=%d¢ vrp=%.2f vix=%.1f kelly=%.3f",
            signal_type, contract_id, quantity, abs(edge_cents),
            self._vrp, self._vix, kelly,
        )
        return signals

    def _vix_damping(self) -> float:
        """VIX-based damping factor for Kelly sizing.

        Full sizing when VIX < calm_vix, linearly decays to 0.3 at panic_vix.
        """
        if self._vix <= self._config.calm_vix:
            return 1.0
        if self._vix >= self._config.panic_vix:
            return 0.3
        # Linear interpolation
        frac = (self._vix - self._config.calm_vix) / (
            self._config.panic_vix - self._config.calm_vix
        )
        return 1.0 - 0.7 * frac

    def _compute_kelly(self) -> float:
        """Compute Kelly fraction from VRP percentile and VIX damping."""
        kelly = (
            self._config.base_kelly
            * self._vrp_percentile
            * self._vix_damping()
        )
        return min(kelly, self._config.max_kelly)

    def _compute_quantity(self, kelly: float, mid_cents: int) -> int:
        """Compute number of contracts from Kelly fraction and bankroll."""
        if mid_cents <= 0:
            return 0
        # Kelly allocation in cents
        allocation_cents = kelly * self._live_bankroll_cents
        # Each contract costs mid_cents
        qty = int(allocation_cents / mid_cents)
        return min(max(qty, 0), self._config.max_contracts)

    def _check_cooldown(self, contract_id: str) -> bool:
        """Check if enough time has passed since the last signal."""
        last = self._last_signal_time.get(contract_id)
        if last is None:
            return True
        elapsed = (datetime.now(UTC) - last).total_seconds()
        return elapsed >= self._config.signal_cooldown_seconds
