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

from sibyl.markets.base import PositionsSnapshot

logger = logging.getLogger(__name__)

#: The reason stamped on, and the ``extras`` key of, a ledger row that a COMPLETE
#: broker snapshot no longer lists (#2508). The Positions page reads this key.
ABSENT_REASON = "absent_at_broker"

#: The stamp's ``reason`` when the broker answered with NO positions and the run
#: refused to judge the account (no ``--confirm-empty``): the rows were not shown
#: to be absent, so the page must not say "not held by the broker".
REFUSED_EMPTY_REASON = "refused_empty_snapshot"

#: One run closes at most ``max(BULK_CLOSE_FLOOR, 25% of the account's open rows)``
#: rows unless the operator confirms the bulk close (``--confirm-bulk``). A broker
#: answer that is non-empty but truncated is otherwise indistinguishable from truth;
#: the steady state is 0-2 absences a run.
BULK_CLOSE_FLOOR = 3

# The pre-close values a close records in its stamp.
_PREV_KEYS = (
    "prev_local_qty",
    "prev_local_basis_cents",
    "prev_broker_qty",
    "prev_broker_basis_cents",
)

# An OCC option symbol: root, YYMMDD expiry, C/P, strike x1000.
_OCC = re.compile(r"^[A-Z.]{1,6}(\d{6})[CP]\d{8}$")


def bulk_close_limit(n_open: int) -> int:
    """The most rows one run may close in an account holding ``n_open`` open rows.

    ``max(BULK_CLOSE_FLOOR, n_open // 4)``: for a whole number of rows, "more than a
    quarter" and "more than ``n_open // 4``" are the same test.
    """
    return max(BULK_CLOSE_FLOOR, n_open // 4)


@dataclass(frozen=True)
class AbsentPolicy:
    """What a broker reconciler does with open rows a complete snapshot omits.

    ``write=False`` is the CLI's ``--dry-run``: absent rows are reported, never
    written (and the Alpaca legacy adoption is skipped). With ``write=True`` and
    ``close=False`` (the default: unarmed) each absent row is STAMPED
    ``extras.absent_at_broker`` and keeps its quantity, so the page can say "N
    absent at broker" before anyone arms the close. With ``close=True`` (armed by
    the operator) the row is closed: both quantities and bases go to 0, the
    pre-close values stay in the stamp, and the mark columns are left as they
    were. Nothing is ever deleted.

    ``confirm_empty`` names the accounts for which an EMPTY broker snapshot may
    act. Without it an empty snapshot closes nothing: a client error path that
    yields ``[]`` and a genuinely flat account look identical, and only the
    operator can tell them apart. A confirmed empty snapshot is also a confirmed
    bulk close.

    ``confirm_bulk`` names the accounts for which one run may close more than
    :func:`bulk_close_limit` rows. Without it such a run stamps the rows (as if
    unarmed, ``held: bulk``) and closes none.
    """

    write: bool = True
    close: bool = False
    confirm_empty: frozenset[str] = frozenset()
    confirm_bulk: frozenset[str] = frozenset()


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


def require_snapshot(got: Any) -> PositionsSnapshot:
    """A client's positions read, or a raise: anything but a ``PositionsSnapshot`` is a
    failed fetch, never a list whose dropped holdings went unreported (#2508)."""
    if not isinstance(got, PositionsSnapshot):
        raise TypeError(f"expected a PositionsSnapshot from the client, got {type(got).__name__}")
    return got


def _side_str(side: Any) -> str:
    """The ledger's side for a client ``Side`` (a lowercase StrEnum) or a string."""
    return str(side.value if hasattr(side, "value") else side).upper()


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
            ``marked``, ``held_bulk``, ``refused_empty``, ``would_close``,
            ``would_hold_bulk``, or ``skipped_changed`` when another writer
            touched the row during the run).
        absent_accounts: per account the absent pass judged: its open rows
            read before the fetch, how many were absent, the bulk limit and
            whether the close was held for exceeding it.
        dropped: holdings the broker listed that the int-quantity parse could
            not represent (a sub-share remainder). They count as held: a
            dropped holding never makes its row absent.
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
    absent_accounts: dict[str, dict[str, Any]] = field(default_factory=dict)
    dropped: list[dict[str, Any]] = field(default_factory=list)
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
            "absent_accounts": self.absent_accounts,
            "dropped": self.dropped,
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

    def _open_rows_before_fetch(
        self, ledger: Any, result: ReconcilerResult, *, account: str
    ) -> list[Any] | None:
        """``account``'s open rows, read BEFORE the broker fetch (#2508).

        These are the only rows the run may judge absent, each at the
        ``version`` read here: a row created, confirmed or traded by any other
        writer after this read is left for the next run (see
        :meth:`_reconcile_absent`). A failed read is an error, so the run judges
        nothing.
        """
        try:
            return list(ledger.snapshot(account=account, open_only=True))
        except Exception as exc:  # noqa: BLE001 — a reconcile must not raise
            msg = f"{account}: ledger read before the broker fetch failed: {exc}"
            logger.warning("%s reconciler: %s", self.name, msg)
            result.errors.append(msg)
            return None

    def _seen_with_dropped(
        self, snapshot: Any, result: ReconcilerResult, *, account: str
    ) -> set[tuple[str, str]]:
        """``(contract_id, side)`` of every holding the parse DROPPED, which counts as held.

        A sub-share holding is not a ``Position`` (int quantity), but the broker
        holds it: its row must never look absent. The row is left as it is; what
        is stored for a sub-share holding is unchanged (#2508).
        """
        seen: set[tuple[str, str]] = set()
        for d in snapshot.dropped:
            side = _side_str(d.side)
            seen.add((d.contract_id, side))
            result.dropped.append(
                {
                    "account": account,
                    "contract_id": d.contract_id,
                    "side": side,
                    "raw_quantity": d.raw_quantity,
                    "reason": d.reason,
                }
            )
            logger.info(
                "%s: %s/%s raw quantity %s is not representable (%s); counted as held",
                account,
                d.contract_id,
                side,
                d.raw_quantity,
                d.reason,
            )
        return seen

    def _reconcile_absent(
        self,
        ledger: Any,
        result: ReconcilerResult,
        *,
        account: str,
        seen: set[tuple[str, str]],
        ts: datetime,
        before: list[Any] | None,
    ) -> None:
        """Act on ``account``'s open rows that this run's broker snapshot omitted (#2508).

        Call it after the whole snapshot was fetched AND written. A run that
        recorded any error (client init, the ledger read, the fetch, adoption, one
        row's write) is not a complete picture of the account, so it acts on
        nothing. ``before`` is the account's open rows as read BEFORE the fetch;
        ``seen`` holds every ``(contract_id, side)`` the broker reported, the
        holdings the parse dropped included. An empty ``seen`` is the empty
        snapshot, which acts only for an account the operator named in
        ``absent_policy.confirm_empty``; more than :func:`bulk_close_limit`
        absent rows close only for an account named in ``confirm_bulk``. What it
        does per row is :class:`AbsentPolicy`'s; every row is listed in
        ``result.absent``.

        Concurrency: every write is a compare-and-set on the row's ``version`` as
        read before the fetch, inside the one statement that writes it. A row any
        other writer touched since (a concurrent reconcile confirming or creating
        it, a trade) is skipped, never closed on this run's older answer.
        """
        if result.errors or before is None:
            return
        policy = self.absent_policy
        try:
            absent = [p for p in before if (p.contract_id, p.side) not in seen]
            refused = not seen and account not in policy.confirm_empty
            limit = bulk_close_limit(len(before))
            bulk_confirmed = account in policy.confirm_bulk or (
                not seen and account in policy.confirm_empty
            )
            hold = not refused and len(absent) > limit and not bulk_confirmed
            result.absent_accounts[account] = {
                "open_rows": len(before),
                "absent": len(absent),
                "bulk_limit": limit,
                "bulk_held": hold,
            }
            if refused and absent:
                logger.warning(
                    "%s: the broker reported 0 positions against %d open ledger rows; "
                    "closing none (an operator confirms a flat account with --confirm-empty)",
                    account,
                    len(absent),
                )
            if hold and policy.close:
                logger.warning(
                    "%s: %d of %d open rows are absent at the broker, over the bulk limit %d; "
                    "closing none (an operator confirms with --confirm-bulk %s)",
                    account,
                    len(absent),
                    len(before),
                    limit,
                    account,
                )
            for p in absent:
                result.absent.append(self._act_on_absent(ledger, p, account, ts, refused, hold))
                if result.absent[-1]["action"] != "skipped_changed":
                    result.rows_orphaned += 1
        except Exception as exc:  # noqa: BLE001 — a reconcile must not raise
            msg = f"{account}: absent-at-broker pass failed: {exc}"
            logger.warning("%s reconciler: %s", self.name, msg)
            result.errors.append(msg)

    def _act_on_absent(
        self, ledger: Any, p: Any, account: str, ts: datetime, refused: bool, hold: bool
    ) -> dict[str, Any]:
        """One absent row: decide, write (compare-and-set), and return its ``absent`` entry."""
        policy = self.absent_policy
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
        reason = REFUSED_EMPTY_REASON if refused else ABSENT_REASON
        stamp: dict[str, Any] = {
            "reason": reason,
            "since": (prior.get("since") if prior.get("reason") == reason else None)
            or ts.isoformat(),
            "last_seen_at_broker": last_seen,
        }
        expired = _expired(p.contract_id, ts)
        if expired is not None:
            entry["expired"] = stamp["expired"] = expired
        if refused:
            entry["action"], stamp["refused"] = "refused_empty", "empty_snapshot"
        elif not policy.write:
            entry["action"] = "would_hold_bulk" if hold else "would_close"
        elif policy.close and hold:
            entry["action"], stamp["held"] = "held_bulk", "bulk"
        elif policy.close:
            entry["action"] = "closed"
            stamp.update(
                closed_at=ts.isoformat(),
                prev_local_qty=p.local_qty,
                prev_local_basis_cents=p.local_basis_cents,
                prev_broker_qty=p.broker_qty,
                prev_broker_basis_cents=p.broker_basis_cents,
            )
            if p.local_qty == 0 and p.local_basis_cents == 0 and "prev_local_qty" in prior:
                # The local half is already zero and the stamp holds pre-close
                # values: an earlier close stopped between its two writes (before
                # the close was one statement). Its values are the audit; keep them.
                stamp.update({k: prior.get(k) for k in _PREV_KEYS})
        else:
            entry["action"] = "marked"

        key = {"account": account, "contract_id": p.contract_id, "side": p.side}
        written = True
        if entry["action"] == "closed":
            written = ledger.close_absent(
                source=self.name,
                extras={ABSENT_REASON: stamp},
                ts=ts,
                expected_version=p.version,
                **key,
            )
            if written:
                logger.warning(
                    "%s: closed %s/%s absent at broker: %s", account, p.contract_id, p.side, stamp
                )
        elif policy.write:
            written = ledger.merge_extras(
                extras={ABSENT_REASON: stamp}, expected_version=p.version, **key
            )
        if not written:
            logger.info(
                "%s: %s/%s changed after this run's ledger read; left for the next run (%s)",
                account,
                p.contract_id,
                p.side,
                entry["action"],
            )
            entry["skipped"] = entry["action"]
            entry["action"] = "skipped_changed"
        return entry
