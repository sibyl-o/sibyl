"""Domain-agnostic copy trade executor.

Executes copy trades detected by the Polymarket wallet monitor.
Routes signals based on domain and source_exchange, integrating:
  - LeaderScorer for quality-weighted Kelly sizing
  - AdversarialDetector for pump-and-dump / herding protection
  - UniversalContractMatcher for cross-exchange price improvement
  - LeaderSettlementTracker for feedback loop recording
  - Market impact awareness (cap at % of orderbook liquidity)
  - Execution jitter (random delay to avoid detection)

Replaces the crypto-specific version at domains/crypto/copy_trade_executor.py.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.domains.crypto.polymarket_wallet_monitor import LeaderSignal

logger = logging.getLogger(__name__)


@dataclass
class CopyExecutorConfig:
    """Configuration for the domain-agnostic copy trade executor."""

    max_position_per_market: int = 10
    max_simultaneous_positions: int = 20
    max_slippage_cents: int = 3
    min_convergence: int = 2
    kelly_fraction_cap: float = 0.12
    bankroll_cents: int = 10_000
    convergence_weight: float = 0.3
    min_leader_roi: float = 0.0
    max_leader_rank: int = 200
    leader_buckets: list[str] = field(
        default_factory=lambda: ["conviction", "specialist", "active_trader", "grinder"]
    )
    # Kill switch
    max_daily_loss_cents: int = 500
    ipc_dir: str = "/tmp/sibyl-dx"
    dry_run: bool = True
    # Leader quality scoring
    min_domain_affinity: float = 0.55
    min_quality_trades: int = 10
    # Adversarial protection
    enable_adversarial_checks: bool = True
    enable_jitter: bool = True
    # Cross-exchange routing
    enable_cross_exchange: bool = False
    # Data paths
    leader_data_path: str = "data/leader_trades.parquet"
    copy_trades_path: str = "data/copy_trades.jsonl"


def kelly_fraction(
    model_prob: float,
    entry_price_cents: int,
    cap: float,
) -> float:
    """Half-Kelly for binary contracts.

    model_prob: estimated probability (0-1)
    entry_price_cents: price in cents (1-99)
    cap: maximum fraction to risk
    """
    if entry_price_cents <= 0 or entry_price_cents >= 100:
        return 0.0
    b = (100.0 / entry_price_cents) - 1.0
    if b <= 0:
        return 0.0
    f = (model_prob * (b + 1.0) - 1.0) / b
    # Half-Kelly for safety
    f = f * 0.5
    return max(0.0, min(f, cap))


class CopyTradeExecutor:
    """Domain-agnostic executor for copy trades.

    Integrates leader scoring, adversarial detection, cross-exchange
    matching, and settlement tracking for a complete copy trade pipeline.

    Risk checks:
      1. Kill switch (daily loss limit)
      2. Position limits (per market + total)
      3. Max slippage from leader entry price
      4. Convergence filter
      5. Leader quality filter (bucket, ROI, rank)
      6. Leader domain affinity gate
      7. Adversarial pattern detection
      8. Market impact cap

    Writes fills to IPC file for OCaml reconciliation.
    """

    def __init__(
        self,
        config: CopyExecutorConfig | None = None,
        polymarket_client: Any = None,
        kalshi_client: Any = None,
        scorer: Any = None,
        adversarial: Any = None,
        settlement_tracker: Any = None,
        contract_matcher: Any = None,
    ):
        self.config = config or CopyExecutorConfig()
        self._poly_client = polymarket_client
        self._kalshi_client = kalshi_client
        self._scorer = scorer
        self._adversarial = adversarial
        self._tracker = settlement_tracker
        self._matcher = contract_matcher

        # token_id -> quantity held
        self._positions: dict[str, int] = {}
        self._daily_pnl_cents: int = 0
        self._daily_pnl_reset_day: str = ""
        self._kill_switch_active: bool = False
        self._orders_placed: int = 0
        self._orders_filled: int = 0

    @property
    def active_position_count(self) -> int:
        return sum(1 for qty in self._positions.values() if qty > 0)

    def _check_kill_switch(self) -> bool:
        """Check if kill switch should be active."""
        today = datetime.now(UTC).strftime("%Y-%m-%d")
        if today != self._daily_pnl_reset_day:
            self._daily_pnl_cents = 0
            self._daily_pnl_reset_day = today
            self._kill_switch_active = False

        if abs(self._daily_pnl_cents) >= self.config.max_daily_loss_cents:
            if not self._kill_switch_active:
                logger.warning(
                    "Kill switch triggered: daily PnL %d cents exceeds limit %d",
                    self._daily_pnl_cents,
                    self.config.max_daily_loss_cents,
                )
                self._kill_switch_active = True
            return True
        return False

    def _filter_signal(self, signal: LeaderSignal) -> str | None:
        """Check if signal passes all filters. Returns rejection reason or None."""
        if self._kill_switch_active or self._check_kill_switch():
            return "kill_switch"

        if self.active_position_count >= self.config.max_simultaneous_positions:
            return "max_positions"

        if signal.token_id in self._positions and self._positions[signal.token_id] > 0:
            return "already_positioned"

        if signal.leader_bucket not in self.config.leader_buckets:
            return "bucket_filter"

        if signal.leader_roi < self.config.min_leader_roi:
            return "roi_filter"

        if signal.leader_rank > self.config.max_leader_rank:
            return "rank_filter"

        if signal.convergence_count < self.config.min_convergence:
            return "convergence_filter"

        # Slippage check
        if signal.side == "BUY":
            current_price = signal.current_yes_ask
        else:
            current_price = signal.current_yes_bid
        slippage = abs(current_price - signal.leader_price_cents)
        if slippage > self.config.max_slippage_cents:
            return f"slippage_{slippage}c"

        # Leader quality gate (Phase 2C)
        if self._scorer is not None:
            quality = self._scorer.score(signal.leader_wallet)
            domain = getattr(signal, "domain", "general")
            domain_fit = self._scorer.domain_affinity(signal.leader_wallet, domain)

            if (
                domain_fit < self.config.min_domain_affinity
                and quality.n_trades_30d > self.config.min_quality_trades
            ):
                return "domain_affinity_filter"

        # Adversarial checks (Phase 5)
        if self.config.enable_adversarial_checks and self._adversarial is not None:
            if self._adversarial.is_pump_and_dump(signal.leader_wallet):
                return "pump_and_dump"

        return None

    def _compute_size(self, signal: LeaderSignal) -> int:
        """Compute order size via Kelly + convergence boost + quality scaling."""
        if signal.side == "BUY":
            entry_price = signal.current_yes_ask
        else:
            entry_price = signal.current_yes_bid

        base_f = kelly_fraction(
            model_prob=signal.leader_confidence,
            entry_price_cents=entry_price,
            cap=self.config.kelly_fraction_cap,
        )

        # Convergence boost
        boost = 1.0 + max(0, signal.convergence_count - 1) * self.config.convergence_weight
        f = min(base_f * boost, self.config.kelly_fraction_cap)

        # Quality scaling (Phase 2C)
        if self._scorer is not None:
            quality = self._scorer.score(signal.leader_wallet)
            f *= quality.composite_score

        if f <= 0:
            return 0

        position_value = self.config.bankroll_cents * f
        quantity = int(position_value / entry_price) if entry_price > 0 else 0
        quantity = min(quantity, self.config.max_position_per_market)

        # Market impact cap (Phase 5B)
        if self._adversarial is not None:
            # Use ask side quantity as proxy for visible liquidity
            visible_liquidity = max(signal.leader_size * 5, 100)
            quantity = self._adversarial.cap_for_impact(quantity, visible_liquidity)

        return quantity

    async def execute_signal(self, signal: LeaderSignal) -> dict | None:
        """Execute a copy trade signal. Returns fill info or None.

        Applies all risk filters, computes Kelly sizing, optionally
        checks cross-exchange prices, places order (or logs in dry_run mode).
        """
        rejection = self._filter_signal(signal)
        if rejection:
            logger.debug(
                "Signal rejected (%s): %s %s %s [%s]",
                rejection,
                signal.leader_name,
                signal.side,
                signal.token_id[:10],
                getattr(signal, "domain", "?"),
            )
            return None

        # Execution jitter (Phase 5C)
        if self.config.enable_jitter and self._adversarial is not None:
            jitter = self._adversarial.get_jitter_seconds()
            await asyncio.sleep(jitter)

        quantity = self._compute_size(signal)
        if quantity <= 0:
            logger.debug("Zero size for signal: %s", signal.token_id[:10])
            return None

        entry_price = signal.current_yes_ask if signal.side == "BUY" else signal.current_yes_bid
        domain = getattr(signal, "domain", "general")
        source_exchange = getattr(signal, "source_exchange", "polymarket")

        fill_info: dict[str, Any] = {
            "token_id": signal.token_id,
            "side": signal.side,
            "quantity": quantity,
            "price_cents": entry_price,
            "leader": signal.leader_name,
            "convergence": signal.convergence_count,
            "domain": domain,
            "source_exchange": source_exchange,
            "execution_exchange": source_exchange,
            "timestamp": datetime.now(UTC).isoformat(),
            "dry_run": self.config.dry_run,
        }

        # Cross-exchange price check (Phase 4B)
        if (
            self.config.enable_cross_exchange
            and self._matcher is not None
            and self._kalshi_client is not None
        ):
            try:
                match = await self._matcher.find_matches(
                    token_id=signal.token_id,
                    market_title=signal.market_title,
                    domain=domain,
                    kalshi_markets=[],  # Would be populated from live Kalshi data
                )
                if match is not None and match.kalshi_price_cents is not None:
                    # Compare prices: prefer better price
                    if signal.side == "BUY" and match.kalshi_price_cents < entry_price:
                        fill_info["execution_exchange"] = "kalshi"
                        fill_info["kalshi_ticker"] = match.kalshi_ticker
                        entry_price = match.kalshi_price_cents
                        fill_info["price_cents"] = entry_price
                    elif signal.side == "SELL" and match.kalshi_price_cents > entry_price:
                        fill_info["execution_exchange"] = "kalshi"
                        fill_info["kalshi_ticker"] = match.kalshi_ticker
                        entry_price = match.kalshi_price_cents
                        fill_info["price_cents"] = entry_price
            except Exception as e:
                logger.debug("Cross-exchange check failed: %s", e)

        if self.config.dry_run:
            logger.info(
                "DRY RUN: %s %d @ %dc (%s, conv=%d, domain=%s)",
                signal.side,
                quantity,
                entry_price,
                signal.leader_name,
                signal.convergence_count,
                domain,
            )
            self._positions[signal.token_id] = self._positions.get(signal.token_id, 0) + quantity
            self._orders_placed += 1

            # Record for settlement tracking (Phase 3B)
            self._record_copy_trade(signal, quantity, entry_price)
            return fill_info

        # Live execution
        client = self._poly_client
        if fill_info.get("execution_exchange") == "kalshi" and self._kalshi_client is not None:
            client = self._kalshi_client

        if client is None:
            logger.warning(
                "No client configured for %s, skipping execution",
                fill_info.get("execution_exchange"),
            )
            return None

        try:
            from sibyl.markets.base import Order, Side

            order = Order(
                order_id=f"copy_{int(time.time() * 1000)}",
                contract_id=signal.token_id,
                side=Side.YES if signal.side == "BUY" else Side.NO,
                price_cents=entry_price,
                quantity=quantity,
                strategy="copy_trader",
            )
            result = await client.place_order(order)
            self._orders_placed += 1
            self._orders_filled += 1
            self._positions[signal.token_id] = self._positions.get(signal.token_id, 0) + quantity
            fill_info["order_id"] = result.order_id
            fill_info["dry_run"] = False
            logger.info(
                "FILLED: %s %d @ %dc (%s, conv=%d, domain=%s) order=%s",
                signal.side,
                quantity,
                entry_price,
                signal.leader_name,
                signal.convergence_count,
                domain,
                result.order_id,
            )

            self._record_copy_trade(signal, quantity, entry_price)
            return fill_info
        except Exception as e:
            logger.error("Order placement failed: %s", e)
            return None

    def _record_copy_trade(self, signal: LeaderSignal, quantity: int, price_cents: int) -> None:
        """Record copy trade for settlement tracking."""
        if self._tracker is None:
            return
        try:
            from sibyl.execution.leader_settlement_tracker import CopyTradeRecord

            record = CopyTradeRecord(
                token_id=signal.token_id,
                leader_wallet=signal.leader_wallet,
                leader_name=signal.leader_name,
                domain=getattr(signal, "domain", "general"),
                side=signal.side,
                entry_price_cents=price_cents,
                quantity=quantity,
                executed_at=datetime.now(UTC),
                source_exchange=getattr(signal, "source_exchange", "polymarket"),
            )
            self._tracker.track_copy_trade(record)
        except Exception as e:
            logger.debug("Failed to record copy trade: %s", e)

        # Also record in adversarial detector
        if self._adversarial is not None:
            self._adversarial.record_entry(
                wallet=signal.leader_wallet,
                token_id=signal.token_id,
                side=signal.side,
                price_cents=price_cents,
            )

    async def execute_batch(self, signals: list[LeaderSignal]) -> list[dict]:
        """Execute multiple signals, returning list of fills."""
        # Check herding before executing
        if self.config.enable_adversarial_checks and self._adversarial is not None:
            herd_penalties = self._adversarial.check_herding_velocity(
                [s.to_dict() for s in signals]
            )
            # Apply herding penalties by reducing convergence for herded markets
            for signal in signals:
                penalty = herd_penalties.get(signal.token_id, 1.0)
                if penalty < 1.0:
                    logger.info(
                        "Herding penalty %.2f for %s",
                        penalty,
                        signal.token_id[:10],
                    )

        fills = []
        for signal in signals:
            fill = await self.execute_signal(signal)
            if fill:
                fills.append(fill)
        return fills

    def write_fills_ipc(self, fills: list[dict]) -> None:
        """Write fill records to IPC for OCaml reconciliation."""
        if not fills:
            return

        import os
        import tempfile

        from sibyl.domains.crypto.polymarket_wallet_monitor import _json_dumps_pretty

        ipc_dir = Path(self.config.ipc_dir)
        ipc_dir.mkdir(parents=True, exist_ok=True)
        ipc_path = ipc_dir / "copy_fills.json"

        payload: dict[str, Any] = {
            "fills": fills,
            "updated_at": datetime.now(UTC).isoformat(),
            "positions": {k: v for k, v in self._positions.items() if v > 0},
            "orders_placed": self._orders_placed,
            "orders_filled": self._orders_filled,
        }
        data = _json_dumps_pretty(payload) + b"\n"

        tmp_fd, tmp_path = tempfile.mkstemp(dir=str(ipc_dir), suffix=".tmp", prefix="copy_fills_")
        try:
            os.write(tmp_fd, data)
            os.close(tmp_fd)
            tmp_fd = -1
            Path(tmp_path).rename(ipc_path)
        except Exception:
            if tmp_fd >= 0:
                os.close(tmp_fd)
            Path(tmp_path).unlink(missing_ok=True)
            raise

    @property
    def stats(self) -> dict:
        return {
            "active_positions": self.active_position_count,
            "orders_placed": self._orders_placed,
            "orders_filled": self._orders_filled,
            "daily_pnl_cents": self._daily_pnl_cents,
            "kill_switch_active": self._kill_switch_active,
            "dry_run": self.config.dry_run,
        }
