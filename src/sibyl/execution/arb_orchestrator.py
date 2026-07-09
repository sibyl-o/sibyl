"""Arb orchestrator — scan + execute + monitor loop for cross-exchange arb.

Runs as a separate async task alongside LiveTrader. Periodically scans
both exchanges (Kalshi + Polymarket), feeds matched contracts to
:class:`CrossExchangeArbStrategy`, and routes resulting signals through
:class:`DualExchangeExecutor`.

The orchestrator does NOT touch LiveTrader internals. It receives the
same risk manager for signal gating and the same alert manager for
notifications.

Usage:
    orchestrator = ArbOrchestrator(config, strategy, executor, registry,
                                   kalshi_scanner, poly_scanner)
    await orchestrator.start()
    await orchestrator.run()   # or asyncio.gather(trader.run(), orch.run())
    await orchestrator.stop()
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sibyl.domains.crypto.contract_matcher import MatchedContract
from sibyl.domains.crypto.contract_registry import UnifiedContractEntry
from sibyl.execution.dual_executor import DualExchangeExecutor
from sibyl.markets.base import Order, Side
from sibyl.trading.signal import Signal

if TYPE_CHECKING:
    from sibyl.domains.crypto.contract_registry import UnifiedContractRegistry
    from sibyl.domains.crypto.market_scanner import CryptoMarketScanner
    from sibyl.domains.crypto.polymarket_scanner import PolymarketCryptoScanner
    from sibyl.monitoring.alert_manager import AlertManager
    from sibyl.risk.risk_manager import RiskManager
    from sibyl.trading.cross_exchange_arb import CrossExchangeArbStrategy

logger = logging.getLogger(__name__)


@dataclass
class ArbOrchestratorConfig:
    """Configuration for the arb orchestrator.

    Attributes:
        scan_interval_seconds: Time between scans.
        enable_unwind: Whether to abort stale partial pairs.
    """

    scan_interval_seconds: float = 15.0
    enable_unwind: bool = True


class ArbOrchestrator:
    """Cross-exchange arbitrage scan → execute → monitor loop.

    Periodically scans Kalshi and Polymarket for matched contracts,
    evaluates opportunities via :class:`CrossExchangeArbStrategy`, and
    submits approved signals through :class:`DualExchangeExecutor`.
    """

    def __init__(
        self,
        config: ArbOrchestratorConfig,
        strategy: CrossExchangeArbStrategy,
        executor: DualExchangeExecutor,
        registry: UnifiedContractRegistry,
        kalshi_scanner: CryptoMarketScanner,
        poly_scanner: PolymarketCryptoScanner,
        risk_manager: RiskManager | None = None,
        alert_manager: AlertManager | None = None,
    ) -> None:
        self._config = config
        self._strategy = strategy
        self._executor = executor
        self._registry = registry
        self._kalshi_scanner = kalshi_scanner
        self._poly_scanner = poly_scanner
        self._risk_manager = risk_manager
        self._alert_manager = alert_manager

        self._running = False
        self._scan_count = 0
        self._signals_submitted = 0

        # Exchange-down detection: pause arb scanning after N consecutive failures
        self._consecutive_failures: dict[str, int] = {"kalshi": 0, "polymarket": 0}
        self._max_consecutive_failures = 3

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Wire fill callbacks so fills reach the strategy."""
        self._executor.set_on_fill(self._on_fill_callback)
        self._running = True
        logger.info("ArbOrchestrator started (interval=%.1fs)", self._config.scan_interval_seconds)

    async def run(self) -> None:
        """Main loop: scan → check stale → sleep."""
        while self._running:
            try:
                await self._scan_cycle()
            except Exception:
                logger.exception("Error in arb scan cycle")

            if self._config.enable_unwind:
                try:
                    await self._check_stale_pairs()
                except Exception:
                    logger.exception("Error checking stale arb pairs")

            await asyncio.sleep(self._config.scan_interval_seconds)

    async def stop(self) -> None:
        """Cancel all open arb orders on both exchanges."""
        self._running = False
        cancelled = await self._executor.cancel_all()
        logger.info("ArbOrchestrator stopped, cancelled %d orders", cancelled)

    # ------------------------------------------------------------------
    # Scan cycle
    # ------------------------------------------------------------------

    async def _scan_cycle(self) -> None:
        """One iteration: scan both exchanges, find opportunities, submit."""
        # 1. Parallel scan
        kalshi_result, poly_result = await asyncio.gather(
            self._scan_kalshi(),
            self._scan_polymarket(),
        )

        # 2. Update registry
        if kalshi_result is not None:
            self._registry.update_from_kalshi(kalshi_result)
        if poly_result is not None:
            self._registry.update_from_polymarket(poly_result)

        # 3. Get matched contracts
        matched_entries = self._registry.get_matched()
        if not matched_entries:
            self._scan_count += 1
            return

        # 4. Convert to MatchedContract format
        matched_contracts = self._to_matched_contracts(matched_entries)
        if not matched_contracts:
            self._scan_count += 1
            return

        # 5. Run strategy
        signals = self._strategy.scan_opportunities(matched_contracts)
        if not signals:
            self._scan_count += 1
            return

        # 6. Risk-check arb pairs atomically (both legs or neither)
        approved: list[Signal] = []
        approved.extend(self._risk_check_pairs(signals))

        if approved:
            orders = await self._executor.submit_signals(approved)
            self._signals_submitted += len(approved)
            logger.info(
                "arb_cycle_submitted: %d signals → %d orders",
                len(approved),
                len(orders),
                extra={
                    "signals_submitted": len(approved),
                    "orders_created": len(orders),
                },
            )

        self._scan_count += 1

    async def _scan_kalshi(self):
        """Scan Kalshi, return None on failure. Tracks consecutive failures."""
        if self._consecutive_failures["kalshi"] >= self._max_consecutive_failures:
            return None  # Paused due to repeated failures
        try:
            result = await self._kalshi_scanner.scan()
            self._consecutive_failures["kalshi"] = 0
            return result
        except Exception:
            self._consecutive_failures["kalshi"] += 1
            logger.warning(
                "Kalshi scanner failed (%d/%d consecutive)",
                self._consecutive_failures["kalshi"],
                self._max_consecutive_failures,
                exc_info=True,
            )
            if self._consecutive_failures["kalshi"] >= self._max_consecutive_failures:
                max_f = self._max_consecutive_failures
                logger.error(
                    "Kalshi scanner paused — %d consecutive failures",
                    max_f,
                )
                if self._alert_manager is not None:
                    from sibyl.monitoring.alert_manager import AlertLevel

                    self._alert_manager.alert(
                        AlertLevel.CRITICAL,
                        "Exchange Down: Kalshi",
                        f"Kalshi scanner failed {max_f} times consecutively, arb scanning paused",
                    )
            return None

    async def _scan_polymarket(self):
        """Scan Polymarket, return None on failure. Tracks consecutive failures."""
        if self._consecutive_failures["polymarket"] >= self._max_consecutive_failures:
            return None  # Paused due to repeated failures
        try:
            result = await self._poly_scanner.scan()
            self._consecutive_failures["polymarket"] = 0
            return result
        except Exception:
            self._consecutive_failures["polymarket"] += 1
            logger.warning(
                "Polymarket scanner failed (%d/%d consecutive)",
                self._consecutive_failures["polymarket"],
                self._max_consecutive_failures,
                exc_info=True,
            )
            if self._consecutive_failures["polymarket"] >= self._max_consecutive_failures:
                max_f = self._max_consecutive_failures
                logger.error(
                    "Polymarket scanner paused — %d consecutive failures",
                    max_f,
                )
                if self._alert_manager is not None:
                    from sibyl.monitoring.alert_manager import AlertLevel

                    self._alert_manager.alert(
                        AlertLevel.CRITICAL,
                        "Exchange Down: Polymarket",
                        f"Polymarket scanner failed {max_f} times "
                        "consecutively, arb scanning paused",
                    )
            return None

    # ------------------------------------------------------------------
    # Fill routing
    # ------------------------------------------------------------------

    def _on_fill_callback(self, order: Order, signal: Signal) -> None:
        """Route fills to the strategy's on_fill for pair tracking.

        Uses asyncio.ensure_future because on_fill is async but callbacks
        are invoked synchronously by TradeExecutor._handle_result.
        """
        side = signal.side.value
        price = order.avg_fill_price_cents or order.price_cents
        quantity = order.filled_quantity

        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(
                self._strategy.on_fill(signal.contract_id, side, price, quantity),
            )
            # Track the task and log exceptions so fill errors are not silently lost
            task.add_done_callback(self._handle_fill_task_result)
        except RuntimeError:
            # No running loop — should not happen in production but safe
            logger.warning("No running event loop for arb fill callback")

    @staticmethod
    def _handle_fill_task_result(task: asyncio.Task) -> None:  # type: ignore[type-arg]
        """Log exceptions from arb fill callback tasks."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Arb fill callback failed: %s",
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    # ------------------------------------------------------------------
    # Atomic risk checking for arb pairs
    # ------------------------------------------------------------------

    def _risk_check_pairs(self, signals: list[Signal]) -> list[Signal]:
        """Risk-check arb signal pairs atomically: both legs or neither.

        Signals are grouped by ``arb_pair_id``. If any leg in a pair is
        blocked by the risk manager, the entire pair is rejected. This
        prevents split pairs where one leg is risk-blocked and the other
        goes through, creating unhedged directional exposure.

        Signals without an ``arb_pair_id`` are checked individually.
        """
        if self._risk_manager is None:
            return list(signals)

        # Group signals by arb_pair_id
        pair_groups: dict[str, list[Signal]] = {}
        solo_signals: list[Signal] = []

        for signal in signals:
            pair_id = signal.metadata.get("arb_pair_id")
            if pair_id:
                pair_groups.setdefault(pair_id, []).append(signal)
            else:
                solo_signals.append(signal)

        approved: list[Signal] = []

        # Check pairs atomically
        for pair_id, pair_signals in pair_groups.items():
            checked: list[Signal] = []
            all_approved = True

            for signal in pair_signals:
                result = self._risk_manager.check_signal(signal)
                if result.approved:
                    checked.append(result.signal)
                else:
                    all_approved = False
                    logger.warning(
                        "Arb pair %s rejected — %s blocked by %s: %s",
                        pair_id[:8],
                        signal.metadata.get("target_exchange", "?"),
                        result.layer,
                        result.reason,
                    )
                    break  # No point checking the rest

            if all_approved:
                approved.extend(checked)
            else:
                # Abort the pair in the strategy since it won't be submitted
                self._strategy.abort_pair(pair_id)
                logger.info(
                    "Arb pair %s aborted — risk manager blocked a leg",
                    pair_id[:8],
                )

        # Check solo signals individually
        for signal in solo_signals:
            result = self._risk_manager.check_signal(signal)
            if result.approved:
                approved.append(result.signal)
            else:
                logger.debug(
                    "Solo signal blocked by %s: %s",
                    result.layer,
                    result.reason,
                )

        return approved

    # ------------------------------------------------------------------
    # Stale pair management
    # ------------------------------------------------------------------

    async def _check_stale_pairs(self) -> None:
        """Abort stale pairs, cancel unfilled exchange orders, and unwind filled legs."""
        stale = self._strategy.get_stale_pairs()
        for pair in stale:
            aborted = self._strategy.abort_pair(pair.pair_id)
            if aborted is None:
                continue

            # Cancel unfilled legs on the exchange
            # After abort_pair(), unfilled legs have status "cancelled"
            # (set by the strategy). We need to send cancel to the exchange
            # for these legs that had resting orders.
            for leg in (aborted.kalshi_leg, aborted.polymarket_leg):
                if leg.status == "cancelled" and leg.order_id:
                    try:
                        await self._executor.cancel_all(contract_id=leg.contract_id)
                        logger.info(
                            "Cancelled resting order for %s leg %s (pair %s)",
                            leg.exchange,
                            leg.contract_id,
                            pair.pair_id[:8],
                        )
                    except Exception:
                        logger.exception(
                            "Failed to cancel %s order for pair %s",
                            leg.exchange,
                            pair.pair_id[:8],
                        )

            # Submit unwind signals for filled legs (exit directional exposure)
            if self._config.enable_unwind:
                await self._unwind_filled_legs(aborted)

            if self._alert_manager is not None:
                from sibyl.monitoring.alert_manager import AlertLevel

                self._alert_manager.alert(
                    AlertLevel.WARNING,
                    "Arb pair timeout",
                    f"Pair {pair.pair_id[:8]} aborted — "
                    f"{pair.matched.canonical.match_key} "
                    f"(kalshi={aborted.kalshi_leg.status}, "
                    f"poly={aborted.polymarket_leg.status})",
                    metadata={"pair_id": pair.pair_id},
                )

    async def _unwind_filled_legs(self, pair) -> None:
        """Submit exit signals for filled legs of an aborted arb pair.

        For each filled leg, submits a signal on the opposite side
        to flatten the directional exposure. Uses the fill price as a
        reference (the actual exit price depends on the order book).
        """
        for leg in (pair.kalshi_leg, pair.polymarket_leg):
            if leg.status != "filled":
                continue

            # Opposite side to exit the position
            exit_side = Side.NO if leg.side == Side.YES else Side.YES
            # Price the exit at 100 - fill_price (the complement)
            exit_price = 100 - leg.fill_price_cents

            exit_signal = Signal(
                contract_id=leg.contract_id,
                side=exit_side,
                quantity=leg.quantity,
                price_cents=exit_price,
                edge_cents=0,
                model_prob=0.0,
                confidence=1.0,
                strategy="cross_exchange_arb_unwind",
                domain="crypto",
                metadata={
                    "target_exchange": leg.exchange,
                    "unwind_pair_id": pair.pair_id,
                    "original_side": leg.side.value,
                    "original_fill_price": leg.fill_price_cents,
                },
            )

            try:
                unwind_order = await self._executor.submit_signal(exit_signal)
                if unwind_order is None:
                    # Circuit breaker skipped the unwind pre-submission (no-op).
                    # The leg is still open — surface it, don't claim success.
                    logger.warning(
                        "Unwind SKIPPED (circuit breaker open): %s %s %s (pair %s)",
                        leg.exchange,
                        exit_side.value,
                        leg.contract_id[:16],
                        pair.pair_id[:8],
                    )
                else:
                    logger.warning(
                        "Unwind submitted: %s %s %s@%d¢ (pair %s)",
                        leg.exchange,
                        exit_side.value,
                        leg.contract_id[:16],
                        exit_price,
                        pair.pair_id[:8],
                    )
            except Exception:
                logger.exception(
                    "Failed to unwind %s leg for pair %s",
                    leg.exchange,
                    pair.pair_id[:8],
                )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def reset_exchange_failures(self, exchange: str | None = None) -> None:
        """Reset consecutive failure counter for an exchange (or all)."""
        if exchange is None:
            self._consecutive_failures = {"kalshi": 0, "polymarket": 0}
        elif exchange in self._consecutive_failures:
            self._consecutive_failures[exchange] = 0
        logger.info("Exchange failure counters reset: %s", exchange or "all")

    def _to_matched_contracts(
        self,
        entries: list[UnifiedContractEntry],
    ) -> list[MatchedContract]:
        """Convert UnifiedContractEntry → MatchedContract for strategy.

        Skips entries missing data from either exchange.
        """
        result: list[MatchedContract] = []
        for entry in entries:
            kalshi_info = entry.exchanges.get("kalshi")
            poly_info = entry.exchanges.get("polymarket")

            if kalshi_info is None or poly_info is None:
                continue

            mc = MatchedContract(
                canonical=entry.canonical,
                kalshi_ticker=kalshi_info.contract_id,
                kalshi_yes_cents=kalshi_info.price_yes_cents,
                polymarket_token_id=poly_info.contract_id,
                polymarket_yes_cents=poly_info.price_yes_cents,
                price_diff_cents=kalshi_info.price_yes_cents - poly_info.price_yes_cents,
                kalshi_settlement_source=kalshi_info.settlement_source,
                polymarket_settlement_source=poly_info.settlement_source,
            )
            result.append(mc)

        return result

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    @property
    def stats(self) -> dict[str, Any]:
        """Merged stats: strategy summary + executor stats + scan count."""
        return {
            "scan_count": self._scan_count,
            "signals_submitted": self._signals_submitted,
            "strategy": self._strategy.summary(),
            "executor": self._executor.stats,
        }
