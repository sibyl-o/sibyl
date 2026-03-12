"""Regime-aware VRP (Variance Risk Premium) harvesting strategy.

Sells SPY put options (or bull-put spreads in stressed regimes) when the
variance risk premium is elevated and the HMM regime is not in crisis mode.

Design philosophy:
    - Normal regime (HMM bull):  sell naked puts if VRP > 4 vol pts
    - Stressed regime (HMM neutral):  sell bull-put spreads if VRP > 6 vol pts,
      reduce max open contracts to 1 to cap tail exposure
    - Crisis regime (HMM bear):  close all positions immediately

Academic basis:
    Ilmanen (2011) "Expected Returns" — VRP persistence and harvestability.
    Israelov & Nielsen (2015) — systematic decomposition of VRP into
        tradeable components; optimal put-selling strategies.
    ERN "Safe Withdrawal Rate" series — 10-year live track record validating
        put-selling as a volatility premium capture strategy.

This class is intentionally NOT a :class:`TradingStrategy` subclass — it
operates on SPY options (equity derivatives) rather than prediction-market
binary contracts, and has different position lifecycle semantics (DTE-based
rolling, spread vs naked selection, Greek-based sizing).

Usage::

    from sibyl.trading.vrp_regime import VRPRegimeStrategy, VRPRegimeConfig
    from sibyl.domains.equities.vrp_calculator import VRPState

    cfg = VRPRegimeConfig(total_allocation=10_000.0)
    strat = VRPRegimeStrategy(cfg)

    hmm_state = {"hmm_regime": 0.0, "hmm_bull_prob": 0.85, "hmm_bear_prob": 0.03}
    decision = strat.evaluate_regime(hmm_state, vrp_state)
    if decision.action == "sell_put":
        strike = strat.select_strike(spy_price=450.0, delta_target=-0.15, dte=35)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

from sibyl.domains.equities.vrp_calculator import VRPState

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class VRPRegimeConfig:
    """Tunables for the regime-aware VRP harvesting strategy.

    Attributes:
        total_allocation: Total capital allocated in dollars.
        max_contracts: Maximum number of open SPY puts/spreads simultaneously.
        delta_target_low: Lower bound of target delta range for put selection
            (negative for puts; e.g. -0.20 = 20-delta put).
        delta_target_high: Upper bound of target delta range for put selection
            (negative; e.g. -0.15 = 15-delta put).
        dte_min: Minimum acceptable DTE when entering a new position.
        dte_max: Maximum acceptable DTE when entering a new position.
            Positions are typically opened in the 30–45 DTE window.
        profit_take_pct: Close position when premium decays to this fraction
            of entry premium (0.50 = close at 50% profit).
        stop_loss_pct: Close position when mark-to-market loss reaches this
            multiple of entry premium (2.0 = close at 200% loss).
        roll_dte: Roll position when DTE drops below this level (default 14).
        max_loss_per_trade_pct: Hard cap on capital at risk per trade as a
            fraction of total_allocation (0.02 = max 2% per trade).
        vrp_threshold_normal: Minimum VRP to sell a put in the normal (bull)
            regime. Below this, stand aside.
        vrp_threshold_stressed: Minimum VRP to sell a spread in the stressed
            (neutral) regime. Higher bar required due to elevated tail risk.
        use_spreads_in_stress: When True, use bull-put spreads (defined risk)
            in the stressed regime. When False, still sell naked puts but at
            reduced size.
    """

    total_allocation: float = 10_000.0
    max_contracts: int = 2
    delta_target_low: float = -0.20
    delta_target_high: float = -0.15
    dte_min: int = 30
    dte_max: int = 45
    profit_take_pct: float = 0.50
    stop_loss_pct: float = 2.0
    roll_dte: int = 14
    max_loss_per_trade_pct: float = 0.02
    vrp_threshold_normal: float = 4.0
    vrp_threshold_stressed: float = 6.0
    use_spreads_in_stress: bool = True


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RegimeDecision:
    """Outcome of regime evaluation — what action to take and why.

    Attributes:
        action: One of ``"sell_put"``, ``"sell_spread"``, ``"no_trade"``,
            or ``"close_all"``.
        regime: Human-readable regime label: ``"normal"``, ``"stressed"``,
            or ``"crisis"``.
        reason: Plain-English explanation of why this action was chosen.
        vrp: Current VRP at decision time (vol points).
        max_contracts: How many contracts should be open simultaneously at
            most, given the current regime.  May be reduced from the
            config value in stressed conditions.
    """

    action: str
    regime: str
    reason: str
    vrp: float
    max_contracts: int


@dataclass(frozen=True)
class ExitDecision:
    """Result of exit condition check for an existing position.

    Attributes:
        should_exit: True when at least one exit condition is triggered.
        reason: Which exit rule fired, or ``"hold"`` if none.
    """

    should_exit: bool
    reason: str


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------


class VRPRegimeStrategy:
    """Regime-aware VRP harvesting strategy for SPY put selling.

    This strategy is designed for use with real equity options (via Alpaca
    or IBKR) rather than Kalshi binary contracts.  It does not inherit from
    :class:`TradingStrategy` because its signal lifecycle is fundamentally
    different: positions have DTE-based rolling, P/L in premium dollars, and
    Greek-based position management.

    The strategy blends three inputs:
    1. **HMM regime** — from :class:`HMMRegimeDetector` (bull=0, neutral=1, bear=2)
    2. **VRP level** — from :class:`VRPCalculator` (VIX - realized vol in vol pts)
    3. **Config thresholds** — minimum VRP to trade and regime-conditional limits

    Parameters:
        config: VRPRegimeConfig instance.  Uses defaults if None.
    """

    def __init__(self, config: VRPRegimeConfig | None = None) -> None:
        self._config = config or VRPRegimeConfig()

    # ------------------------------------------------------------------
    # Regime evaluation
    # ------------------------------------------------------------------

    def evaluate_regime(
        self,
        hmm_state: dict[str, float],
        vrp_state: VRPState,
    ) -> RegimeDecision:
        """Determine the appropriate trading action given the current regime and VRP.

        Args:
            hmm_state: Dict from :meth:`HMMRegimeDetector.predict` containing
                at minimum ``"hmm_regime"`` (float: 0=bull, 1=neutral, 2=bear).
                May also include ``"hmm_bull_prob"`` and ``"hmm_bear_prob"``.
            vrp_state: Current VRPState from :class:`VRPCalculator`.

        Returns:
            RegimeDecision describing the action, regime, reasoning, and
            the applicable max_contracts cap for this regime.
        """
        cfg = self._config
        vrp = vrp_state.vrp

        hmm_regime_raw = hmm_state.get("hmm_regime", float("nan"))
        if math.isnan(hmm_regime_raw):
            logger.warning("HMM regime is NaN — defaulting to no_trade")
            return RegimeDecision(
                action="no_trade",
                regime="unknown",
                reason="HMM regime unavailable (NaN) — stand aside",
                vrp=vrp,
                max_contracts=0,
            )

        hmm_regime = int(round(hmm_regime_raw))

        # ------------------------------------------------------------------
        # Crisis regime: bear (state 2) — close all open positions
        # ------------------------------------------------------------------
        if hmm_regime == 2:
            bear_prob = hmm_state.get("hmm_bear_prob", float("nan"))
            reason = (
                f"HMM bear regime detected (state=2, bear_prob={bear_prob:.2f}) "
                "— close all VRP positions to avoid tail risk"
                if not math.isnan(bear_prob)
                else "HMM bear regime detected (state=2) — close all VRP positions"
            )
            logger.info("VRPRegimeStrategy: CRISIS — closing all positions. VRP=%.2f", vrp)
            return RegimeDecision(
                action="close_all",
                regime="crisis",
                reason=reason,
                vrp=vrp,
                max_contracts=0,
            )

        # ------------------------------------------------------------------
        # Stressed regime: neutral (state 1) — higher VRP threshold
        # ------------------------------------------------------------------
        if hmm_regime == 1:
            if vrp < cfg.vrp_threshold_stressed:
                reason = (
                    f"Stressed regime (HMM neutral, state=1): VRP={vrp:.2f} < "
                    f"threshold={cfg.vrp_threshold_stressed:.2f} vol pts — insufficient "
                    "premium compensation for tail risk"
                )
                logger.debug("VRPRegimeStrategy: STRESSED, no_trade — VRP too low")
                return RegimeDecision(
                    action="no_trade",
                    regime="stressed",
                    reason=reason,
                    vrp=vrp,
                    max_contracts=0,
                )

            # VRP is fat enough — sell spread or naked put at reduced size
            if cfg.use_spreads_in_stress:
                action = "sell_spread"
                reason = (
                    f"Stressed regime (HMM neutral, state=1): VRP={vrp:.2f} >= "
                    f"threshold={cfg.vrp_threshold_stressed:.2f} — selling bull-put "
                    "spread (defined risk) with max 1 contract"
                )
            else:
                action = "sell_put"
                reason = (
                    f"Stressed regime (HMM neutral, state=1): VRP={vrp:.2f} >= "
                    f"threshold={cfg.vrp_threshold_stressed:.2f} — selling naked put "
                    "at reduced size (max 1 contract)"
                )
            logger.info(
                "VRPRegimeStrategy: STRESSED, %s — VRP=%.2f >= %.2f",
                action,
                vrp,
                cfg.vrp_threshold_stressed,
            )
            return RegimeDecision(
                action=action,
                regime="stressed",
                reason=reason,
                vrp=vrp,
                max_contracts=1,  # Reduced from config.max_contracts in stress
            )

        # ------------------------------------------------------------------
        # Normal regime: bull (state 0) — standard operation
        # ------------------------------------------------------------------
        if vrp < cfg.vrp_threshold_normal:
            reason = (
                f"Normal regime (HMM bull, state=0): VRP={vrp:.2f} < "
                f"threshold={cfg.vrp_threshold_normal:.2f} vol pts — VRP too thin "
                "to justify selling puts; stand aside"
            )
            logger.debug("VRPRegimeStrategy: NORMAL, no_trade — VRP too low")
            return RegimeDecision(
                action="no_trade",
                regime="normal",
                reason=reason,
                vrp=vrp,
                max_contracts=0,
            )

        reason = (
            f"Normal regime (HMM bull, state=0): VRP={vrp:.2f} >= "
            f"threshold={cfg.vrp_threshold_normal:.2f} — selling put, "
            f"max {cfg.max_contracts} contracts"
        )
        logger.info(
            "VRPRegimeStrategy: NORMAL, sell_put — VRP=%.2f >= %.2f",
            vrp,
            cfg.vrp_threshold_normal,
        )
        return RegimeDecision(
            action="sell_put",
            regime="normal",
            reason=reason,
            vrp=vrp,
            max_contracts=cfg.max_contracts,
        )

    # ------------------------------------------------------------------
    # Strike selection
    # ------------------------------------------------------------------

    def select_strike(
        self,
        spy_price: float,
        delta_target: float,
        dte: int,
    ) -> float:
        """Approximate put strike for a target delta and DTE.

        Uses the first-order approximation: for a put with delta ≈ delta_target,
        the strike lies approximately at:

            K ≈ S × exp(delta_target × sqrt(T))

        where T = dte / 252 (time in trading-year fractions).

        This is a rough proxy; precise delta-based strike selection requires a
        Black-Scholes pricer (available in OCaml sibyl-dx via the vol surface).

        Args:
            spy_price: Current SPY spot price (dollars).
            delta_target: Target put delta (negative, e.g. -0.15 for 15-delta).
                Uses config ``delta_target_low`` by default if this is zero.
            dte: Days to expiration of the target option.

        Returns:
            Approximate strike price (dollars), rounded to nearest 0.50.

        Raises:
            ValueError: If spy_price <= 0 or dte <= 0.
        """
        if spy_price <= 0:
            raise ValueError(f"spy_price must be > 0, got {spy_price}")
        if dte <= 0:
            raise ValueError(f"dte must be > 0, got {dte}")
        if delta_target == 0.0:
            delta_target = self._config.delta_target_low

        t_years = dte / 252.0
        # For OTM puts: strike ≈ S * (1 + delta_target * sqrt(T))
        # delta_target is negative for puts, so strike < S
        raw_strike = spy_price * (1.0 + delta_target * math.sqrt(t_years))

        # Round to nearest $0.50 (standard SPY option strike increment)
        rounded = round(raw_strike * 2) / 2.0

        logger.debug(
            "select_strike: spy=%.2f delta=%.2f dte=%d → raw=%.2f rounded=%.2f",
            spy_price,
            delta_target,
            dte,
            raw_strike,
            rounded,
        )
        return rounded

    # ------------------------------------------------------------------
    # Exit conditions
    # ------------------------------------------------------------------

    def check_exit_conditions(
        self,
        entry_premium: float,
        current_premium: float,
        dte_remaining: int,
        current_regime: str,
    ) -> ExitDecision:
        """Evaluate whether an existing position should be exited.

        Checks four exit rules in priority order:
        1. Crisis regime change → close_all
        2. Profit target hit → take_profit
        3. Stop loss triggered → stop_loss
        4. DTE roll threshold reached → roll_dte

        Args:
            entry_premium: Premium received when the position was opened
                (dollars per contract × 100 multiplier, positive).
            current_premium: Current mark-to-market premium of the short option
                (positive = option is worth less than entry; negative = loss).
            dte_remaining: Calendar days remaining until expiration.
            current_regime: Current regime string from :class:`RegimeDecision`.
                Pass ``"crisis"`` to trigger immediate close.

        Returns:
            ExitDecision with ``should_exit`` and a ``reason`` string.
        """
        cfg = self._config

        # Rule 1: Crisis regime — close immediately regardless of P/L
        if current_regime == "crisis":
            return ExitDecision(
                should_exit=True,
                reason="crisis: regime changed to bear — close all VRP positions",
            )

        if entry_premium <= 0:
            logger.warning(
                "entry_premium=%.4f is non-positive; skipping exit checks",
                entry_premium,
            )
            return ExitDecision(should_exit=False, reason="hold")

        # Rule 2: Profit target — option value decayed to (1 - profit_take_pct) of entry
        # A short option starts at entry_premium; profit is realised as premium decays.
        # current_premium < entry_premium * (1 - profit_take_pct) means we've made enough.
        profit_target = entry_premium * (1.0 - cfg.profit_take_pct)
        if current_premium <= profit_target:
            pct_captured = 1.0 - current_premium / entry_premium
            return ExitDecision(
                should_exit=True,
                reason=(
                    f"take_profit: captured {pct_captured:.0%} of premium "
                    f"(current={current_premium:.2f} <= target={profit_target:.2f})"
                ),
            )

        # Rule 3: Stop loss — current premium > entry_premium * (1 + stop_loss_pct)
        # i.e. option has risen to stop_loss_pct × entry_premium above what we received
        stop_loss_level = entry_premium * (1.0 + cfg.stop_loss_pct)
        if current_premium >= stop_loss_level:
            loss_multiple = current_premium / entry_premium - 1.0
            return ExitDecision(
                should_exit=True,
                reason=(
                    f"stop_loss: option at {loss_multiple:.0%}× entry premium "
                    f"(current={current_premium:.2f} >= stop={stop_loss_level:.2f})"
                ),
            )

        # Rule 4: Roll — approaching expiration
        if dte_remaining <= cfg.roll_dte:
            return ExitDecision(
                should_exit=True,
                reason=(
                    f"roll_dte: {dte_remaining}d remaining <= "
                    f"roll threshold {cfg.roll_dte}d — roll to next cycle"
                ),
            )

        return ExitDecision(should_exit=False, reason="hold")

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def config(self) -> VRPRegimeConfig:
        """Read-only access to the configuration."""
        return self._config
