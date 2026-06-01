"""
Statistical arbitrage strategy for correlated prediction market contracts.

Identifies contracts with structural relationships (e.g., "Chiefs win AFC"
implies possible "Chiefs win Super Bowl") and trades when their prices
diverge beyond expected bounds.

Core concept:
    If P(A) must be >= P(B) by logical necessity (B implies A occurred),
    then when contract_A trades below contract_B, the spread is mispriced.
    Buy A, sell B, and wait for mean reversion.

Example:
    "KC wins AFC" at 40c, "KC wins Super Bowl" at 45c
    → Super Bowl win requires AFC win, so AFC should be >= Super Bowl
    → Buy AFC@40, sell Super Bowl@45 → 5c expected convergence

Usage:
    from sibyl.trading.stat_arb import StatArbStrategy, StatArbConfig

    strategy = StatArbStrategy(config=StatArbConfig(z_score_threshold=2.0))
    strategy.add_pair("KXNFL-26-AFC-KC", "KXNFL-26-SB-KC", relationship="implies")
    signals = await strategy.on_market_data(contract_id, market_data)
"""

from __future__ import annotations

import logging
import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)


@dataclass
class StatArbConfig(StrategyConfig):
    """Configuration for statistical arbitrage."""

    z_score_threshold: float = 2.0  # Standard deviations from mean spread to trigger
    lookback_window: int = 100  # Number of spread observations for mean/std calculation
    min_observations: int = 20  # Minimum observations before trading
    max_contracts_per_signal: int = 50
    cooldown_seconds: int = 30
    min_edge_cents: int = 2  # Minimum spread divergence in cents
    spread_mode: Literal["price", "log_price", "auto"] = "price"
    # Cointegration gate (urca via the warm R worker, else a manual Engle-Granger
    # ADF fallback). Default OFF (advisory) — pairs trade on z-score as before;
    # when True, a pair only generates signals once it's confirmed cointegrated,
    # so we don't mean-revert a spread that isn't actually stationary.
    require_cointegration: bool = False
    cointegration_recheck_interval: int = 20  # re-test every N new observations


@dataclass
class ContractPairDef:
    """Definition of a correlated contract pair for stat arb."""

    contract_a: str  # "Parent" contract (e.g., "wins AFC")
    contract_b: str  # "Child" contract (e.g., "wins Super Bowl")
    relationship: str = "implies"  # "implies" (A >= B), "inverse", "correlated"
    expected_spread_cents: float = 0.0  # Historical mean spread (A - B)


@dataclass
class PairState:
    """Runtime state for a tracked pair."""

    definition: ContractPairDef
    price_a: int | None = None
    price_b: int | None = None
    spread_history: deque = field(default_factory=lambda: deque(maxlen=100))
    last_signal_at: datetime | None = None
    spread_mode: str = "price"
    # Auto-mode: track both until locked
    _log_spread_history: deque = field(default_factory=lambda: deque(maxlen=100))
    _auto_locked: str | None = None
    # Cointegration gate: per-leg price histories (for the Engle-Granger test) +
    # the cached verdict. None = not yet tested / unknown (advisory: don't block).
    price_a_history: deque = field(default_factory=lambda: deque(maxlen=100))
    price_b_history: deque = field(default_factory=lambda: deque(maxlen=100))
    cointegrated: bool | None = None
    _coint_checked_at: int = 0  # spread_history length at last cointegration test

    def _raw_spread(self, mode: str) -> float | None:
        """Compute spread in the given mode."""
        if self.price_a is None or self.price_b is None:
            return None
        if mode == "log_price":
            if self.price_a <= 0 or self.price_b <= 0:
                return None
            return math.log(self.price_a) - math.log(self.price_b)
        return float(self.price_a - self.price_b)

    @property
    def current_spread(self) -> float | None:
        """Current spread in the configured mode."""
        effective = self._auto_locked if self._auto_locked else self.spread_mode
        if effective == "auto":
            effective = "price"
        return self._raw_spread(effective)

    @property
    def mean_spread(self) -> float | None:
        """Mean of historical spread observations."""
        if len(self.spread_history) < 2:
            return None
        return float(sum(self.spread_history)) / len(self.spread_history)

    @property
    def std_spread(self) -> float | None:
        """Standard deviation of historical spread."""
        if len(self.spread_history) < 2:
            return None
        mean = self.mean_spread
        variance = sum((x - mean) ** 2 for x in self.spread_history) / (
            len(self.spread_history) - 1
        )
        return math.sqrt(variance) if variance > 0 else None

    @property
    def z_score(self) -> float | None:
        """Z-score of current spread vs historical distribution."""
        spread = self.current_spread
        mean = self.mean_spread
        std = self.std_spread
        if spread is not None and mean is not None and std is not None and std > 0:
            return (spread - mean) / std
        return None


def _engle_granger_cointegrated(
    a: list[float], b: list[float], *, crit_5pct: float = -3.34
) -> bool | None:
    """Manual Engle-Granger cointegration test (no statsmodels) — the fallback
    when the R worker (urca) is unavailable.

    OLS ``a = c + beta*b`` → residuals (the candidate cointegrating spread), then
    a Dickey-Fuller t-test on the residuals (``Δr_t = c + gamma*r_{t-1}``).
    Returns True when the unit-root null is rejected at ~5%, False otherwise, None
    on degenerate input. The default ``crit_5pct=-3.34`` is the Engle-Granger
    *residual-based* 5% critical value (one regressor + constant, MacKinnon 2010)
    — NOT the plain DF -2.86, which would false-positive on spurious regressions
    of independent random walks. No augmentation lags — a deliberately simple
    proxy for the degraded path; urca is the real test.
    """
    import numpy as np

    av = np.asarray(a, dtype=float)
    bv = np.asarray(b, dtype=float)
    if len(av) < 20 or len(av) != len(bv):
        return None
    X = np.column_stack([np.ones(len(bv)), bv])
    try:
        coef, *_ = np.linalg.lstsq(X, av, rcond=None)
        resid = av - X @ coef
        r_lag = resid[:-1]
        dr = np.diff(resid)
        if len(r_lag) < 10 or float(np.std(r_lag)) < 1e-12:
            return None
        xd = np.column_stack([np.ones(len(r_lag)), r_lag])
        beta, *_ = np.linalg.lstsq(xd, dr, rcond=None)
        e = dr - xd @ beta
        dof = len(dr) - 2
        if dof < 1:
            return None
        sigma2 = float(e @ e) / dof
        se = math.sqrt(sigma2 * float(np.linalg.inv(xd.T @ xd)[1, 1]))
        if se <= 0:
            return None
        t_stat = float(beta[1]) / se
    except (np.linalg.LinAlgError, ValueError):
        return None
    return bool(t_stat < crit_5pct)


class StatArbStrategy(TradingStrategy):
    """Statistical arbitrage on correlated contract pairs.

    Monitors price spreads between logically related contracts and
    generates signals when the spread diverges beyond z_score_threshold
    standard deviations from its historical mean.

    Pairs must be registered via add_pair() before they can be traded.
    The strategy builds a spread history from incoming market data and
    starts generating signals after min_observations are collected.
    """

    def __init__(self, config: StatArbConfig | None = None):
        cfg = config or StatArbConfig()
        super().__init__(cfg)
        self._config: StatArbConfig = cfg

        # Pair tracking
        self._pairs: dict[str, PairState] = {}  # pair_key -> state
        self._contract_to_pairs: dict[str, list[str]] = {}  # contract_id -> [pair_keys]

        self._stats = {
            "signals_generated": 0,
            "pairs_tracked": 0,
            "convergence_trades": 0,
        }

    @property
    def name(self) -> str:
        return "stat_arb"

    @property
    def stats(self) -> dict:
        return {**self._stats}

    def add_pair(
        self,
        contract_a: str,
        contract_b: str,
        relationship: str = "implies",
    ) -> str:
        """Register a correlated pair for monitoring.

        Returns the pair key for reference.
        """
        pair_def = ContractPairDef(
            contract_a=contract_a,
            contract_b=contract_b,
            relationship=relationship,
        )
        pair_key = f"{contract_a}|{contract_b}"
        self._pairs[pair_key] = PairState(
            definition=pair_def,
            spread_history=deque(maxlen=self._config.lookback_window),
            spread_mode=self._config.spread_mode,
            _log_spread_history=deque(maxlen=self._config.lookback_window),
            price_a_history=deque(maxlen=self._config.lookback_window),
            price_b_history=deque(maxlen=self._config.lookback_window),
        )

        # Map contracts to pairs for fast lookup
        self._contract_to_pairs.setdefault(contract_a, []).append(pair_key)
        self._contract_to_pairs.setdefault(contract_b, []).append(pair_key)

        self._stats["pairs_tracked"] = len(self._pairs)
        logger.info("StatArb: tracking pair %s (%s)", pair_key, relationship)
        return pair_key

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Update price tracking and check for stat arb signals."""
        pair_keys = self._contract_to_pairs.get(contract_id, [])
        if not pair_keys:
            return []

        # Get current price
        price_cents = self._extract_price(market_data, orderbook)
        if price_cents is None:
            return []

        signals: list[Signal] = []

        for pair_key in pair_keys:
            pair = self._pairs[pair_key]

            # Update the correct side
            if contract_id == pair.definition.contract_a:
                pair.price_a = price_cents
            elif contract_id == pair.definition.contract_b:
                pair.price_b = price_cents

            # Record spread observation
            spread = pair.current_spread
            if spread is not None:
                pair.spread_history.append(spread)
                # Aligned per-leg price histories for the cointegration test.
                if pair.price_a is not None and pair.price_b is not None:
                    pair.price_a_history.append(float(pair.price_a))
                    pair.price_b_history.append(float(pair.price_b))

            # Auto mode: also track log spread for variance comparison
            if pair.spread_mode == "auto" and pair._auto_locked is None:
                log_sp = pair._raw_spread("log_price")
                if log_sp is not None:
                    pair._log_spread_history.append(log_sp)
                # Lock in mode after min_observations
                if len(pair.spread_history) >= self._config.min_observations:
                    price_var = self._deque_var(pair.spread_history)
                    log_var = self._deque_var(pair._log_spread_history)
                    if price_var is not None and log_var is not None:
                        pair._auto_locked = "log_price" if log_var < price_var else "price"
                        # Re-record history in locked mode
                        logger.info(
                            "StatArb auto-locked %s to %s mode (price_var=%.4f, log_var=%.4f)",
                            pair.definition.contract_a,
                            pair._auto_locked,
                            price_var,
                            log_var,
                        )

            # Check for signal
            pair_signals = self._check_pair(pair)
            signals.extend(pair_signals)

        return signals

    def _check_cointegration(self, pair: PairState) -> bool | None:
        """Engle-Granger cointegration verdict for the pair's two legs.

        Primary: urca's ADF via the warm R worker (``get_rbridge().fit_cointegration``).
        Fallback (R absent): the manual :func:`_engle_granger_cointegrated`. Returns
        True/False, or None when there isn't enough aligned history to decide
        (advisory — :meth:`_check_pair` doesn't block on None).
        """
        a = list(pair.price_a_history)
        b = list(pair.price_b_history)
        n = min(len(a), len(b))
        if n < self._config.min_observations:
            return None
        a, b = a[-n:], b[-n:]
        try:
            from sibyl.ipc.r_bridge import get_rbridge

            rb = get_rbridge()
            if rb is not None:
                verdict = rb.fit_cointegration(a, b).get("cointegrated")
                if isinstance(verdict, bool):
                    return verdict
        except Exception:
            logger.debug("R cointegration failed; using Python Engle-Granger", exc_info=True)
        return _engle_granger_cointegrated(a, b)

    def _check_pair(self, pair: PairState) -> list[Signal]:
        """Check a pair for stat arb opportunity."""
        if len(pair.spread_history) < self._config.min_observations:
            return []

        # Cointegration gate (opt-in). Only mean-revert a spread that's actually
        # stationary. Advisory when the verdict is unknown (None) — don't block.
        if self._config.require_cointegration:
            n = len(pair.spread_history)
            if pair.cointegrated is None or (
                n - pair._coint_checked_at >= self._config.cointegration_recheck_interval
            ):
                pair.cointegrated = self._check_cointegration(pair)
                pair._coint_checked_at = n
            if pair.cointegrated is False:
                return []  # not cointegrated → no mean-reversion signal

        z = pair.z_score
        if z is None:
            return []

        spread = pair.current_spread
        if spread is None:
            return []

        # Z-score beyond threshold → spread has diverged
        if abs(z) < self._config.z_score_threshold:
            return []

        effective_mode = pair._auto_locked or pair.spread_mode
        if effective_mode == "log_price":
            # In log mode, convert min_edge_cents to log-scale threshold
            log_threshold = math.log(1.0 + self._config.min_edge_cents / 50.0)
            if abs(spread) < log_threshold:
                return []
        elif abs(spread) < self._config.min_edge_cents:
            return []

        signals = []

        if z < -self._config.z_score_threshold:
            # Spread is abnormally negative (A is cheap relative to B)
            # Buy A (expect it to rise relative to B)
            # Sell B (expect it to fall relative to A)
            # Stat arb sizing: use Kelly fraction based on z-score confidence.
            # Kelly f* = edge / odds.  Here edge ≈ spread divergence and
            # odds ≈ 1 (even-money), so f* ≈ confidence.  We scale
            # max_contracts by this fraction to avoid always betting max.
            confidence = min(1.0, abs(z) / 4.0)
            kelly_frac = max(0.1, confidence)  # Floor at 10% to avoid tiny orders
            kelly_qty = max(1, int(round(self._config.max_contracts_per_signal * kelly_frac)))

            if pair.price_a is not None and 1 <= pair.price_a <= 99:
                signals.append(
                    Signal(
                        contract_id=pair.definition.contract_a,
                        side=Side.YES,
                        quantity=kelly_qty,
                        price_cents=pair.price_a,
                        edge_cents=int(round(abs(spread))),
                        model_prob=0.5,  # No directional view, just spread
                        confidence=confidence,
                        strategy=self.name,
                    )
                )
            if pair.price_b is not None and 1 <= pair.price_b <= 99:
                signals.append(
                    Signal(
                        contract_id=pair.definition.contract_b,
                        side=Side.NO,
                        quantity=kelly_qty,
                        price_cents=100 - pair.price_b,
                        edge_cents=int(round(abs(spread))),
                        model_prob=0.5,
                        confidence=confidence,
                        strategy=self.name,
                    )
                )

        elif z > self._config.z_score_threshold:
            # Spread is abnormally positive (A is expensive relative to B)
            # Sell A, Buy B
            confidence = min(1.0, abs(z) / 4.0)
            kelly_frac = max(0.1, confidence)
            kelly_qty = max(1, int(round(self._config.max_contracts_per_signal * kelly_frac)))

            if pair.price_a is not None and 1 <= pair.price_a <= 99:
                signals.append(
                    Signal(
                        contract_id=pair.definition.contract_a,
                        side=Side.NO,
                        quantity=kelly_qty,
                        price_cents=100 - pair.price_a,
                        edge_cents=int(round(abs(spread))),
                        model_prob=0.5,
                        confidence=confidence,
                        strategy=self.name,
                    )
                )
            if pair.price_b is not None and 1 <= pair.price_b <= 99:
                signals.append(
                    Signal(
                        contract_id=pair.definition.contract_b,
                        side=Side.YES,
                        quantity=kelly_qty,
                        price_cents=pair.price_b,
                        edge_cents=int(round(abs(spread))),
                        model_prob=0.5,
                        confidence=confidence,
                        strategy=self.name,
                    )
                )

        if signals:
            self._stats["signals_generated"] += len(signals)
            self._stats["convergence_trades"] += 1
            logger.info(
                "STAT_ARB %s|%s: spread=%.4f z=%.2f signals=%d",
                pair.definition.contract_a,
                pair.definition.contract_b,
                spread,
                z,
                len(signals),
            )

        return signals

    @staticmethod
    def _deque_var(d: deque) -> float | None:
        """Variance of a deque of floats."""
        if len(d) < 2:
            return None
        arr = list(d)
        mean = sum(arr) / len(arr)
        return sum((x - mean) ** 2 for x in arr) / (len(arr) - 1)  # type: ignore[no-any-return]

    def _extract_price(self, market_data: MarketData, orderbook: OrderBook | None) -> int | None:
        """Extract best price from market data."""
        if orderbook is not None and orderbook.mid_price_cents is not None:
            return int(orderbook.mid_price_cents)
        if market_data.last_price_cents and 1 <= market_data.last_price_cents <= 99:
            return market_data.last_price_cents
        return None
