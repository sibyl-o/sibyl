"""Settlement feedback loop for copy trading leaders.

Subscribes to SettlementBus, matches settlements to tracked leader
trades via token_id, and updates the LeaderScorer with outcomes.
Uses Beta(alpha + wins, beta + losses) Bayesian updating for
leader reliability estimation.

Wire into wherever SettlementBus is instantiated (supervisor watcher,
live trader). Implements the SettlementSubscriber protocol.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sibyl.execution.leader_scorer import LeaderScorer, LeaderTradeRecord
from sibyl.learning.settlement_bus import SettlementEvent

logger = logging.getLogger(__name__)


@dataclass
class CopyTradeRecord:
    """A copy trade we executed, pending settlement."""

    token_id: str
    leader_wallet: str
    leader_name: str
    domain: str
    side: str
    entry_price_cents: int
    quantity: int
    executed_at: datetime
    source_exchange: str = "polymarket"


@dataclass
class BayesianLeaderBelief:
    """Beta-distribution belief about a leader's reliability.

    Prior: Beta(2, 2) — mildly informative, centered at 0.5.
    """

    alpha: float = 2.0
    beta: float = 2.0

    @property
    def mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)

    @property
    def n_updates(self) -> int:
        # Subtract prior counts
        return int(self.alpha + self.beta - 4)

    def update(self, win: bool) -> None:
        if win:
            self.alpha += 1.0
        else:
            self.beta += 1.0


class LeaderSettlementTracker:
    """Subscribes to SettlementBus, updates leader scores on resolution.

    Implements the SettlementSubscriber protocol (has on_settlement method).
    """

    def __init__(
        self,
        scorer: LeaderScorer,
        persistence_path: Path | None = None,
    ) -> None:
        self._scorer = scorer
        self._persistence_path = persistence_path or Path("data/copy_trades.jsonl")
        self._pending: dict[str, list[CopyTradeRecord]] = {}  # token_id -> records
        self._beliefs: dict[str, BayesianLeaderBelief] = {}  # wallet -> belief
        self._settlement_count: int = 0
        self._load_pending()
        self._load_beliefs()

    def _load_pending(self) -> None:
        """Load pending copy trades from JSONL persistence."""
        if not self._persistence_path.exists():
            return
        try:
            with open(self._persistence_path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    data = json.loads(line)
                    record = CopyTradeRecord(
                        token_id=data["token_id"],
                        leader_wallet=data["leader_wallet"],
                        leader_name=data["leader_name"],
                        domain=data.get("domain", "general"),
                        side=data["side"],
                        entry_price_cents=data["entry_price_cents"],
                        quantity=data["quantity"],
                        executed_at=datetime.fromisoformat(data["executed_at"]),
                        source_exchange=data.get("source_exchange", "polymarket"),
                    )
                    self._pending.setdefault(record.token_id, []).append(record)
            total = sum(len(v) for v in self._pending.values())
            logger.info("Loaded %d pending copy trades from %s", total, self._persistence_path)
        except Exception as e:
            logger.warning("Failed to load pending copy trades: %s", e)

    def track_copy_trade(self, record: CopyTradeRecord) -> None:
        """Record a copy trade for later settlement matching.

        Also records in the LeaderScorer for quality tracking and
        appends to JSONL persistence.
        """
        self._pending.setdefault(record.token_id, []).append(record)

        # Record in scorer
        self._scorer.record_trade(
            LeaderTradeRecord(
                wallet=record.leader_wallet,
                trade_id=f"copy_{record.token_id}_{int(record.executed_at.timestamp())}",
                token_id=record.token_id,
                domain=record.domain,
                side=record.side,
                entry_price_cents=record.entry_price_cents,
                entry_time=record.executed_at,
            )
        )

        # Append to JSONL
        self._append_jsonl(record)

    def _save_beliefs(self) -> None:
        """Persist Bayesian beliefs to JSON sidecar file."""
        path = self._persistence_path.with_suffix(".beliefs.json")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {w: {"alpha": b.alpha, "beta": b.beta} for w, b in self._beliefs.items()}
            path.write_text(json.dumps(data))
        except Exception as e:
            logger.warning("Failed to save beliefs: %s", e)

    def _load_beliefs(self) -> None:
        """Load Bayesian beliefs from JSON sidecar file."""
        path = self._persistence_path.with_suffix(".beliefs.json")
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text())
            for w, v in data.items():
                self._beliefs[w] = BayesianLeaderBelief(alpha=v["alpha"], beta=v["beta"])
            logger.info("Loaded %d leader beliefs from %s", len(self._beliefs), path)
        except Exception as e:
            logger.warning("Failed to load beliefs: %s", e)

    def _append_jsonl(self, record: CopyTradeRecord) -> None:
        """Append a copy trade record to JSONL file."""
        try:
            self._persistence_path.parent.mkdir(parents=True, exist_ok=True)
            data: dict[str, Any] = {
                "token_id": record.token_id,
                "leader_wallet": record.leader_wallet,
                "leader_name": record.leader_name,
                "domain": record.domain,
                "side": record.side,
                "entry_price_cents": record.entry_price_cents,
                "quantity": record.quantity,
                "executed_at": record.executed_at.isoformat(),
                "source_exchange": record.source_exchange,
            }
            with open(self._persistence_path, "a") as f:
                f.write(json.dumps(data) + "\n")
        except Exception as e:
            logger.warning("Failed to append copy trade: %s", e)

    def on_settlement(self, event: SettlementEvent) -> None:
        """Called by SettlementBus when a market resolves.

        Matches settlement to tracked leader trades via token_id/contract_id,
        updates LeaderScorer with outcome + realized PnL.
        Uses Beta(alpha + wins, beta + losses) for Bayesian updating.
        """
        contract_id = event.contract_id

        # Update scorer for all trades on this contract
        updated = self._scorer.update_from_settlement(contract_id, event.outcome)
        if updated > 0:
            self._settlement_count += 1
            logger.info(
                "Settlement %s: outcome=%s, updated %d leader records",
                contract_id[:20],
                event.outcome,
                updated,
            )

        # Update Bayesian beliefs for pending copy trades
        pending = self._pending.pop(contract_id, [])
        for record in pending:
            # Determine if the leader's call was correct
            if record.side == "BUY":
                win = event.outcome
            else:
                win = not event.outcome

            belief = self._beliefs.setdefault(record.leader_wallet, BayesianLeaderBelief())
            belief.update(win)

            logger.debug(
                "Bayesian update for %s: %s -> belief=%.3f (n=%d)",
                record.leader_name,
                "win" if win else "loss",
                belief.mean,
                belief.n_updates,
            )

        # Save state periodically
        if self._settlement_count % 10 == 0 and self._settlement_count > 0:
            self._scorer.save()
            self._save_beliefs()

    def get_belief(self, wallet: str) -> BayesianLeaderBelief:
        """Get Bayesian belief about a leader's reliability."""
        return self._beliefs.get(wallet, BayesianLeaderBelief())

    @property
    def pending_count(self) -> int:
        return sum(len(v) for v in self._pending.values())

    @property
    def settlement_count(self) -> int:
        return self._settlement_count

    @property
    def tracked_leaders(self) -> int:
        return len(self._beliefs)
