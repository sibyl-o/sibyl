"""Reconciler base — pulls broker truth, writes positions_ledger.broker_* columns.

A reconciler is the only legitimate writer of ``broker_qty`` /
``broker_basis_cents`` / ``broker_reconciled_ts``. Local writers (paper
trader scripts, the trade emitter) only touch ``local_*``. Drift between
the two halves is the signal Phase 1.5 turns into a halt.

Subclasses implement :meth:`Reconciler.reconcile` and return a
:class:`ReconcilerResult` summarizing what happened. The base class does
no I/O; reconciler runners (Phase 1.5) call ``reconcile()`` on a schedule
and persist the results as lessons or alerts.
"""

from __future__ import annotations

import abc
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class ReconcilerResult:
    """Outcome of one reconciler pass.

    Fields:
        reconciler_name: stable identifier (e.g. ``"paper-state"``,
            ``"alpaca"``) — used for logging + lesson source attribution.
        started_at / finished_at: bracket the run for latency tracking.
        rows_seen: how many positions the broker reported.
        rows_updated: existing ledger rows where ``apply_broker_truth``
            returned True.
        rows_inserted: ledger rows the reconciler created because the
            broker reported a position Sibyl had no record of.
        rows_orphaned: ledger rows the broker did NOT report — these
            either represent positions Sibyl thinks it has but the
            broker disagrees (real drift), or stale closed positions.
        errors: human-readable error strings for non-fatal issues.
    """

    reconciler_name: str
    started_at: datetime
    finished_at: datetime
    rows_seen: int = 0
    rows_updated: int = 0
    rows_inserted: int = 0
    rows_orphaned: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def duration_s(self) -> float:
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "reconciler_name": self.reconciler_name,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "duration_s": self.duration_s,
            "rows_seen": self.rows_seen,
            "rows_updated": self.rows_updated,
            "rows_inserted": self.rows_inserted,
            "rows_orphaned": self.rows_orphaned,
            "errors": self.errors,
            "ok": self.ok,
        }


class Reconciler(abc.ABC):
    """Pull broker truth into the positions ledger.

    Subclasses set ``name`` and implement :meth:`reconcile`. The runner
    treats reconcilers as opaque — they encapsulate broker auth, paging,
    rate limits, and translation of broker-native shapes to ledger shape.
    """

    name: str = "base"

    @abc.abstractmethod
    def reconcile(self) -> ReconcilerResult:
        """Run one reconciliation pass. Must not raise on broker errors;
        capture them in ``ReconcilerResult.errors`` and return."""
        raise NotImplementedError

    def cash_balances(self) -> list[tuple[str, str, int]]:
        """Optional: current uninvested cash as ``(account, broker, cash_cents)``.

        Opt-in (default: none) so the balances refresh (dashboard audit H3/M3)
        only queries brokers that implement it. A reconciler may own several
        accounts (paper books) → returns a list. Like :meth:`reconcile` it MUST
        NOT raise — return ``[]`` on any broker error (the cash row just stays
        stale, never breaks the reconcile job)."""
        return []

    def _start_result(self) -> ReconcilerResult:
        """Helper: timestamped result skeleton subclasses can populate."""
        now = datetime.now(UTC)
        return ReconcilerResult(reconciler_name=self.name, started_at=now, finished_at=now)
