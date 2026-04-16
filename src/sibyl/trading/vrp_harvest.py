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
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

if TYPE_CHECKING:
    from sibyl.learning.regime_state import RegimeState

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
    bankroll_cents: int = 1_000_000  # $10,000 default

    # Historical calibration (Item 1.2) — blend historical win rate with percentile
    vrp_historical_win_rate: float = 0.868  # VRP positive 86.8% of the time
    vrp_avg_spread_pct: float = 4.4  # Avg VRP spread in vol points
    vrp_quartile_window: int = 90  # Days for quartile-based percentile

    # VIX tier sizing (Item 1.1) — Kelly multiplier per VIX tier
    vix_tier_thresholds: list[float] = field(default_factory=lambda: [20.0, 30.0, 40.0, 50.0])
    vix_tier_sizing: list[float] = field(default_factory=lambda: [1.0, 0.8, 0.5, 0.25, 0.0])

    # IVTS gate (Item 1.1) — VIX/VXV term structure inversion check
    ivts_enabled: bool = True
    ivts_backwardation_threshold: float = 1.0  # VIX/VXV > 1.0 = exit

    # GARCH vol direction gate (Item 1.6) — block entry when vol rising
    use_garch_gate: bool = False

    # Vol term structure carry (Item 1.9)
    use_term_structure_carry: bool = False
    carry_boost_threshold: float = 0.05  # annualized carry rate threshold
    carry_boost_kelly_mult: float = 1.15  # Kelly multiplier in steep contango

    # Gap slippage (Item 1.8) — stop-loss fills worse in high-VIX regimes
    gap_slippage_min_pct: float = 0.30  # 30% worse at VIX=20
    gap_slippage_max_pct: float = 0.50  # 50% worse at VIX=40+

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

        # IVTS state (Item 1.1) — VIX / VXV ratio
        self._ivts: float = 0.0

        # Term structure carry state (Item 1.9)
        self._term_carry: float = 0.0  # (VIX3M - VIX) / 90 annualized

        # GARCH vol direction gate (Item 1.6)
        self._garch_vol_increasing: bool = False

        # Cooldown tracking (contract_id → last signal time)
        self._last_signal_time: dict[str, datetime] = {}

        # Composite regime state for regime gating
        self._regime_state: RegimeState | None = None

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
            vrp,
            vix,
            realized_vol,
            vrp_percentile,
            is_premium_fat,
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

    def update_ivts(self, vix: float, vxv: float) -> None:
        """Update IVTS ratio (VIX / VXV).

        IVTS > 1.0 means VIX term structure is in backwardation (stress).
        Egloff, Leippold & Wu (2010) — IVTS as crash predictor.
        """
        if vxv > 0:
            self._ivts = vix / vxv
        else:
            self._ivts = 0.0
        logger.debug("IVTS updated: %.3f (vix=%.1f vxv=%.1f)", self._ivts, vix, vxv)

    def update_term_structure(self, vix: float, vix3m: float) -> None:
        """Update vol term structure carry.

        Carry = (VIX3M - VIX) / 90 (annualized days-to-convergence).
        Steep contango → positive carry → favorable for VRP harvesting.
        """
        self._term_carry = (vix3m - vix) / 90.0 if vix3m > 0 else 0.0
        logger.debug(
            "Term carry updated: %.4f (vix=%.1f vix3m=%.1f)",
            self._term_carry,
            vix,
            vix3m,
        )

    def update_regime_state(self, state: RegimeState) -> None:
        """Update composite regime state for regime gating."""
        self._regime_state = state

    def update_garch_forecast(self, vol_increasing: bool) -> None:
        """Update GARCH vol direction forecast.

        When vol is predicted to increase, entry is blocked (if gate enabled).
        """
        self._garch_vol_increasing = vol_increasing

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
                self._vix,
                self._config.panic_vix,
            )
            return signals

        # Circuit breaker: VIX > 50 hard block (Item 1.1)
        if self._vix > 50.0:
            logger.debug("VRP harvest: VIX %.1f > 50, hard block", self._vix)
            return signals

        # IVTS gate: backwardation = exit (Item 1.1)
        if self._config.ivts_enabled and self._ivts > self._config.ivts_backwardation_threshold:
            logger.debug(
                "VRP harvest: IVTS %.3f > threshold %.3f, blocked",
                self._ivts,
                self._config.ivts_backwardation_threshold,
            )
            return signals

        # GARCH vol direction gate (Item 1.6)
        if self._config.use_garch_gate and self._garch_vol_increasing:
            logger.debug("VRP harvest: GARCH predicts vol increase, blocked")
            return signals

        # Composite regime gating (Item 2)
        if self._regime_state is not None:
            if self._regime_state.macro_regime == 3:
                logger.debug("VRP harvest: macro crisis regime, blocked")
                return signals
            if self._regime_state.credit_regime == 2:
                logger.debug("VRP harvest: credit risk-off regime, blocked")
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
            signal_type,
            contract_id,
            quantity,
            abs(edge_cents),
            self._vrp,
            self._vix,
            kelly,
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

    def _vix_tier_sizing(self) -> float:
        """VIX tier-based Kelly multiplier (Item 1.1).

        Returns a sizing multiplier in [0, 1] based on which VIX tier
        the current VIX level falls into.  Thresholds and multipliers
        are configurable via ``vix_tier_thresholds`` and ``vix_tier_sizing``.
        """
        thresholds = self._config.vix_tier_thresholds
        sizing = self._config.vix_tier_sizing
        for i, t in enumerate(thresholds):
            if self._vix < t:
                return sizing[i] if i < len(sizing) else sizing[-1]
        # Above all thresholds
        return sizing[-1] if sizing else 0.0

    def _compute_kelly(self) -> float:
        """Compute Kelly fraction with calibrated blend and regime sizing.

        Blends historical win rate (70%) with current VRP percentile (30%)
        instead of raw percentile alone (Item 1.2).  Applies VIX tier
        sizing (Item 1.1) and optional term structure carry boost (Item 1.9).
        """
        # Calibrated blend: 70% historical win rate + 30% current percentile
        calibrated_p = 0.7 * self._config.vrp_historical_win_rate + 0.3 * self._vrp_percentile

        kelly = (
            self._config.base_kelly * calibrated_p * self._vix_damping() * self._vix_tier_sizing()
        )

        # Term structure carry boost (Item 1.9)
        if (
            self._config.use_term_structure_carry
            and self._term_carry > self._config.carry_boost_threshold
        ):
            kelly *= self._config.carry_boost_kelly_mult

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
