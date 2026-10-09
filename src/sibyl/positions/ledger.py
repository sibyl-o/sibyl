"""Unified positions ledger — thin CRUD wrapper around ``positions_ledger``.

This is the single canonical truth for "where am I" across every domain
and broker. Schema lives in migration 014.

Conventions:

* ``account`` distinguishes paper from live for the same domain
  (e.g. ``"paper:equities"`` vs ``"live:equities-alpaca"``). One row per
  ``(account, contract_id, side)``.
* ``local_*`` columns are written by paper traders + the trade emitter —
  what Sibyl thinks it has.
* ``broker_*`` columns are written by per-broker reconcilers — what the
  broker reports. NULL until the first reconcile, in which case
  ``drift_qty`` / ``drift_cents`` are 0 by definition (the generated
  columns COALESCE broker_qty back to local_qty when NULL).
* ``version`` exists for optimistic concurrency control. It increments
  on every UPSERT. Callers that need CAS-style writes pass
  ``expected_version=<int>`` to :meth:`PositionsLedger.upsert`; the UPDATE
  is gated on ``version = expected_version`` so a write racing another
  writer is a no-op. The return becomes ``(cas_ok, version)`` when
  ``expected_version`` is given; the plain-``int`` return is unchanged for
  all existing callers.

Usage::

    >>> from sibyl.positions import PositionsLedger
    >>> ledger = PositionsLedger()
    >>> ledger.upsert(
    ...     domain="equities", account="paper:equities", broker="paper",
    ...     contract_id="AAPL", side="BUY",
    ...     local_qty=10, local_basis_cents=18500,
    ...     source="paper_equities.py",
    ... )
    1
    >>> ledger.snapshot(domain="equities")
    [Position(...)]
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)


VALID_BROKERS = frozenset(
    {"alpaca", "kalshi", "polymarket", "kraken", "bybit", "paper", "ibkr", "public"}
)
VALID_SIDES = frozenset({"YES", "NO", "BUY", "SELL", "LONG", "SHORT"})

#: Sides whose row holds a SHORT position (#2509). A short row stores a positive
#: quantity and a positive basis (the credit received); the sign is in the side.
#: AlpacaClient.get_positions abs()es Alpaca's negative qty and maps ``short`` to
#: SELL with an unsigned avg_entry and current_price; Public and IBKR do the same.
#: ``markets.base.Position.unrealized_pnl_cents`` prices SELL as short too.
SHORT_SIDES = frozenset({"SELL", "SHORT"})


def _is_short(side: str) -> bool:
    """``side`` as a row stores it ("SELL") or as ``markets.base.Side``, a StrEnum whose
    value is lower case ("sell"): either is short (#2509 round 1)."""
    return str(side).upper() in SHORT_SIDES


def position_value_cents(side: str, mark_cents: int, qty: int) -> int:
    """Market value of ``qty`` units marked at ``mark_cents``: a short leg's is negative."""
    value = mark_cents * qty
    return -value if _is_short(side) else value


def position_unrealized_cents(side: str, mark_cents: int, qty: int, basis_cents: int) -> int:
    """Long: value less the cost paid. Short: the credit received less the cost to close."""
    value = position_value_cents(side, mark_cents, qty)
    return basis_cents + value if _is_short(side) else value - basis_cents


# Serializes account adoption across processes (merge-gate 2026-07-17 A): a
# manual positions_reconcile.py run can overlap the 10-min timer, and two
# racing opposite-direction adoptions could otherwise each zero the other's
# source rows (each side's NOT EXISTS seeing the other's pre-move state).
# SAME literal in balances.py — the two ledgers deliberately don't import
# each other, and sharing the key serializes adoption across both tables.
_ADOPTION_LOCK_KEY = "sibyl-alpaca-adoption"


@dataclass
class Position:
    """A row in the ``positions_ledger`` table, post-deserialization."""

    id: int
    domain: str
    account: str
    broker: str
    contract_id: str
    side: str
    local_qty: int
    local_basis_cents: int
    local_updated_ts: datetime
    local_source: str
    broker_qty: int | None
    broker_basis_cents: int | None
    broker_reconciled_ts: datetime | None
    drift_qty: int
    drift_cents: int
    version: int
    extras: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None
    # Current per-unit mark (mid) in cents + when it was fetched. NULL = unmarked
    # (dashboard audit C1). market_value/unrealized are derived from it in to_dict.
    mark_cents: int | None = None
    mark_ts: datetime | None = None

    @classmethod
    def from_row(cls, row: tuple[Any, ...]) -> Position:
        """Build from a SELECT row using :data:`_COLUMNS` order."""
        return cls(
            id=row[0],
            domain=row[1],
            account=row[2],
            broker=row[3],
            contract_id=row[4],
            side=row[5],
            local_qty=row[6],
            local_basis_cents=row[7],
            local_updated_ts=row[8],
            local_source=row[9],
            broker_qty=row[10],
            broker_basis_cents=row[11],
            broker_reconciled_ts=row[12],
            drift_qty=row[13],
            drift_cents=row[14],
            version=row[15],
            extras=row[16] if isinstance(row[16], dict) else json.loads(row[16] or "{}"),
            created_at=row[17],
            mark_cents=row[18] if len(row) > 18 else None,
            mark_ts=row[19] if len(row) > 19 else None,
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe serialization for API responses."""
        return {
            "id": self.id,
            "domain": self.domain,
            "account": self.account,
            "broker": self.broker,
            "contract_id": self.contract_id,
            "side": self.side,
            "local_qty": self.local_qty,
            "local_basis_cents": self.local_basis_cents,
            "local_updated_ts": (
                self.local_updated_ts.isoformat() if self.local_updated_ts else None
            ),
            "local_source": self.local_source,
            "broker_qty": self.broker_qty,
            "broker_basis_cents": self.broker_basis_cents,
            "broker_reconciled_ts": (
                self.broker_reconciled_ts.isoformat() if self.broker_reconciled_ts else None
            ),
            "drift_qty": self.drift_qty,
            "drift_cents": self.drift_cents,
            "version": self.version,
            "extras": self.extras,
            # Current mark + derived market value / unrealized P&L (audit C1).
            # market_value = ±mark × local_qty, negative for a short leg (#2509);
            # None when the row is unmarked, so the dashboard renders "—" rather
            # than a fabricated value.
            "mark_cents": self.mark_cents,
            "mark_ts": self.mark_ts.isoformat() if self.mark_ts else None,
            "market_value_cents": (
                position_value_cents(self.side, self.mark_cents, self.local_qty)
                if self.mark_cents is not None
                else None
            ),
            "unrealized_pnl_cents": (
                position_unrealized_cents(
                    self.side, self.mark_cents, self.local_qty, self.local_basis_cents
                )
                if self.mark_cents is not None
                else None
            ),
        }


_COLUMNS = (
    "id, domain, account, broker, contract_id, side, "
    "local_qty, local_basis_cents, local_updated_ts, local_source, "
    "broker_qty, broker_basis_cents, broker_reconciled_ts, "
    "drift_qty, drift_cents, version, extras, created_at, "
    "mark_cents, mark_ts"
)


class PositionsLedger:
    """Thin CRUD wrapper around the ``positions_ledger`` table."""

    def __init__(self) -> None:
        self._db = get_db()

    # ── writes ─────────────────────────────────────────────────────────

    def upsert(
        self,
        *,
        domain: str,
        account: str,
        broker: str,
        contract_id: str,
        side: str,
        local_qty: int,
        local_basis_cents: int,
        source: str,
        extras: dict[str, Any] | None = None,
        expected_version: int | None = None,
    ) -> int | tuple[bool, int]:
        """UPSERT a position from a local writer.

        On conflict (same account+contract+side already exists) the local
        columns are overwritten and ``version`` is incremented. ``extras``
        is *merged* into the existing JSONB rather than replaced — callers
        can carry broker-specific overflow without clobbering each other.

        Returns the new ``version`` (an ``int``) when ``expected_version`` is
        ``None`` (the default — all existing callers, unchanged).

        When ``expected_version`` is supplied, this is an optimistic-concurrency
        (compare-and-set) write: the UPDATE only fires if the row's current
        ``version`` equals ``expected_version``, so a write racing another
        writer becomes a no-op instead of silently clobbering it (D13). Returns
        ``(cas_ok, version)``: ``(True, new_version)`` on success, or
        ``(False, current_version)`` if the version had moved on (``-1`` if the
        row vanished entirely). Note: a CAS write to a *non-existent* row still
        inserts (there is nothing to lose) and reports success.
        """
        if broker not in VALID_BROKERS:
            raise ValueError(f"unknown broker {broker!r}; expected one of {sorted(VALID_BROKERS)}")
        if side not in VALID_SIDES:
            raise ValueError(f"unknown side {side!r}; expected one of {sorted(VALID_SIDES)}")
        if local_qty < 0:
            raise ValueError(f"local_qty must be >= 0, got {local_qty}")
        if not source:
            raise ValueError("source must be non-empty (use a stable identifier for the writer)")

        params: list[Any] = [
            domain,
            account,
            broker,
            contract_id,
            side,
            local_qty,
            local_basis_cents,
            source,
            json.dumps(extras or {}),
        ]
        # CAS path gates the UPDATE on the caller's expected version so a stale
        # writer's UPDATE matches no rows (the INSERT path is unaffected — a
        # brand-new row has nothing to clobber).
        cas_predicate = ""
        if expected_version is not None:
            cas_predicate = "WHERE positions_ledger.version = %s"
            params.append(expected_version)

        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO positions_ledger (
                    domain, account, broker, contract_id, side,
                    local_qty, local_basis_cents, local_source, extras
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (account, contract_id, side) DO UPDATE SET
                    local_qty = EXCLUDED.local_qty,
                    local_basis_cents = EXCLUDED.local_basis_cents,
                    local_updated_ts = now(),
                    local_source = EXCLUDED.local_source,
                    extras = positions_ledger.extras || EXCLUDED.extras,
                    version = positions_ledger.version + 1
                {cas_predicate}
                RETURNING version
                """,
                tuple(params),
            )
            row = cur.fetchone()
            if expected_version is None:
                return int(row[0])
            # CAS: no RETURNING row means the version-gated UPDATE matched
            # nothing (someone else wrote first). Report the current version.
            if row is not None:
                return (True, int(row[0]))
            cur.execute(
                """
                SELECT version FROM positions_ledger
                WHERE account = %s AND contract_id = %s AND side = %s
                """,
                (account, contract_id, side),
            )
            cur_row = cur.fetchone()
            return (False, int(cur_row[0]) if cur_row is not None else -1)

    def apply_broker_truth(
        self,
        *,
        account: str,
        contract_id: str,
        side: str,
        broker_qty: int,
        broker_basis_cents: int,
        ts: datetime | None = None,
    ) -> bool:
        """Update broker-truth columns from a reconciler. Returns True iff a row exists.

        If no row exists yet (the broker reports a position Sibyl doesn't
        know about), returns False — the reconciler should follow up by
        UPSERTing a synthetic local row representing "broker says this exists".
        That logic is the reconciler's responsibility, not the ledger's.
        """
        if side not in VALID_SIDES:
            raise ValueError(f"unknown side {side!r}; expected one of {sorted(VALID_SIDES)}")
        if broker_qty < 0:
            raise ValueError(f"broker_qty must be >= 0, got {broker_qty}")
        ts = ts or datetime.now(UTC)
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE positions_ledger SET
                    broker_qty = %s,
                    broker_basis_cents = %s,
                    broker_reconciled_ts = %s
                WHERE account = %s AND contract_id = %s AND side = %s
                """,
                (broker_qty, broker_basis_cents, ts, account, contract_id, side),
            )
            return bool(cur.rowcount > 0)

    def apply_mark(
        self,
        *,
        account: str,
        contract_id: str,
        side: str,
        mark_cents: int,
        ts: datetime | None = None,
    ) -> bool:
        """Update the current per-unit mark (mid) for a position. Returns True iff
        a row exists (dashboard audit C1).

        Marks refresh independently of qty/basis — a reconcile may re-price an
        unchanged position — so this is a separate UPDATE rather than folded into
        :meth:`upsert`/:meth:`apply_broker_truth`. ``mark_cents`` is per-unit; the
        read path derives ``market_value = mark_cents × local_qty``. Fail-soft at
        the caller: a reconciler that can't fetch a price simply doesn't call this,
        leaving the row unmarked (NULL) rather than fabricating a value.
        """
        if side not in VALID_SIDES:
            raise ValueError(f"unknown side {side!r}; expected one of {sorted(VALID_SIDES)}")
        ts = ts or datetime.now(UTC)
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE positions_ledger SET
                    mark_cents = %s,
                    mark_ts = %s
                WHERE account = %s AND contract_id = %s AND side = %s
                """,
                (int(mark_cents), ts, account, contract_id, side),
            )
            return bool(cur.rowcount > 0)

    def merge_extras(
        self,
        *,
        account: str,
        contract_id: str,
        side: str,
        extras: dict[str, Any],
        expected_version: int | None = None,
    ) -> bool:
        """Merge ``extras`` into one row's JSONB, touching nothing else but ``version``.

        For an annotation such as a reconciler's ``absent_at_broker`` stamp
        (#2508): unlike :meth:`upsert` it leaves the quantities, the basis and
        ``local_updated_ts`` as they were. With ``expected_version`` the write is
        a compare-and-set: it lands only if no write has bumped the row's version
        since the caller read it. Returns True iff a row was written.
        """
        cas_predicate = "" if expected_version is None else "AND version = %s"
        params: tuple[Any, ...] = (json.dumps(extras), account, contract_id, side)
        if expected_version is not None:
            params += (expected_version,)
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE positions_ledger SET
                    extras = positions_ledger.extras || %s::jsonb,
                    version = positions_ledger.version + 1
                WHERE account = %s AND contract_id = %s AND side = %s
                {cas_predicate}
                """,
                params,
            )
            return bool(cur.rowcount > 0)

    def close_absent(
        self,
        *,
        account: str,
        contract_id: str,
        side: str,
        source: str,
        extras: dict[str, Any],
        ts: datetime,
        expected_version: int,
    ) -> bool:
        """Close one row in place, in ONE statement, iff its version is still ``expected_version``.

        The positions reconcilers' close of a row the broker no longer reports
        (#2508). Both quantity/basis pairs go to 0, ``broker_reconciled_ts`` is
        ``ts``, ``extras`` (the stamp holding the pre-close values) is merged, and
        the mark columns are left as they were. One UPDATE: there is no state in
        which the local half is closed and the broker half is not, so a retry
        after a failure reads the row exactly as it was.

        The version gate is the concurrency guard: a row any writer touched after
        the caller's read (a concurrent reconcile confirming it, a trade) is not
        closed. Returns True iff the row was closed.
        """
        if side not in VALID_SIDES:
            raise ValueError(f"unknown side {side!r}; expected one of {sorted(VALID_SIDES)}")
        if not source:
            raise ValueError("source must be non-empty (use a stable identifier for the writer)")
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE positions_ledger SET
                    local_qty = 0,
                    local_basis_cents = 0,
                    local_updated_ts = now(),
                    local_source = %s,
                    broker_qty = 0,
                    broker_basis_cents = 0,
                    broker_reconciled_ts = %s,
                    extras = positions_ledger.extras || %s::jsonb,
                    version = positions_ledger.version + 1
                WHERE account = %s AND contract_id = %s AND side = %s
                  AND version = %s
                """,
                (source, ts, json.dumps(extras), account, contract_id, side, expected_version),
            )
            return bool(cur.rowcount > 0)

    def close(
        self,
        *,
        domain: str,
        account: str,
        broker: str,
        contract_id: str,
        side: str,
        source: str,
    ) -> int:
        """Convenience: zero out local quantity for a closed position.

        Keeps the row in the table (history) — drift detection still works
        if the broker hasn't yet acknowledged the close.
        """
        # No expected_version → upsert returns a plain int (the CAS tuple is
        # only returned when expected_version is supplied).
        version = self.upsert(
            domain=domain,
            account=account,
            broker=broker,
            contract_id=contract_id,
            side=side,
            local_qty=0,
            local_basis_cents=0,
            source=source,
        )
        assert isinstance(version, int)  # default path; narrows the union for mypy
        return version

    def reassign_account(
        self, *, old_account: str, new_account: str
    ) -> tuple[int, int, list[tuple[int, int, str, str]]]:
        """Re-key every row under ``old_account`` to ``new_account``.

        Legacy-prefix adoption (2026-07-17 RC-1 follow-up): the Alpaca account
        label became realness-derived (``live:`` vs ``broker-paper:``), and
        because every write targets the composite key ``(account, contract_id,
        side)`` (UNIQUE, migration 014), rows written under the retired label
        would otherwise never be touched again — frozen forever, and still
        counted by any account-prefix consumer (nav.py's ``live:`` fold).
        This moves them under the current label in one pass.

        Collision rule: if a row already exists under ``(new_account,
        contract_id, side)``, the legacy row is NOT merged into it — position
        quantities from two eras must never be summed. The legacy row is
        closed (zeroed) in place under its old key with its pre-zero amounts
        logged (audit trail — history reconstructable from logs); adoption
        normally runs before any new-key rows exist, so a collision means
        something odd happened. Be loud, stay safe.

        Concurrency: the transaction FIRST takes ``pg_advisory_xact_lock``
        on a stable key, so a manual reconcile overlapping the timer (or two
        opposite-direction adoptions during an env flap) serializes instead
        of each zeroing the other's source rows mid-flight.

        Scar hygiene: all-zero rows under EITHER account are DELETED before
        the move. A $0 collision scar left under the TARGET key would satisfy
        the bare NOT EXISTS on a later flip-back and BLOCK the move — the
        real source rows would then fall through to the close and be
        destroyed. Scars carry no money; deleting them keeps the move guard
        truthful. (Supersedes the earlier keep-the-$0-scar position — data
        integrity wins over history cosmetics.) A row a positions reconciler
        CLOSED as absent at the broker (#2508) is all-zero too, but it is not a
        scar: its ``extras.absent_at_broker`` stamp is the only record of the
        pre-close quantities, so a row carrying a non-null stamp is never
        deleted.

        Held collisions (#2508 round 2): such a stamped row under the target key
        still blocks a legacy row's move, and zeroing the OPEN legacy row there
        would close the position under both labels while the broker may still
        hold it (a sub-share answer writes nothing that would reopen it). So a
        legacy row whose target row carries a stamp OBJECT is not
        collision-closed: both rows are left as they are, and an ERROR names both
        ids for the operator. It stays under the legacy label (and is logged
        again every run) until the operator resolves it. The held pairs are also
        returned (round 3), so the caller can make each one a run error.

        Idempotent: steady state returns ``(0, 0, [])`` and logs nothing.

        Returns ``(n_moved, n_collisions_closed, held)``: ``held`` lists each held
        collision as ``(legacy_id, target_id, contract_id, side)``, in neither count.
        """
        if old_account == new_account:
            return (0, 0, [])
        with self._db.transaction() as conn, conn.cursor() as cur:
            # Serialize adoption across processes (merge-gate A). xact lock —
            # released automatically at commit/rollback.
            cur.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                (_ADOPTION_LOCK_KEY,),
            )
            # Scar hygiene (merge-gate B) — see docstring. The key literal is
            # reconcilers.base.ABSENT_REASON (a unit test pins the two together).
            cur.execute(
                """
                DELETE FROM positions_ledger
                WHERE account IN (%s, %s)
                  AND local_qty = 0 AND local_basis_cents = 0
                  AND COALESCE(broker_qty, 0) = 0
                  AND COALESCE(broker_basis_cents, 0) = 0
                  AND COALESCE(jsonb_typeof(extras -> 'absent_at_broker'), 'null') = 'null'
                """,
                (old_account, new_account),
            )
            # Move: only rows with no counterpart under the new key, so the
            # UNIQUE(account, contract_id, side) constraint can't be violated.
            cur.execute(
                """
                UPDATE positions_ledger SET
                    account = %s,
                    version = version + 1
                WHERE account = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM positions_ledger p2
                      WHERE p2.account = %s
                        AND p2.contract_id = positions_ledger.contract_id
                        AND p2.side = positions_ledger.side
                  )
                """,
                (new_account, old_account, new_account),
            )
            moved = int(cur.rowcount or 0)
            # Collisions: whatever remains non-zero under the old key has a
            # counterpart under the new key. Close (zero) it — never merge —
            # unless that counterpart carries an absent_at_broker stamp: then
            # it is HELD (statement 4). The prev CTE snapshots the PRE-zero
            # amounts for the audit log (a bare RETURNING on UPDATE yields the
            # post-update zeros); the <> 0 guard is redundant after the scar
            # DELETE but kept as defense in depth.
            cur.execute(
                """
                WITH prev AS (
                    SELECT id, contract_id, side, local_qty, local_basis_cents,
                           broker_qty, broker_basis_cents
                    FROM positions_ledger
                    WHERE account = %s
                      AND (local_qty <> 0 OR local_basis_cents <> 0
                           OR COALESCE(broker_qty, 0) <> 0
                           OR COALESCE(broker_basis_cents, 0) <> 0)
                      AND NOT EXISTS (
                          SELECT 1 FROM positions_ledger t
                          WHERE t.account = %s
                            AND t.contract_id = positions_ledger.contract_id
                            AND t.side = positions_ledger.side
                            AND jsonb_typeof(t.extras -> 'absent_at_broker') = 'object'
                      )
                    FOR UPDATE
                )
                UPDATE positions_ledger SET
                    local_qty = 0,
                    local_basis_cents = 0,
                    broker_qty = 0,
                    broker_basis_cents = 0,
                    version = version + 1
                FROM prev
                WHERE positions_ledger.id = prev.id
                RETURNING prev.contract_id, prev.side, prev.local_qty,
                          prev.local_basis_cents, prev.broker_qty,
                          prev.broker_basis_cents
                """,
                (old_account, new_account),
            )
            collided = cur.fetchall() or []
            # The held collisions, for the operator: both ids.
            cur.execute(
                """
                SELECT o.id, t.id, o.contract_id, o.side, o.local_qty, o.broker_qty
                FROM positions_ledger o
                JOIN positions_ledger t
                  ON t.account = %s AND t.contract_id = o.contract_id AND t.side = o.side
                WHERE o.account = %s
                  AND (o.local_qty <> 0 OR o.local_basis_cents <> 0
                       OR COALESCE(o.broker_qty, 0) <> 0
                       OR COALESCE(o.broker_basis_cents, 0) <> 0)
                  AND jsonb_typeof(t.extras -> 'absent_at_broker') = 'object'
                """,
                (new_account, old_account),
            )
            held = cur.fetchall() or []
        for legacy_id, target_id, contract_id, side, lq, bq in held:
            logger.error(
                "positions_ledger: adoption HELD %s/%s for the operator: legacy row id=%s "
                "under %s is open (local_qty=%s broker_qty=%s) and target row id=%s under %s "
                "carries an absent_at_broker stamp; neither row was changed",
                contract_id,
                side,
                legacy_id,
                old_account,
                lq,
                bq,
                target_id,
                new_account,
            )
        for contract_id, side, lq, lb, bq, bb in collided:
            logger.warning(
                "positions_ledger: %s/%s already exists under %s — closed the "
                "legacy row under %s instead of merging (adoption collision; "
                "zeroed local_qty=%s local_basis_cents=%s broker_qty=%s "
                "broker_basis_cents=%s)",
                contract_id,
                side,
                new_account,
                old_account,
                lq,
                lb,
                bq,
                bb,
            )
        return (moved, len(collided), [(h[0], h[1], h[2], h[3]) for h in held])

    # ── reads ──────────────────────────────────────────────────────────

    def absent_close_times(self, *, account: str) -> list[str]:
        """The ``closed_at`` of every ``absent_at_broker`` stamp under ``account``, raw.

        The positions reconcilers count an account's closes within their rolling
        window from these (#2508 round 2); the window test is theirs. A row whose
        stamp has no ``closed_at`` (stamped but never closed) is not listed. The key
        literal is ``reconcilers.base.ABSENT_REASON`` (a unit test pins the two).
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT extras -> 'absent_at_broker' ->> 'closed_at'
                FROM positions_ledger
                WHERE account = %s
                  AND extras -> 'absent_at_broker' ->> 'closed_at' IS NOT NULL
                """,
                (account,),
            )
            return [str(r[0]) for r in cur.fetchall() or []]

    def has_rows(self, *, account: str) -> bool:
        """Whether ANY row, open or closed, sits under ``account``."""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT EXISTS (SELECT 1 FROM positions_ledger WHERE account = %s)",
                (account,),
            )
            row = cur.fetchone()
            return bool(row and row[0])

    def get(self, *, account: str, contract_id: str, side: str) -> Position | None:
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM positions_ledger "
                f"WHERE account = %s AND contract_id = %s AND side = %s",
                (account, contract_id, side),
            )
            row = cur.fetchone()
            return Position.from_row(row) if row else None

    def snapshot(
        self,
        *,
        domain: str | None = None,
        account: str | None = None,
        open_only: bool = True,
    ) -> list[Position]:
        """Return positions matching the given filters.

        ``open_only=True`` (default) excludes rows where both local_qty and
        broker_qty are zero — these are closed positions kept as history.
        Set False to query the whole ledger including closes.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if domain is not None:
            clauses.append("domain = %s")
            params.append(domain)
        if account is not None:
            clauses.append("account = %s")
            params.append(account)
        if open_only:
            clauses.append("(local_qty > 0 OR broker_qty > 0)")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM positions_ledger {where} "
                f"ORDER BY domain, account, contract_id, side",
                params,
            )
            return [Position.from_row(r) for r in cur.fetchall()]

    def drift_rows(
        self,
        *,
        threshold_qty: int = 0,
        threshold_cents: int = 0,
    ) -> list[Position]:
        """Return rows whose drift exceeds at least one threshold.

        Use ``threshold_qty=0, threshold_cents=0`` (defaults) to return
        every row with any drift. Phase 1.5 will wire this into a halt
        rule with operator-tunable thresholds.
        """
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT {_COLUMNS} FROM positions_ledger "
                f"WHERE ABS(drift_qty) > %s OR ABS(drift_cents) > %s "
                f"ORDER BY ABS(drift_cents) DESC, ABS(drift_qty) DESC",
                (threshold_qty, threshold_cents),
            )
            return [Position.from_row(r) for r in cur.fetchall()]
