"""Cross-exchange arbitrage strategy for crypto binary contracts.

Detects price discrepancies between Kalshi and Polymarket for matched
contracts. When the combined cost of buying cheap on one exchange and
the complement on the other is less than 100¢, profit is locked in.

The fundamental arbitrage on binary contracts:
    Buy YES on exchange A at price_A, buy NO on exchange B at (100 - price_B).
    Total outlay = price_A + (100 - price_B). One side always pays 100¢.
    Profit = 100 - total_outlay = price_B - price_A (if B is more expensive).

This simplifies to: raw_edge = abs(kalshi_yes - poly_yes).
After deducting per-side costs on both exchanges, if net_edge >= min_edge_cents,
an arbitrage opportunity exists.

Usage:
    from sibyl.trading.cross_exchange_arb import (
        CrossExchangeArbStrategy, CrossExchangeArbConfig,
    )

    strategy = CrossExchangeArbStrategy(CrossExchangeArbConfig())
    signals = strategy.scan_opportunities(matched_contracts)
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sibyl.domains.crypto.contract_matcher import MatchedContract
from sibyl.execution.trade_executor import KALSHI_COSTS, POLYMARKET_COSTS, CostModel
from sibyl.markets.base import MarketData, OrderBook, Position, Side
from sibyl.trading.signal import Signal
from sibyl.trading.strategy import StrategyConfig, TradingStrategy

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class ArbLeg:
    """One leg of an arbitrage pair.

    Attributes:
        leg_id: Unique identifier for this leg.
        pair_id: Links both legs of the arbitrage together.
        exchange: Target exchange ("kalshi" or "polymarket").
        contract_id: Exchange-specific contract/token identifier.
        side: YES or NO.
        price_cents: Expected execution price (1-99).
        quantity: Number of contracts.
        status: Lifecycle: pending → submitted → filled → cancelled.
        order_id: Assigned after order submission.
        fill_price_cents: Actual fill price (0 until filled).
        created_at: Timestamp of leg creation.
    """

    leg_id: str
    pair_id: str
    exchange: str
    contract_id: str
    side: Side
    price_cents: int
    quantity: int
    status: str = "pending"
    order_id: str = ""
    fill_price_cents: int = 0
    filled_quantity: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass
class ArbPair:
    """A matched arb opportunity across two exchanges.

    Both legs must fill for the arbitrage to be complete. If only one leg
    fills within the unhedged_timeout, the other should be cancelled and
    the filled leg unwound.

    Attributes:
        pair_id: Unique identifier linking both legs.
        matched: The underlying matched contract data.
        kalshi_leg: The Kalshi side of the arbitrage.
        polymarket_leg: The Polymarket side of the arbitrage.
        expected_profit_cents: Per-contract profit before costs.
        status: Lifecycle: pending → partial → filled → aborted.
    """

    pair_id: str
    matched: MatchedContract
    kalshi_leg: ArbLeg
    polymarket_leg: ArbLeg
    expected_profit_cents: int
    status: str = "pending"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class CrossExchangeArbConfig(StrategyConfig):
    """Configuration for cross-exchange arbitrage.

    Attributes:
        min_edge_cents: Minimum net edge (after costs) to trigger arb.
        max_contracts_per_leg: Maximum contracts per leg of the arb.
        cooldown_seconds: Minimum seconds between scans.
        max_open_pairs: Maximum concurrent arb pairs.
        unhedged_timeout_seconds: Cancel unfilled leg after this long.
        basis_risk_haircut_cents: Edge reduction when settlement sources differ.
        kalshi_cost: Cost model for Kalshi side.
        polymarket_cost: Cost model for Polymarket side.
    """

    min_edge_cents: int = 5
    max_contracts_per_leg: int = 50
    cooldown_seconds: int = 10
    max_open_pairs: int = 20
    unhedged_timeout_seconds: float = 60.0
    basis_risk_haircut_cents: int = 2
    kalshi_cost: CostModel = field(default_factory=lambda: KALSHI_COSTS)
    polymarket_cost: CostModel = field(default_factory=lambda: POLYMARKET_COSTS)


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------


class CrossExchangeArbStrategy(TradingStrategy):
    """Cross-exchange crypto arbitrage.

    Scans matched contracts for price discrepancies, emitting paired signals
    when the net edge exceeds costs on both exchanges.

    This strategy does NOT use the standard on_market_data() flow. Instead,
    call scan_opportunities() with a list of MatchedContract objects from
    the UnifiedContractRegistry. Signals are tagged with arb metadata so
    the executor can route them to the correct exchange.

    Lifecycle:
        1. scan_opportunities() emits paired signals
        2. Executor submits to both exchanges
        3. on_fill() tracks leg completion
        4. When both legs fill, profit is locked in
    """

    def __init__(self, config: CrossExchangeArbConfig | None = None):
        cfg = config or CrossExchangeArbConfig()
        super().__init__(cfg)
        self._config: CrossExchangeArbConfig = cfg
        self._active_pairs: dict[str, ArbPair] = {}
        self._completed_arbs: int = 0
        self._total_profit_cents: int = 0
        self._last_scan_at: datetime | None = None

    @property
    def name(self) -> str:
        return "cross_exchange_arb"

    # ------------------------------------------------------------------
    # ABC compliance — this strategy uses scan_opportunities() instead
    # ------------------------------------------------------------------

    async def on_market_data(
        self,
        contract_id: str,
        market_data: MarketData,
        orderbook: OrderBook | None = None,
        positions: list[Position] | None = None,
    ) -> list[Signal]:
        """Not used — arb scanning is driven by scan_opportunities().

        Returns empty list for ABC compatibility.
        """
        return []

    # ------------------------------------------------------------------
    # Core scanning logic
    # ------------------------------------------------------------------

    def scan_opportunities(
        self,
        matched_contracts: list[MatchedContract],
    ) -> list[Signal]:
        """Scan matched contracts for cross-exchange arbitrage opportunities.

        For each matched contract, computes the net edge after deducting
        per-side costs on both exchanges. If net_edge >= min_edge_cents
        and capacity constraints are met, emits a pair of signals.

        Args:
            matched_contracts: Contracts matched across Kalshi and Polymarket
                via ContractMatcher / UnifiedContractRegistry.

        Returns:
            List of Signal objects (always in pairs — one per exchange).
        """
        now = datetime.now(UTC)

        # Check cooldown
        if self._last_scan_at is not None:
            elapsed = (now - self._last_scan_at).total_seconds()
            if elapsed < self._config.cooldown_seconds:
                logger.debug(
                    "Arb scan cooldown: %.1fs remaining",
                    self._config.cooldown_seconds - elapsed,
                )
                return []

        # Check capacity
        active_count = sum(
            1 for p in self._active_pairs.values() if p.status in ("pending", "partial")
        )
        if active_count >= self._config.max_open_pairs:
            logger.debug(
                "Arb capacity full: %d/%d open pairs",
                active_count,
                self._config.max_open_pairs,
            )
            # Don't update _last_scan_at — capacity block is not a real
            # scan, so the cooldown timer should not reset.  This allows
            # an immediate re-scan once capacity frees up.
            return []

        signals: list[Signal] = []
        remaining_capacity = self._config.max_open_pairs - active_count

        for matched in matched_contracts:
            if remaining_capacity <= 0:
                break

            pair_signals = self._evaluate_match(matched)
            if pair_signals:
                signals.extend(pair_signals)
                remaining_capacity -= 1

        self._last_scan_at = now

        if signals:
            logger.info(
                "Arb scan: %d opportunities from %d matched contracts",
                len(signals) // 2,
                len(matched_contracts),
            )

        return signals

    def _evaluate_match(self, matched: MatchedContract) -> list[Signal]:
        """Evaluate a single matched contract for arbitrage.

        Returns a pair of signals if an opportunity exists, empty list otherwise.

        The arbitrage logic:
            raw_edge = abs(kalshi_yes - poly_yes)
            net_edge = raw_edge - kalshi_cost - poly_cost
            If net_edge >= min_edge_cents → buy YES on cheap exchange, NO on expensive.
        """
        kalshi_yes = matched.kalshi_yes_cents
        poly_yes = matched.polymarket_yes_cents

        raw_edge = abs(kalshi_yes - poly_yes)
        if raw_edge == 0:
            return []

        # Determine which exchange is cheaper for YES
        kalshi_is_cheap = kalshi_yes < poly_yes

        if kalshi_is_cheap:
            # Buy YES on Kalshi (cheap), buy NO on Polymarket (expensive)
            kalshi_buy_price = kalshi_yes
            poly_buy_price = 100 - poly_yes  # NO price on Polymarket
            kalshi_side = Side.YES
            poly_side = Side.NO
        else:
            # Buy YES on Polymarket (cheap), buy NO on Kalshi (expensive)
            poly_buy_price = poly_yes
            kalshi_buy_price = 100 - kalshi_yes  # NO price on Kalshi
            kalshi_side = Side.NO
            poly_side = Side.YES

        # Compute costs per side
        kalshi_cost = self._config.kalshi_cost.per_side_cost_cents(kalshi_buy_price)
        poly_cost = self._config.polymarket_cost.per_side_cost_cents(poly_buy_price)

        net_edge = raw_edge - kalshi_cost - poly_cost

        # Apply basis risk haircut when settlement sources differ
        if matched.settlement_sources_differ:
            net_edge -= self._config.basis_risk_haircut_cents
            logger.debug(
                "Basis risk haircut: -%d¢ for %s (Kalshi=%s, Poly=%s)",
                self._config.basis_risk_haircut_cents,
                matched.canonical.match_key,
                matched.kalshi_settlement_source,
                matched.polymarket_settlement_source,
            )

        if net_edge < self._config.min_edge_cents:
            return []

        # Skip if we already have an active pair for this contract
        canonical_key = matched.canonical.match_key
        for pair in self._active_pairs.values():
            if pair.matched.canonical.match_key == canonical_key and pair.status in (
                "pending",
                "partial",
            ):
                return []

        # Build the arb pair
        pair_id = str(uuid.uuid4())
        quantity = self._config.max_contracts_per_leg

        kalshi_leg = ArbLeg(
            leg_id=str(uuid.uuid4()),
            pair_id=pair_id,
            exchange="kalshi",
            contract_id=matched.kalshi_ticker,
            side=kalshi_side,
            price_cents=kalshi_buy_price,
            quantity=quantity,
        )

        poly_leg = ArbLeg(
            leg_id=str(uuid.uuid4()),
            pair_id=pair_id,
            exchange="polymarket",
            contract_id=matched.polymarket_token_id,
            side=poly_side,
            price_cents=poly_buy_price,
            quantity=quantity,
        )

        arb_pair = ArbPair(
            pair_id=pair_id,
            matched=matched,
            kalshi_leg=kalshi_leg,
            polymarket_leg=poly_leg,
            expected_profit_cents=net_edge,
            status="pending",
        )
        self._active_pairs[pair_id] = arb_pair

        # Build signals
        base_metadata: dict[str, Any] = {
            "arb_pair_id": pair_id,
            "execution_style": "arb",
            "raw_edge_cents": raw_edge,
            "net_edge_cents": net_edge,
            "canonical_key": canonical_key,
        }

        kalshi_signal = Signal(
            contract_id=matched.kalshi_ticker,
            side=kalshi_side,
            quantity=quantity,
            price_cents=kalshi_buy_price,
            edge_cents=net_edge,
            model_prob=0.0,  # Not model-driven
            confidence=1.0,  # Arbitrage = certain if both legs fill
            strategy=self.name,
            domain="crypto",
            metadata={
                **base_metadata,
                "target_exchange": "kalshi",
                "leg_id": kalshi_leg.leg_id,
            },
        )

        poly_signal = Signal(
            contract_id=matched.polymarket_token_id,
            side=poly_side,
            quantity=quantity,
            price_cents=poly_buy_price,
            edge_cents=net_edge,
            model_prob=0.0,
            confidence=1.0,
            strategy=self.name,
            domain="crypto",
            metadata={
                **base_metadata,
                "target_exchange": "polymarket",
                "leg_id": poly_leg.leg_id,
            },
        )

        logger.info(
            "Arb opportunity: %s — %s %s@%d¢ (Kalshi) + %s %s@%d¢ (Poly) — raw=%d¢ net=%d¢ qty=%d",
            canonical_key,
            kalshi_side.value,
            matched.kalshi_ticker,
            kalshi_buy_price,
            poly_side.value,
            matched.polymarket_token_id[:16],
            poly_buy_price,
            raw_edge,
            net_edge,
            quantity,
        )

        return [kalshi_signal, poly_signal]

    # ------------------------------------------------------------------
    # Fill tracking
    # ------------------------------------------------------------------

    async def on_fill(
        self,
        contract_id: str,
        side: str,
        price_cents: int,
        quantity: int,
    ) -> None:
        """Track fills to detect completed arb pairs.

        When both legs of an arb pair are filled, profit is locked in
        (one side will pay 100¢ at settlement, covering both legs).

        Args:
            contract_id: Filled contract ID (Kalshi ticker or Poly token).
            side: "yes" or "no".
            price_cents: Actual fill price.
            quantity: Number of contracts filled.
        """
        for pair in self._active_pairs.values():
            if pair.status in ("filled", "aborted"):
                continue

            # Check Kalshi leg
            if (
                pair.kalshi_leg.contract_id == contract_id
                and pair.kalshi_leg.side.value == side
                and pair.kalshi_leg.status != "filled"
            ):
                # Trading C1: Track actual fill qty, not just status
                pair.kalshi_leg.filled_quantity = (
                    getattr(pair.kalshi_leg, "filled_quantity", 0) + quantity
                )
                if pair.kalshi_leg.filled_quantity >= pair.kalshi_leg.quantity:
                    pair.kalshi_leg.status = "filled"
                else:
                    pair.kalshi_leg.status = "partial"
                pair.kalshi_leg.fill_price_cents = price_cents
                if pair.status == "pending":
                    pair.status = "partial"
                logger.info(
                    "Arb leg filled: Kalshi %s %s@%d¢ (pair %s)",
                    side,
                    contract_id,
                    price_cents,
                    pair.pair_id[:8],
                )

            # Check Polymarket leg
            if (
                pair.polymarket_leg.contract_id == contract_id
                and pair.polymarket_leg.side.value == side
                and pair.polymarket_leg.status != "filled"
            ):
                pair.polymarket_leg.status = "filled"
                pair.polymarket_leg.fill_price_cents = price_cents
                if pair.status == "pending":
                    pair.status = "partial"
                logger.info(
                    "Arb leg filled: Polymarket %s %s@%d¢ (pair %s)",
                    side,
                    contract_id[:16],
                    price_cents,
                    pair.pair_id[:8],
                )

            # Check if both legs are now filled
            if pair.kalshi_leg.status == "filled" and pair.polymarket_leg.status == "filled":
                actual_profit = (
                    100 - pair.kalshi_leg.fill_price_cents - pair.polymarket_leg.fill_price_cents
                )
                fill_qty = min(
                    pair.kalshi_leg.quantity,
                    pair.polymarket_leg.quantity,
                )
                self._completed_arbs += 1
                self._total_profit_cents += actual_profit * fill_qty
                pair.status = "filled"
                logger.info(
                    "Arb pair COMPLETE: %s — profit=%d¢/contract × %d = %d¢ total (expected=%d¢)",
                    pair.matched.canonical.match_key,
                    actual_profit,
                    fill_qty,
                    actual_profit * fill_qty,
                    pair.expected_profit_cents,
                )

    # ------------------------------------------------------------------
    # Pair management
    # ------------------------------------------------------------------

    def abort_pair(self, pair_id: str) -> ArbPair | None:
        """Abort an arb pair (e.g., timeout on unhedged leg).

        Only cancels unfilled legs — filled legs keep their status so the
        orchestrator can generate unwind signals.

        Returns the aborted pair (for the orchestrator to act on), or None.
        """
        pair = self._active_pairs.get(pair_id)
        if pair is None or pair.status in ("filled", "aborted"):
            return None

        pair.status = "aborted"
        # Only cancel unfilled legs; preserve filled status for unwind
        if pair.kalshi_leg.status != "filled":
            pair.kalshi_leg.status = "cancelled"
        if pair.polymarket_leg.status != "filled":
            pair.polymarket_leg.status = "cancelled"

        logger.warning(
            "Arb pair ABORTED: %s (%s) — kalshi=%s polymarket=%s",
            pair_id[:8],
            pair.matched.canonical.match_key,
            pair.kalshi_leg.status,
            pair.polymarket_leg.status,
        )
        return pair

    def get_stale_pairs(self) -> list[ArbPair]:
        """Find pairs that have exceeded the unhedged timeout.

        Checks both "partial" (one leg filled) and "pending" (neither leg
        filled but submission timed out) pairs. These should be unwound:
        cancel unfilled legs and exit filled legs at market.
        """
        now = datetime.now(UTC)
        timeout = self._config.unhedged_timeout_seconds
        stale: list[ArbPair] = []

        for pair in self._active_pairs.values():
            if pair.status not in ("partial", "pending"):
                continue

            # Check age of the oldest leg
            oldest = min(
                pair.kalshi_leg.created_at,
                pair.polymarket_leg.created_at,
            )
            if (now - oldest).total_seconds() > timeout:
                stale.append(pair)

        return stale

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    _TERMINAL_STATUSES = frozenset({"filled", "aborted"})
    _MAX_TRACKED_PAIRS = 500

    def cleanup_settled_pairs(self, max_age_seconds: float = 3600.0) -> int:
        """Remove terminal (filled/aborted) pairs older than *max_age_seconds*.

        Prevents unbounded growth of ``_active_pairs``.  Called
        automatically from ``summary()`` and can be invoked explicitly
        by the orchestrator after settlement events.

        Returns the number of pairs removed.
        """
        now = datetime.now(UTC)
        to_remove: list[str] = []
        for pair_id, pair in self._active_pairs.items():
            if pair.status not in self._TERMINAL_STATUSES:
                continue
            oldest = min(pair.kalshi_leg.created_at, pair.polymarket_leg.created_at)
            age = (now - oldest).total_seconds()
            if age > max_age_seconds:
                to_remove.append(pair_id)

        # Also evict if we're over the hard cap, oldest-first
        if len(self._active_pairs) > self._MAX_TRACKED_PAIRS:
            terminal = [
                (pid, min(p.kalshi_leg.created_at, p.polymarket_leg.created_at))
                for pid, p in self._active_pairs.items()
                if p.status in self._TERMINAL_STATUSES and pid not in to_remove
            ]
            terminal.sort(key=lambda x: x[1])
            excess = len(self._active_pairs) - self._MAX_TRACKED_PAIRS
            to_remove.extend(pid for pid, _ in terminal[:excess])

        for pid in to_remove:
            del self._active_pairs[pid]

        if to_remove:
            logger.info("Cleaned up %d settled/aborted arb pairs", len(to_remove))
        return len(to_remove)

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    def summary(self) -> dict[str, Any]:
        """Strategy performance summary.

        Returns:
            Dict with completed arbs, profit, active/partial/cancelled counts.
        """
        # Housekeeping: prune stale terminal pairs on each summary call
        self.cleanup_settled_pairs()

        active = sum(1 for p in self._active_pairs.values() if p.status == "pending")
        partial = sum(1 for p in self._active_pairs.values() if p.status == "partial")
        cancelled = sum(1 for p in self._active_pairs.values() if p.status == "aborted")
        filled = sum(1 for p in self._active_pairs.values() if p.status == "filled")

        return {
            "completed_arbs": self._completed_arbs,
            "total_profit_cents": self._total_profit_cents,
            "active_pairs": active,
            "partial_fills": partial,
            "cancelled_pairs": cancelled,
            "filled_pairs": filled,
            "total_pairs_tracked": len(self._active_pairs),
        }
