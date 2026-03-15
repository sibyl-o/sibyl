"""Implementation shortfall decomposition tracker.

Measures the gap between the decision price (mid at signal time) and the
actual execution price, decomposed into delay cost (half-spread) and market
impact (remainder).  This is the standard Perold (1988) / Bacidore et al.
(2003) framework adapted for prediction-market cents.

Usage::

    from sibyl.monitoring.implementation_shortfall import (
        Benchmark, FillRecord, ImplementationShortfallTracker,
    )

    tracker = ImplementationShortfallTracker()
    tracker.record_benchmark("KXBTC-UP-50K", "buy", Benchmark(...))
    result = tracker.record_fill("KXBTC-UP-50K", FillRecord(...))
    stats = tracker.get_stats()
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from pathlib import Path

_logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Benchmark:
    """Market snapshot captured at signal (decision) time."""

    signal_time: float  # epoch seconds
    mid_price_cents: int
    best_bid_cents: int
    best_ask_cents: int
    spread_cents: int


@dataclass(frozen=True)
class FillRecord:
    """Execution fill reported by the exchange."""

    fill_time: float  # epoch seconds
    fill_price_cents: int
    quantity: int
    side: str  # "buy" or "sell"
    contract_id: str


@dataclass(frozen=True)
class ShortfallResult:
    """Per-fill implementation shortfall decomposition.

    * **delay_bps** -- half-spread cost at signal time (proxy for timing /
      queue cost).
    * **impact_bps** -- residual cost beyond the half-spread (market impact,
      information leakage, adverse selection).
    * **total_bps** -- ``(fill_price - mid_at_signal) / mid_at_signal * 10000``
      for buys (inverted for sells so positive = worse execution).
    * **delay_seconds** -- wall-clock latency from signal to fill.
    """

    delay_bps: float
    impact_bps: float
    total_bps: float
    delay_seconds: float
    contract_id: str
    side: str


@dataclass
class ShortfallStats:
    """Aggregate shortfall statistics across all recorded fills."""

    mean_total_bps: float
    mean_delay_seconds: float
    mean_impact_bps: float
    n_fills: int


# ---------------------------------------------------------------------------
# Tracker
# ---------------------------------------------------------------------------


class ImplementationShortfallTracker:
    """Track and decompose implementation shortfall for every fill.

    Workflow:

    1. At signal time call :meth:`record_benchmark` with the current
       order-book snapshot (mid, bid, ask, spread).
    2. At fill time call :meth:`record_fill` with the execution report.
       The tracker pops the pending benchmark, computes the decomposition,
       and appends the result to its history.
    3. Call :meth:`get_stats` for aggregate metrics.

    Persistence is via :meth:`save` / :meth:`load` (JSON).
    """

    _MAX_PENDING = 1000

    def __init__(self) -> None:
        self._pending: dict[str, tuple[str, Benchmark]] = {}
        self._history: list[ShortfallResult] = []

    # ---- recording ---------------------------------------------------------

    def record_benchmark(
        self,
        contract_id: str,
        side: str,
        benchmark: Benchmark,
    ) -> None:
        """Store a benchmark snapshot for *contract_id* at signal time.

        Evicts the oldest entries when the pending map exceeds
        ``_MAX_PENDING`` to prevent unbounded memory growth from
        benchmarks that never receive a matching fill.
        """
        if len(self._pending) >= self._MAX_PENDING and contract_id not in self._pending:
            # Evict oldest entries (by insertion order, dicts are ordered in 3.7+)
            excess = len(self._pending) - self._MAX_PENDING + 1
            for key in list(self._pending)[:excess]:
                del self._pending[key]
        self._pending[contract_id] = (side, benchmark)

    def record_fill(
        self,
        contract_id: str,
        fill: FillRecord,
    ) -> ShortfallResult | None:
        """Compute shortfall for *fill* against the stored benchmark.

        Returns the :class:`ShortfallResult`, or ``None`` when no benchmark
        was previously recorded for *contract_id* or when the benchmark mid
        price is zero (division guard).
        """
        if contract_id not in self._pending:
            return None

        side, benchmark = self._pending.pop(contract_id)

        delay_seconds = fill.fill_time - benchmark.signal_time
        mid = benchmark.mid_price_cents
        if mid == 0:
            return None

        # Total shortfall: positive = worse execution for the trader.
        if side == "buy":
            total_bps = (fill.fill_price_cents - mid) / mid * 10_000
        else:
            total_bps = (mid - fill.fill_price_cents) / mid * 10_000

        # Decomposition: delay ~ half-spread, impact ~ remainder.
        half_spread_bps = (benchmark.spread_cents / 2) / mid * 10_000
        delay_bps = half_spread_bps
        impact_bps = total_bps - delay_bps

        result = ShortfallResult(
            delay_bps=delay_bps,
            impact_bps=impact_bps,
            total_bps=total_bps,
            delay_seconds=delay_seconds,
            contract_id=contract_id,
            side=side,
        )
        self._history.append(result)
        return result

    # ---- decision price gap (Item 5.8) -------------------------------------

    def record_decision_fill_gap(
        self,
        decision_price_cents: int,
        fill_price_cents: int,
        side: str,
        quantity: int,
    ) -> float:
        """Record gap between decision price and actual fill.

        Item 5.8: IBKR decision price logging. Tracks the true realized
        slippage from the moment an order was decided to the moment it filled.

        Args:
            decision_price_cents: Mid price at order creation time.
            fill_price_cents: Actual fill price.
            side: "buy" or "sell".
            quantity: Number of contracts.

        Returns:
            Slippage in cents per contract (positive = unfavorable).
        """
        if side == "buy":
            slippage = fill_price_cents - decision_price_cents
        else:
            slippage = decision_price_cents - fill_price_cents
        _logger.info(
            "Decision-fill gap: %+d¢/contract (%s %d @ %d, decided @ %d)",
            slippage,
            side,
            quantity,
            fill_price_cents,
            decision_price_cents,
        )
        return float(slippage)

    # ---- aggregation -------------------------------------------------------

    def get_stats(self) -> ShortfallStats:
        """Return aggregate statistics over all recorded fills."""
        if not self._history:
            return ShortfallStats(
                mean_total_bps=0.0,
                mean_delay_seconds=0.0,
                mean_impact_bps=0.0,
                n_fills=0,
            )

        n = len(self._history)
        return ShortfallStats(
            mean_total_bps=sum(r.total_bps for r in self._history) / n,
            mean_delay_seconds=sum(r.delay_seconds for r in self._history) / n,
            mean_impact_bps=sum(r.impact_bps for r in self._history) / n,
            n_fills=n,
        )

    def get_history(self) -> list[ShortfallResult]:
        """Return a copy of the full shortfall history."""
        return list(self._history)

    # ---- persistence -------------------------------------------------------

    def save(self, path: str) -> None:
        """Persist shortfall history to *path* as JSON."""
        data = {
            "history": [asdict(r) for r in self._history],
            "pending": {
                cid: {"side": side, "benchmark": asdict(bm)}
                for cid, (side, bm) in self._pending.items()
            },
        }
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2))

    def load(self, path: str) -> None:
        """Load shortfall history from *path* (JSON)."""
        p = Path(path)
        if not p.is_file():
            _logger.debug("No shortfall file at %s", path)
            return

        raw = json.loads(p.read_text())

        self._history = [ShortfallResult(**entry) for entry in raw.get("history", [])]

        self._pending = {}
        for cid, pdata in raw.get("pending", {}).items():
            bm = Benchmark(**pdata["benchmark"])
            self._pending[cid] = (pdata["side"], bm)
