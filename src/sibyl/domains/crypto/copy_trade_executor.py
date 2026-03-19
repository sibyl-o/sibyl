"""Direct Python execution for same-exchange copy trades.

Bypasses the OCaml round-trip for same-exchange copy trades (detect on
Polymarket → trade on Polymarket). Uses the existing PolymarketClient
for order placement with simplified risk checks.

For cross-exchange trades (detect on Polymarket → trade on Kalshi), the
OCaml path via Unix socket IPC is still used.

Writes fills to IPC for OCaml reconciliation/monitoring.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sibyl.domains.crypto.polymarket_wallet_monitor import LeaderSignal

logger = logging.getLogger(__name__)


@dataclass
class CopyExecutorConfig:
    """Configuration for the direct copy trade executor."""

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
    """Direct Python executor for same-exchange Polymarket copy trades.

    Simplified risk checks:
      1. Kill switch (daily loss limit)
      2. Position limits (per market + total)
      3. Max slippage from leader entry price
      4. Convergence filter
      5. Leader quality filter (bucket, ROI, rank)

    Writes fills to IPC file for OCaml reconciliation.
    """

    def __init__(
        self,
        config: CopyExecutorConfig | None = None,
        polymarket_client=None,
    ):
        self.config = config or CopyExecutorConfig()
        self._client = polymarket_client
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

        return None

    def _compute_size(self, signal: LeaderSignal) -> int:
        """Compute order size via Kelly + convergence boost."""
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

        if f <= 0:
            return 0

        position_value = self.config.bankroll_cents * f
        quantity = int(position_value / entry_price) if entry_price > 0 else 0
        return min(quantity, self.config.max_position_per_market)

    async def execute_signal(self, signal: LeaderSignal) -> dict | None:
        """Execute a copy trade signal. Returns fill info or None.

        Applies all risk filters, computes Kelly sizing, places order
        (or logs in dry_run mode).
        """
        rejection = self._filter_signal(signal)
        if rejection:
            logger.debug(
                "Signal rejected (%s): %s %s %s",
                rejection,
                signal.leader_name,
                signal.side,
                signal.token_id[:10],
            )
            return None

        quantity = self._compute_size(signal)
        if quantity <= 0:
            logger.debug("Zero size for signal: %s", signal.token_id[:10])
            return None

        entry_price = signal.current_yes_ask if signal.side == "BUY" else signal.current_yes_bid

        fill_info = {
            "token_id": signal.token_id,
            "side": signal.side,
            "quantity": quantity,
            "price_cents": entry_price,
            "leader": signal.leader_name,
            "convergence": signal.convergence_count,
            "timestamp": datetime.now(UTC).isoformat(),
            "dry_run": self.config.dry_run,
        }

        if self.config.dry_run:
            logger.info(
                "DRY RUN: %s %d @ %dc (%s, conv=%d)",
                signal.side,
                quantity,
                entry_price,
                signal.leader_name,
                signal.convergence_count,
            )
            self._positions[signal.token_id] = self._positions.get(signal.token_id, 0) + quantity
            self._orders_placed += 1
            return fill_info

        if self._client is None:
            logger.warning("No Polymarket client configured, skipping execution")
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
            result = await self._client.place_order(order)
            self._orders_placed += 1
            self._orders_filled += 1
            self._positions[signal.token_id] = self._positions.get(signal.token_id, 0) + quantity
            fill_info["order_id"] = result.order_id
            fill_info["dry_run"] = False
            logger.info(
                "FILLED: %s %d @ %dc (%s, conv=%d) order=%s",
                signal.side,
                quantity,
                entry_price,
                signal.leader_name,
                signal.convergence_count,
                result.order_id,
            )
            return fill_info
        except Exception as e:
            logger.error("Order placement failed: %s", e)
            return None

    async def execute_batch(self, signals: list[LeaderSignal]) -> list[dict]:
        """Execute multiple signals, returning list of fills."""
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
        from pathlib import Path

        try:
            from sibyl.domains.crypto.polymarket_wallet_monitor import _json_dumps_pretty
        except ImportError:
            import json

            def _json_dumps_pretty(obj):
                return json.dumps(obj, indent=2).encode()

        ipc_dir = Path(self.config.ipc_dir)
        ipc_dir.mkdir(parents=True, exist_ok=True)
        ipc_path = ipc_dir / "copy_fills.json"

        payload = {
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
