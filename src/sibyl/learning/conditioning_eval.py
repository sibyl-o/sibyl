"""Conditioning eval — does seeing lessons at decision time actually help?

The whole point of Phase 3 is to answer "did the lessons make Sibyl
better?" This module produces the comparison: PnL of trades that took
the conditioned path vs trades that didn't.

Approach:

1. Pull settled trades from the ``trades`` table (Phase 2.1) over a
   window.
2. For each trade, derive its bucket on the fly via
   :class:`ConditioningPartitioner` keyed on
   ``(account, contract_id)``. Sticky → cohort identity is stable.
3. Aggregate per bucket: n_trades, sum_pnl, mean_pnl, win_rate.
4. Optionally also break down by domain or regime for finer-grained
   "where does conditioning actually pay off?" analysis.

The eval doesn't require a separate ``cohort`` column on trades — the
partitioner is deterministic from inputs that ARE on every row, so the
bucket is recomputable. That keeps the schema clean and lets us
re-bucket experiments by changing salts without backfilling.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sibyl.db import get_db
from sibyl.learning.conditioning import ConditioningPartitioner, trade_partition_key

logger = logging.getLogger(__name__)


@dataclass
class CohortStats:
    """One bucket's aggregate."""

    bucket: str  # "conditioned" or "unconditioned"
    n_trades: int = 0
    sum_pnl_cents: int = 0
    n_wins: int = 0

    @property
    def mean_pnl_cents(self) -> float:
        return (self.sum_pnl_cents / self.n_trades) if self.n_trades else 0.0

    @property
    def win_rate(self) -> float:
        return (self.n_wins / self.n_trades) if self.n_trades else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket": self.bucket,
            "n_trades": self.n_trades,
            "sum_pnl_cents": self.sum_pnl_cents,
            "mean_pnl_cents": self.mean_pnl_cents,
            "n_wins": self.n_wins,
            "win_rate": self.win_rate,
        }


@dataclass
class ConditioningReport:
    """Full eval over a (domain, since) window."""

    conditioned: CohortStats = field(default_factory=lambda: CohortStats(bucket="conditioned"))
    unconditioned: CohortStats = field(default_factory=lambda: CohortStats(bucket="unconditioned"))

    @property
    def lift_cents(self) -> float:
        """Mean-PnL difference: conditioned minus unconditioned."""
        return self.conditioned.mean_pnl_cents - self.unconditioned.mean_pnl_cents

    @property
    def lift_win_rate(self) -> float:
        return self.conditioned.win_rate - self.unconditioned.win_rate

    @property
    def has_data(self) -> bool:
        return self.conditioned.n_trades > 0 and self.unconditioned.n_trades > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "conditioned": self.conditioned.to_dict(),
            "unconditioned": self.unconditioned.to_dict(),
            "lift_cents": self.lift_cents,
            "lift_win_rate": self.lift_win_rate,
            "has_data": self.has_data,
        }


class ConditioningEval:
    """Run the conditioned vs unconditioned PnL comparison."""

    def __init__(
        self,
        *,
        partitioner: ConditioningPartitioner | None = None,
    ) -> None:
        self._db = get_db()
        self.partitioner = partitioner or ConditioningPartitioner()

    def evaluate(
        self,
        *,
        domain: str | None = None,
        since: datetime | None = None,
    ) -> ConditioningReport:
        """Compute the conditioned vs unconditioned PnL split.

        Filters: ``settled_at IS NOT NULL`` (closed trades only),
        optional ``domain`` and ``since``. Returns a
        :class:`ConditioningReport` whose ``lift_cents`` /
        ``lift_win_rate`` properties give the headline numbers for the
        dashboard.
        """
        clauses = ["settled_at IS NOT NULL"]
        params: list[Any] = []
        if domain is not None:
            clauses.append("domain = %s")
            params.append(domain)
        if since is not None:
            clauses.append("ts >= %s")
            params.append(since)
        where = " AND ".join(clauses)

        report = ConditioningReport()
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT account, contract_id, pnl_cents, win FROM trades WHERE {where}",
                params,
            )
            for account, contract_id, pnl_cents, win in cur.fetchall():
                key = trade_partition_key(account=account, contract_id=contract_id)
                bucket = self.partitioner.decide(key).bucket
                target = report.conditioned if bucket == "conditioned" else report.unconditioned
                target.n_trades += 1
                target.sum_pnl_cents += pnl_cents or 0
                if win:
                    target.n_wins += 1
        return report
