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
from sibyl.markets.base import Order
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

        # 6. Risk-check and submit
        approved: list[Signal] = []
        for signal in signals:
            if self._risk_manager is not None:
                result = self._risk_manager.check_signal(signal)
                if not result.approved:
                    logger.debug(
                        "Arb signal blocked by %s: %s",
                        result.layer, result.reason,
                    )
                    continue
                signal = result.signal  # May have reduced quantity

            approved.append(signal)

        if approved:
            orders = await self._executor.submit_signals(approved)
            self._signals_submitted += len(approved)
            logger.info(
                "Arb cycle: %d signals submitted → %d orders",
                len(approved), len(orders),
            )

        self._scan_count += 1

    async def _scan_kalshi(self):
        """Scan Kalshi, return None on failure."""
        try:
            return await self._kalshi_scanner.scan()
        except Exception:
            logger.warning("Kalshi scanner failed", exc_info=True)
            return None

    async def _scan_polymarket(self):
        """Scan Polymarket, return None on failure."""
        try:
            return await self._poly_scanner.scan()
        except Exception:
            logger.warning("Polymarket scanner failed", exc_info=True)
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
            loop.create_task(
                self._strategy.on_fill(signal.contract_id, side, price, quantity),
            )
        except RuntimeError:
            # No running loop — should not happen in production but safe
            logger.warning("No running event loop for arb fill callback")

    # ------------------------------------------------------------------
    # Stale pair management
    # ------------------------------------------------------------------

    async def _check_stale_pairs(self) -> None:
        """Abort stale partial pairs and alert if configured."""
        stale = self._strategy.get_stale_pairs()
        for pair in stale:
            self._strategy.abort_pair(pair.pair_id)

            if self._alert_manager is not None:
                from sibyl.monitoring.alert_manager import AlertLevel

                self._alert_manager.alert(
                    AlertLevel.WARNING,
                    "Arb pair timeout",
                    f"Pair {pair.pair_id[:8]} aborted — "
                    f"{pair.matched.canonical.match_key} "
                    f"(status={pair.status})",
                    metadata={"pair_id": pair.pair_id},
                )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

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
