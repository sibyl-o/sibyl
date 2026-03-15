"""Post-trade transaction cost analysis (TCA).

Extends the ImplementationShortfallTracker with a richer 4-way
decomposition and post-fill adverse selection measurement:

1. **Timing cost**: Price movement between signal time and order
   submission (delay cost).
2. **Spread cost**: Half-spread paid to cross the bid-ask.
3. **Impact cost**: Price impact beyond the spread (market movement
   caused by our order).
4. **Opportunity cost**: Unrealized P&L from partial fills or missed
   trades.

Additionally tracks **post-fill adverse selection**: how the midpoint
moves against us after execution (informs whether we're being picked off
by faster traders).

Usage::

    tca = PostTradeTCA(PostTradeTCAConfig(post_fill_horizons=[1.0, 5.0, 30.0]))
    tca.record_signal("BTC-UP-50K", "buy", signal_mid=55, signal_time=t0)
    tca.record_submission("BTC-UP-50K", submission_mid=56, submission_time=t1)
    result = tca.record_fill("BTC-UP-50K", fill_price=57, fill_time=t2, quantity=10)
    tca.record_post_fill_mid("BTC-UP-50K", mid=54, timestamp=t3)
    report = tca.get_report()

References:
    Kissell, R. & Glantz, M. (2003). "Optimal Trading Strategies."
    Bacidore, J. et al. (2003). "Implementation shortfall decomposition."
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class PostTradeTCAConfig:
    """Configuration for post-trade TCA."""

    max_history: int = 1000  # max completed fills to retain
    post_fill_horizons: list[float] = field(
        default_factory=lambda: [1.0, 5.0, 30.0],
    )  # seconds after fill to measure adverse selection

    def __post_init__(self) -> None:
        if self.max_history < 1:
            raise ValueError(f"max_history must be >= 1, got {self.max_history}")


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class SignalSnapshot:
    """Market state at signal generation time."""

    signal_time: float  # epoch seconds
    mid_cents: int
    best_bid_cents: int
    best_ask_cents: int
    side: str  # "buy" or "sell"


@dataclass
class SubmissionSnapshot:
    """Market state at order submission time."""

    submission_time: float
    mid_cents: int


@dataclass(frozen=True, slots=True)
class TCAResult:
    """4-way cost decomposition for a single fill.

    All costs in basis points relative to signal-time mid.
    Positive = worse execution for the trader.

    timing_bps: Cost from signal→submission delay.
    spread_bps: Half-spread at submission time.
    impact_bps: Fill price vs (submission_mid + half_spread) — our market impact.
    opportunity_bps: Cost from partial fill (filled_qty < requested_qty).
    total_bps: Sum of timing + spread + impact.
    """

    contract_id: str
    side: str
    timing_bps: float
    spread_bps: float
    impact_bps: float
    opportunity_bps: float
    total_bps: float
    delay_seconds: float
    fill_price_cents: int
    quantity: int


@dataclass(frozen=True, slots=True)
class AdverseSelectionMeasure:
    """Post-fill midpoint movement at a specific horizon.

    Positive = mid moved against us (adverse selection).
    """

    contract_id: str
    horizon_seconds: float
    adverse_bps: float
    fill_price_cents: int
    post_mid_cents: int


@dataclass
class TCAReport:
    """Aggregate TCA statistics."""

    mean_total_bps: float
    mean_timing_bps: float
    mean_spread_bps: float
    mean_impact_bps: float
    mean_opportunity_bps: float
    mean_delay_seconds: float
    mean_adverse_selection_bps: dict[float, float]  # horizon → mean adverse bps
    n_fills: int


# ---------------------------------------------------------------------------
# PostTradeTCA
# ---------------------------------------------------------------------------


class PostTradeTCA:
    """4-way post-trade transaction cost analyzer.

    Maintains per-contract state from signal → submission → fill → post-fill
    and decomposes execution costs into timing, spread, impact, and
    opportunity components.
    """

    def __init__(self, config: PostTradeTCAConfig | None = None) -> None:
        self._config = config or PostTradeTCAConfig()
        self._signals: dict[str, SignalSnapshot] = {}
        self._submissions: dict[str, SubmissionSnapshot] = {}
        self._fill_prices: dict[str, tuple[int, str]] = {}  # → (price, side)
        self._history: deque[TCAResult] = deque(maxlen=self._config.max_history)
        self._adverse: deque[AdverseSelectionMeasure] = deque(
            maxlen=self._config.max_history * 10,
        )

    @property
    def n_fills(self) -> int:
        """Number of completed fill analyses."""
        return len(self._history)

    # ---- recording pipeline -------------------------------------------------

    def record_signal(
        self,
        contract_id: str,
        side: str,
        signal_mid: int,
        signal_bid: int,
        signal_ask: int,
        signal_time: float,
    ) -> None:
        """Record market state at signal generation time."""
        self._signals[contract_id] = SignalSnapshot(
            signal_time=signal_time,
            mid_cents=signal_mid,
            best_bid_cents=signal_bid,
            best_ask_cents=signal_ask,
            side=side,
        )

    def record_submission(
        self,
        contract_id: str,
        submission_mid: int,
        submission_time: float,
    ) -> None:
        """Record market state at order submission time."""
        self._submissions[contract_id] = SubmissionSnapshot(
            submission_time=submission_time,
            mid_cents=submission_mid,
        )

    def record_fill(
        self,
        contract_id: str,
        fill_price: int,
        fill_time: float,
        quantity: int,
        requested_quantity: int | None = None,
    ) -> TCAResult | None:
        """Compute 4-way TCA decomposition for a fill.

        Args:
            contract_id: The contract that was filled.
            fill_price: Execution price in cents.
            fill_time: Epoch seconds of fill.
            quantity: Number of contracts filled.
            requested_quantity: Original requested quantity (for opportunity cost).
                If None, assumes full fill (opportunity_bps = 0).

        Returns:
            TCAResult, or None if no signal snapshot was recorded.
        """
        signal = self._signals.pop(contract_id, None)
        if signal is None:
            return None

        submission = self._submissions.pop(contract_id, None)
        side = signal.side
        signal_mid = signal.mid_cents

        if signal_mid == 0:
            return None

        sign = 1.0 if side == "buy" else -1.0

        # 1. Timing cost: signal_mid → submission_mid
        if submission is not None:
            timing_bps = sign * (submission.mid_cents - signal_mid) / signal_mid * 10_000
            sub_mid = submission.mid_cents
            delay_seconds = fill_time - signal.signal_time
        else:
            # No submission snapshot: treat submission as signal time
            timing_bps = 0.0
            sub_mid = signal_mid
            delay_seconds = fill_time - signal.signal_time

        # 2. Spread cost: half-spread at submission time (clamped for crossed books)
        raw_spread = signal.best_ask_cents - signal.best_bid_cents
        half_spread = max(0.0, raw_spread) / 2.0
        spread_bps = half_spread / signal_mid * 10_000

        # 3. Impact cost: fill_price vs (sub_mid + half_spread direction)
        expected_fill = sub_mid + sign * half_spread
        impact_bps = sign * (fill_price - expected_fill) / signal_mid * 10_000

        # 4. Opportunity cost: partial fill penalty
        if requested_quantity is not None and requested_quantity > quantity:
            unfilled_frac = (requested_quantity - quantity) / requested_quantity
            # Opportunity = edge we missed on unfilled portion
            total_edge_bps = sign * (fill_price - signal_mid) / signal_mid * 10_000
            opportunity_bps = abs(total_edge_bps) * unfilled_frac
        else:
            opportunity_bps = 0.0

        total_bps = timing_bps + spread_bps + impact_bps

        result = TCAResult(
            contract_id=contract_id,
            side=side,
            timing_bps=timing_bps,
            spread_bps=spread_bps,
            impact_bps=impact_bps,
            opportunity_bps=opportunity_bps,
            total_bps=total_bps,
            delay_seconds=delay_seconds,
            fill_price_cents=fill_price,
            quantity=quantity,
        )
        self._history.append(result)
        self._fill_prices[contract_id] = (fill_price, side)
        logger.info(
            "tca_fill %s %s: total=%.1f bps (timing=%.1f spread=%.1f "
            "impact=%.1f opportunity=%.1f) delay=%.2fs",
            contract_id,
            side,
            result.total_bps,
            result.timing_bps,
            result.spread_bps,
            result.impact_bps,
            result.opportunity_bps,
            result.delay_seconds,
        )
        return result

    def record_post_fill_mid(
        self,
        contract_id: str,
        mid_cents: int,
        timestamp: float,
        horizon_seconds: float = 0.0,
    ) -> AdverseSelectionMeasure | None:
        """Record post-fill midpoint for adverse selection measurement.

        Args:
            contract_id: Contract that was filled.
            mid_cents: Current midpoint.
            timestamp: Not used for horizon matching (caller decides when).
            horizon_seconds: Actual elapsed seconds since fill.

        Returns:
            AdverseSelectionMeasure, or None if no fill recorded.
        """
        entry = self._fill_prices.get(contract_id)
        if entry is None:
            return None

        fill_price, side = entry
        if fill_price == 0:
            return None

        sign = 1.0 if side == "buy" else -1.0
        # Adverse = mid moved against us: for buy, mid went down
        adverse_bps = -sign * (mid_cents - fill_price) / fill_price * 10_000

        measure = AdverseSelectionMeasure(
            contract_id=contract_id,
            horizon_seconds=horizon_seconds,
            adverse_bps=adverse_bps,
            fill_price_cents=fill_price,
            post_mid_cents=mid_cents,
        )
        self._adverse.append(measure)
        return measure

    # ---- reporting ----------------------------------------------------------

    def get_report(self) -> TCAReport:
        """Aggregate TCA statistics across all recorded fills."""
        if not self._history:
            return TCAReport(
                mean_total_bps=0.0,
                mean_timing_bps=0.0,
                mean_spread_bps=0.0,
                mean_impact_bps=0.0,
                mean_opportunity_bps=0.0,
                mean_delay_seconds=0.0,
                mean_adverse_selection_bps={},
                n_fills=0,
            )

        results = list(self._history)
        n = len(results)

        # Mean adverse selection by horizon (approximate)
        adverse_bps_by_horizon: dict[float, float] = {}
        if self._adverse:
            all_adverse = [m.adverse_bps for m in self._adverse]
            adverse_bps_by_horizon[0.0] = float(np.mean(all_adverse))

        return TCAReport(
            mean_total_bps=sum(r.total_bps for r in results) / n,
            mean_timing_bps=sum(r.timing_bps for r in results) / n,
            mean_spread_bps=sum(r.spread_bps for r in results) / n,
            mean_impact_bps=sum(r.impact_bps for r in results) / n,
            mean_opportunity_bps=sum(r.opportunity_bps for r in results) / n,
            mean_delay_seconds=sum(r.delay_seconds for r in results) / n,
            mean_adverse_selection_bps=adverse_bps_by_horizon,
            n_fills=n,
        )

    def get_history(self) -> list[TCAResult]:
        """Return a copy of the fill analysis history."""
        return list(self._history)

    def reset(self) -> None:
        """Clear all state."""
        self._signals.clear()
        self._submissions.clear()
        self._fill_prices.clear()
        self._history.clear()
        self._adverse.clear()
