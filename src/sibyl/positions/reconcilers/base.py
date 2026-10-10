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
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sibyl.markets.base import PositionsSnapshot
from sibyl.positions.ledger import position_value_cents

logger = logging.getLogger(__name__)

#: The reason stamped on, and the ``extras`` key of, a ledger row that a COMPLETE
#: broker snapshot no longer lists (#2508). The Positions page reads this key.
ABSENT_REASON = "absent_at_broker"

#: The stamp's ``reason`` when the broker answered with NO positions and the run
#: refused to judge the account (no ``--confirm-empty``): the rows were not shown
#: to be absent, so the page must not say "not held by the broker".
REFUSED_EMPTY_REASON = "refused_empty_snapshot"

#: An account's closes within :data:`BULK_WINDOW` stay at most
#: ``max(BULK_CLOSE_FLOOR, 25% of its open rows at the window's start)`` unless the
#: operator confirms the bulk close (``--confirm-bulk ACCOUNT=N``). A broker answer
#: that is non-empty but truncated is otherwise indistinguishable from truth, and
#: a limit per RUN let a persistent truncation drain the account over successive
#: runs (#2508 round 2); the steady state is 0-2 absences a run.
BULK_CLOSE_FLOOR = 3

#: The rolling window the bulk limit counts an account's closes over: a close
#: counts while ``closed_at`` (the time of the close) is LATER than the run's start
#: minus this.
BULK_WINDOW = timedelta(hours=24)
_WINDOW_TEXT = f"{BULK_WINDOW.total_seconds() / 3600:g} h"


class CashReadError(Exception):
    """``account``'s cash could not be read (#2509 round 1): the read failed, or its
    body carried no cash amount. ``cash_balances`` raises it so that the cash pass
    writes nothing for the account (its last good row stays, never a fabricated 0)
    and records an unreadable cash read, a run error, naming the account."""

    def __init__(self, account: str, detail: str) -> None:
        self.account = account
        self.detail = detail[:300]
        super().__init__(f"{account}: cash not read: {self.detail}")


# The pre-close values a close records in its stamp.
_PREV_KEYS = (
    "prev_local_qty",
    "prev_local_basis_cents",
    "prev_broker_qty",
    "prev_broker_basis_cents",
)

# An OCC option symbol: root, YYMMDD expiry, C/P, strike x1000.
_OCC = re.compile(r"^[A-Z.]{1,6}(\d{6})[CP]\d{8}$")


def _clock() -> datetime:
    """Now: a close's ``closed_at`` (#2508 round 3: the run's start let a slow run's
    closes leave the window early)."""
    return datetime.now(UTC)


def bulk_close_limit(n_open: int) -> int:
    """The most rows that may close within :data:`BULK_WINDOW` in an account that held
    ``n_open`` open rows at the window's start.

    ``max(BULK_CLOSE_FLOOR, n_open // 4)``: for a whole number of rows, "more than a
    quarter" and "more than ``n_open // 4``" are the same test.
    """
    return max(BULK_CLOSE_FLOOR, n_open // 4)


@dataclass(frozen=True)
class AbsentPolicy:
    """What a broker reconciler does with open rows a complete snapshot omits.

    ``write=False`` is the CLI's ``--dry-run``: the reconciler writes NOTHING to the
    ledger. The rows the broker reports are counted (``rows_would_update`` /
    ``rows_would_insert``), never refreshed; absent rows are reported with what a
    real run would do; the Alpaca legacy adoption is skipped (#2508 round 2: a dry
    run that refreshed rows while legacy rows awaited adoption created duplicates
    under the new label). With ``write=True`` and
    ``close=False`` (the default: unarmed) each absent row is STAMPED
    ``extras.absent_at_broker`` and keeps its quantity, so the page can say "N
    absent at broker" before anyone arms the close. With ``close=True`` (armed by
    the operator) the row is closed: both quantities and bases go to 0, the
    pre-close values stay in the stamp, and the mark columns are left as they
    were. Nothing is ever deleted.

    ``confirm_empty`` maps an account to the number of open rows the operator
    reviewed (``--confirm-empty ACCOUNT=N``) for an EMPTY broker snapshot. Without
    it an empty snapshot closes nothing: a client error path that yields ``[]`` and
    a genuinely flat account look identical, and only the operator can tell them
    apart. It acts only when this run's open rows number exactly N, and then it is
    also a confirmed bulk close; any other count is refused like no confirmation.

    ``confirm_bulk`` maps an account to the number of absent rows the operator
    reviewed in a dry run (``--confirm-bulk ACCOUNT=N``). Without it, closes past
    :func:`bulk_close_limit` within :data:`BULK_WINDOW` are held: the run stamps
    the rows (``held: bulk``) and closes none. With it, the run closes its absent
    rows only when it finds exactly N; any other count holds every one of them
    (``held: confirm_mismatch``), because the broker's answer is not the one the
    operator reviewed.
    """

    write: bool = True
    close: bool = False
    confirm_empty: Mapping[str, int] = field(default_factory=dict)
    confirm_bulk: Mapping[str, int] = field(default_factory=dict)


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
        rows_would_update / rows_would_insert: under ``--dry-run`` (nothing is
            written), the reported positions a real run would refresh: those
            with an open row read before the fetch, and those without one (a
            new row, or a closed one reopened).
        rows_orphaned: ledger rows the broker did NOT report — these
            either represent positions Sibyl thinks it has but the
            broker disagrees (real drift), or stale closed positions.
        absent: from a broker reconciler, one entry per such row: its id,
            quantity, mark, value and the ``action`` taken (``closed``,
            ``marked``, ``held_bulk``, ``held_confirm_mismatch``,
            ``refused_empty``, ``would_close``, ``would_hold_bulk``,
            ``would_hold_confirm_mismatch``, or ``skipped_changed`` when another
            writer touched the row during the run).
        absent_accounts: per account the absent pass judged: its open rows
            read before the fetch, how many were absent, the closes already in
            the rolling window (read only where the bulk limit applies, else 0),
            the window's bulk limit (of the rows open at the window's start
            where the window was read, else of the open rows), the operator's
            confirmed count (or None), whether an empty answer was refused, and
            the hold (``bulk``, ``confirm_mismatch`` or None).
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
    rows_would_update: int = 0
    rows_would_insert: int = 0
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
            "rows_would_update": self.rows_would_update,
            "rows_would_insert": self.rows_would_insert,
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
    #: True when ``absent_policy.write=False`` makes the whole run read-only for the
    #: ledger (Public, Alpaca). ``--dry-run`` skips every other reconciler.
    dry_run_read_only: bool = False

    @abc.abstractmethod
    def reconcile(self) -> ReconcilerResult:
        """Run one reconciliation pass. Must not raise on broker errors;
        capture them in ``ReconcilerResult.errors`` and return."""
        raise NotImplementedError

    def cash_balances(self) -> list[tuple[str, str, int]]:
        """Optional: current uninvested cash as ``(account, broker, cash_cents)``.

        Opt-in (default: none) so the balances refresh (dashboard audit H3/M3)
        only queries brokers that implement it. A reconciler may own several
        accounts (paper books) → returns a list. Like :meth:`reconcile` it never
        breaks the reconcile job: it raises nothing but :class:`CashReadError`,
        which names an account whose cash it could not read (the cash pass writes
        nothing for it, so the row stays as it was, and records a run error).
        Returning ``[]`` on a broker error leaves the row stale SILENTLY; Kalshi's
        still does."""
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
        for contract_id in snapshot.flat:
            logger.info("%s: %s listed at quantity 0: not a holding", account, contract_id)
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

    def _closes_in_window(self, ledger: Any, account: str, ts: datetime) -> int:
        """How many of ``account``'s rows an absent close closed within :data:`BULK_WINDOW`
        before ``ts`` (#2508 round 2), from the ``closed_at`` of their stamps. A
        ``closed_at`` that does not parse raises: the pass then judges nothing."""
        since = ts - BULK_WINDOW
        return sum(
            1
            for closed_at in ledger.absent_close_times(account=account)
            if datetime.fromisoformat(closed_at) > since
        )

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
        holdings the parse dropped included. What it does per row is
        :class:`AbsentPolicy`'s; every row is listed in ``result.absent``.

        - An empty ``seen`` is the empty snapshot. It acts only when
          ``absent_policy.confirm_empty`` names the account with exactly this
          run's number of open rows; otherwise it is refused.
        - Without ``confirm_bulk`` for the account, the closes are held when this
          run's absent rows plus the account's closes within :data:`BULK_WINDOW`
          exceed :func:`bulk_close_limit` of the rows open at the window's start:
          those closes plus the open rows created by then (#2508 round 3: a row
          created inside the window was not open at its start; one with no
          ``created_at`` is not shown to have been).
        - With ``confirm_bulk`` the absent rows close only when they number
          exactly the operator's N; any other count holds every one of them.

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
            n = len(absent)
            recent = 0  # read only where the bulk limit applies
            start = len(before)  # the rows open at the window's start, idem
            hold: str | None = None
            if not seen:
                confirmed = policy.confirm_empty.get(account)
                refused = confirmed != n
            else:
                confirmed = policy.confirm_bulk.get(account)
                refused = False
                if confirmed is None:
                    if absent:
                        recent = self._closes_in_window(ledger, account, ts)
                        since = ts - BULK_WINDOW
                        start = recent + sum(
                            1 for p in before if p.created_at is not None and p.created_at <= since
                        )
                    if recent + n > bulk_close_limit(start):
                        hold = "bulk"
                elif confirmed != n:
                    hold = "confirm_mismatch"
            limit = bulk_close_limit(start)
            result.absent_accounts[account] = {
                "open_rows": len(before),
                "absent": n,
                "closed_in_window": recent,
                "bulk_limit": limit,
                "confirmed": confirmed,
                "refused_empty": refused,
                "hold": hold,
            }
            if refused and absent:
                logger.warning(
                    "%s: the broker reported 0 positions against %d open ledger rows; closing "
                    "none (the operator confirms a flat account with --confirm-empty %s=%d%s)",
                    account,
                    n,
                    account,
                    n,
                    "" if confirmed is None else f"; {confirmed} was confirmed",
                )
            if hold == "bulk" and policy.close:
                logger.warning(
                    "%s: %d absent at the broker plus %d closed in the last %s is over the "
                    "bulk limit %d of the %d rows open at the window's start; closing none "
                    "(review a --dry-run, then --confirm-bulk %s=%d)",
                    account,
                    n,
                    recent,
                    _WINDOW_TEXT,
                    limit,
                    start,
                    account,
                    n,
                )
            if hold == "confirm_mismatch" and policy.close:
                logger.warning(
                    "%s: --confirm-bulk %s=%s was reviewed, but this run finds %d absent; "
                    "closing none (the broker's answer is not the one reviewed)",
                    account,
                    account,
                    confirmed,
                    n,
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
        self, ledger: Any, p: Any, account: str, ts: datetime, refused: bool, hold: str | None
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
            "value_cents": (
                None
                if p.mark_cents is None
                else position_value_cents(p.side, p.mark_cents, p.local_qty)
            ),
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
            entry["action"] = f"would_hold_{hold}" if hold else "would_close"
        elif policy.close and hold:
            entry["action"], stamp["held"] = f"held_{hold}", hold
        elif policy.close:
            entry["action"] = "closed"
            stamp.update(
                closed_at=_clock().isoformat(),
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
