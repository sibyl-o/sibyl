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
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

logger = logging.getLogger(__name__)

#: The reason stamped on, and the ``extras`` key of, a ledger row that a COMPLETE
#: broker snapshot no longer lists (#2508). The Positions page reads this key.
ABSENT_REASON = "absent_at_broker"

# An OCC option symbol: root, YYMMDD expiry, C/P, strike x1000.
_OCC = re.compile(r"^[A-Z.]{1,6}(\d{6})[CP]\d{8}$")


@dataclass(frozen=True)
class AbsentPolicy:
    """What a broker reconciler does with open rows a complete snapshot omits.

    ``write=False`` is the CLI's ``--dry-run``: absent rows are reported, never
    written. With ``write=True`` and ``close=False`` (the default: unarmed) each
    absent row is STAMPED ``extras.absent_at_broker`` and keeps its quantity, so
    the page can say "N absent at broker" before anyone arms the close. With
    ``close=True`` (armed by the operator) the row is closed: both quantities and
    bases go to 0, the pre-close values stay in the stamp, and the mark columns
    are left as they were. Nothing is ever deleted.

    ``confirm_empty`` names the accounts for which an EMPTY broker snapshot may
    act. Without it an empty snapshot closes nothing: a client error path that
    yields ``[]`` and a genuinely flat account look identical, and only the
    operator can tell them apart.
    """

    write: bool = True
    close: bool = False
    confirm_empty: frozenset[str] = frozenset()


def _expired(contract_id: str, at: datetime) -> bool | None:
    """Whether an OCC option symbol's expiry day is before ``at``'s; None when not one.

    An OCC expiry is a US Eastern civil day, so ``at`` is read on that basis.
    """
    from sibyl.civil import Basis, civil_day

    m = _OCC.match(contract_id)
    if m is None:
        return None
    y, mo, d = m.group(1)[:2], m.group(1)[2:4], m.group(1)[4:]
    try:
        return date.fromisoformat(f"20{y}-{mo}-{d}") < civil_day(at, Basis.KALSHI_ET)
    except ValueError:
        return None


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
        absent: from a broker reconciler, one entry per such row: its id,
            quantity, mark, value and the ``action`` taken (``closed``,
            ``marked``, ``would_close`` or ``refused_empty``).
        errors: human-readable error strings for non-fatal issues.
    """

    reconciler_name: str
    started_at: datetime
    finished_at: datetime
    rows_seen: int = 0
    rows_updated: int = 0
    rows_inserted: int = 0
    rows_orphaned: int = 0
    absent: list[dict[str, Any]] = field(default_factory=list)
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
            "absent": self.absent,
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
    #: set per run by ``scripts/positions_reconcile.py``; the default is unarmed.
    absent_policy: AbsentPolicy = AbsentPolicy()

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

    def _reconcile_absent(
        self,
        ledger: Any,
        result: ReconcilerResult,
        *,
        account: str,
        seen: set[tuple[str, str]],
        ts: datetime,
    ) -> None:
        """Act on ``account``'s open rows that this run's broker snapshot omitted (#2508).

        Call it after the whole snapshot was fetched AND written. A run that
        recorded any error (client init, the fetch, adoption, one row's write)
        is not a complete picture of the account, so it acts on nothing. ``seen``
        holds every ``(contract_id, side)`` the broker reported; an empty ``seen``
        is the empty snapshot, which acts only for an account the operator named
        in ``absent_policy.confirm_empty``. What it does per row is
        :class:`AbsentPolicy`'s; every row is listed in ``result.absent``.
        """
        if result.errors:
            return
        policy = self.absent_policy
        try:
            absent = [
                p
                for p in ledger.snapshot(account=account, open_only=True)
                if (p.contract_id, p.side) not in seen
            ]
            refused = not seen and account not in policy.confirm_empty
            if refused and absent:
                logger.warning(
                    "%s: the broker reported 0 positions against %d open ledger rows; "
                    "closing none (an operator confirms a flat account with --confirm-empty)",
                    account,
                    len(absent),
                )
            for p in absent:
                # Read every value BEFORE writing: the entry reports the row as it was.
                last_seen = p.broker_reconciled_ts.isoformat() if p.broker_reconciled_ts else None
                entry: dict[str, Any] = {
                    "account": account,
                    "id": p.id,
                    "contract_id": p.contract_id,
                    "side": p.side,
                    "qty": p.local_qty,
                    "mark_cents": p.mark_cents,
                    "value_cents": None if p.mark_cents is None else p.mark_cents * p.local_qty,
                    "last_seen_at_broker": last_seen,
                }
                prior = (p.extras or {}).get(ABSENT_REASON) or {}
                stamp: dict[str, Any] = {
                    "reason": ABSENT_REASON,
                    "since": prior.get("since") or ts.isoformat(),
                    "last_seen_at_broker": last_seen,
                }
                expired = _expired(p.contract_id, ts)
                if expired is not None:
                    entry["expired"] = stamp["expired"] = expired
                if refused:
                    entry["action"], stamp["refused"] = "refused_empty", "empty_snapshot"
                elif not policy.write:
                    entry["action"] = "would_close"
                elif policy.close:
                    entry["action"] = "closed"
                    stamp.update(
                        closed_at=ts.isoformat(),
                        prev_local_qty=p.local_qty,
                        prev_local_basis_cents=p.local_basis_cents,
                        prev_broker_qty=p.broker_qty,
                        prev_broker_basis_cents=p.broker_basis_cents,
                    )
                else:
                    entry["action"] = "marked"
                key = {"account": account, "contract_id": p.contract_id, "side": p.side}
                if entry["action"] == "closed":
                    ledger.upsert(
                        domain=p.domain,
                        broker=p.broker,
                        local_qty=0,
                        local_basis_cents=0,
                        source=self.name,
                        extras={ABSENT_REASON: stamp},
                        **key,
                    )
                    ledger.apply_broker_truth(broker_qty=0, broker_basis_cents=0, ts=ts, **key)
                    logger.warning(
                        "%s: closed %s/%s absent at broker: %s",
                        account,
                        p.contract_id,
                        p.side,
                        stamp,
                    )
                elif policy.write:
                    ledger.merge_extras(extras={ABSENT_REASON: stamp}, **key)
                result.absent.append(entry)
                result.rows_orphaned += 1
        except Exception as exc:  # noqa: BLE001 — a reconcile must not raise
            msg = f"{account}: absent-at-broker pass failed: {exc}"
            logger.warning("%s reconciler: %s", self.name, msg)
            result.errors.append(msg)
