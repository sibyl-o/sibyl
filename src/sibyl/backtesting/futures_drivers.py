"""Backtest drivers for the futures pipeline (Phase 1 chunk D.6).

Three pure-logic drivers that a futures-aware backtester invokes per
simulated trading day. Each is a thin glue layer between the production
modules (MarkToMarketSettler, MarginManager, RollScheduler) and a
historical-data fixture that supplies settlement prices day-by-day.

This module is *gated* by ``LiveBacktestConfig.enable_futures_pipeline``
(default False, set explicitly by the caller). When the flag is False
the WalkForwardLiveBacktester does not import or instantiate any of
these drivers — every existing backtest configuration runs untouched.

Why drivers and not direct calls into the production modules:
  * Backtests don't have a live broker, so the MtM settler needs a
    fixture-driven settlement-price source. ``BacktestMtmDriver`` wraps
    a CSV/JSON of historical settles and adapts it to the
    ``MarkPriceFetcher`` callable the production settler accepts.
  * Margin-call simulation needs to *act* on a breach (forced reduce,
    backtest abort) rather than just log it. ``BacktestMarginEnforcer``
    surfaces a ``MarginCallEvent`` so the backtester chooses the
    response (per the ADR-003 plan, Phase 1 paper-trading aborts the
    backtest run; later phases may simulate forced liquidation).
  * Roll dates are deterministic from the registry, but the backtester
    needs to *generate orders* from a RollSignal. ``BacktestRollDriver``
    is the thin shim that does that conversion.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from sibyl.learning.mtm_settler import MarkToMarketSettler
from sibyl.learning.settlement_bus import MarkToMarketEvent
from sibyl.markets.base import Position
from sibyl.markets.roll_scheduler import RollScheduler, RollSignal
from sibyl.risk.margin_manager import MarginManager, MarginSnapshot

logger = logging.getLogger(__name__)


# Caller-injected: returns settlement price in cents for a (contract_id, date)
# pair, or None if the historical fixture has no entry for that day.
HistoricalSettleFetcher = Callable[[str, date], int | None]


# ---------------------------------------------------------------------------
# MarkToMarket driver
# ---------------------------------------------------------------------------


@dataclass
class BacktestMtmDriver:
    """Drives MarkToMarketSettler from a historical settle-price fixture.

    The backtester calls ``step(today, positions)`` once per simulated
    business day. The driver delegates to the production settler — same
    P&L math, same idempotency, same MarkToMarketEvent emission.
    """

    settler: MarkToMarketSettler

    def step(
        self,
        today: date,
        positions: list[Position],
    ) -> list[MarkToMarketEvent]:
        """Run a single backtest-day's MTM settlement pass."""
        return self.settler.settle(positions, settlement_date=today)


# ---------------------------------------------------------------------------
# Margin enforcer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarginCallEvent:
    """Emitted by BacktestMarginEnforcer when portfolio margin breaches the
    kill-switch threshold during a backtest run.

    The backtester decides the response — abort the run, force-flatten,
    or scale all positions. The event carries enough state for any of
    those choices.
    """

    occurred_at: date
    utilization_pct: float
    threshold_pct: float
    free_margin_cents: int
    forced_reduce_candidates: list[str] = field(default_factory=list)


@dataclass
class BacktestMarginEnforcer:
    """Daily margin-utilization check during backtests.

    Triggers when ``MarginSnapshot.margin_utilization_pct`` exceeds
    ``MarginManager.config.kill_switch_utilization_pct`` (default 0.85).
    The enforcer does NOT modify positions itself — that's the
    backtester's responsibility. It returns ``None`` on no breach,
    a populated ``MarginCallEvent`` on breach.

    The forced-reduce candidate list is the contract ids sorted by
    margin contribution descending — closing the largest first
    minimizes the number of reduces needed to drop below threshold.
    """

    manager: MarginManager

    def step(
        self,
        today: date,
        positions: list[Position],
        equity_cents: int,
    ) -> MarginCallEvent | None:
        """Check daily margin; return event on breach, None otherwise."""
        snapshot: MarginSnapshot = self.manager.snapshot(positions, equity_cents)
        threshold = self.manager.config.kill_switch_utilization_pct
        if snapshot.margin_utilization_pct <= threshold:
            return None

        # Sort positions by per-contract margin descending so the
        # backtester knows which to flatten first.
        per_pos_sorted = sorted(
            snapshot.per_position.items(),
            key=lambda item: item[1].initial_margin_cents,
            reverse=True,
        )
        candidates = [contract_id for contract_id, _req in per_pos_sorted]

        logger.warning(
            "BacktestMarginEnforcer: margin call at %s (utilization=%.1f%% > %.1f%%); "
            "%d candidates for forced reduction",
            today,
            snapshot.margin_utilization_pct * 100,
            threshold * 100,
            len(candidates),
        )

        return MarginCallEvent(
            occurred_at=today,
            utilization_pct=snapshot.margin_utilization_pct,
            threshold_pct=threshold,
            free_margin_cents=snapshot.free_margin_cents,
            forced_reduce_candidates=candidates,
        )


# ---------------------------------------------------------------------------
# Roll driver
# ---------------------------------------------------------------------------


@dataclass
class BacktestRollDriver:
    """Drives the production RollScheduler per backtest day.

    Returns the list of RollSignals the scheduler produced. The backtester
    is responsible for converting each into paired close-near + open-far
    orders (the same conversion the LiveTrader does via PairedExecutor in
    Phase 2). Keeping the driver thin lets us reuse the production
    scheduler logic verbatim — same calendar rules, same window policies,
    same pair_id semantics.
    """

    scheduler: RollScheduler

    def step(
        self,
        today: date,
        positions: list[Position],
    ) -> list[RollSignal]:
        return self.scheduler.evaluate(positions, as_of=today)
