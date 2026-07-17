"""Broker cash-balance ledger (dashboard audit H3/M3).

The parallel cash side of :mod:`sibyl.positions.ledger`: that table holds what's
*held*, this one holds the *uninvested cash* per ``(account, broker)`` so the
Positions page can show "what's in each account" without a live broker round-trip.
A reconciler calls each client's ``get_balance_cents()`` and UPSERTs the reading
here (migration 034). Thin CRUD; all money in cents.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sibyl.db import get_db

logger = logging.getLogger(__name__)

# Mirror positions_ledger.VALID_BROKERS (kept local so the two ledgers don't
# import each other; the migration CHECK constraint is the real guard).
VALID_BROKERS = frozenset(
    {"alpaca", "kalshi", "polymarket", "kraken", "bybit", "paper", "ibkr", "public"}
)


@dataclass
class BalanceRow:
    """One row of ``broker_balances`` after deserialization."""

    account: str
    broker: str
    cash_cents: int
    reconciled_ts: datetime
    version: int
    extras: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "account": self.account,
            "broker": self.broker,
            "cash_cents": self.cash_cents,
            "reconciled_ts": self.reconciled_ts.isoformat() if self.reconciled_ts else None,
            "version": self.version,
            "extras": self.extras,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class BalancesLedger:
    """Thin CRUD wrapper around the ``broker_balances`` table."""

    def __init__(self) -> None:
        self._db = get_db()

    def upsert(
        self,
        *,
        account: str,
        broker: str,
        cash_cents: int,
        extras: dict[str, Any] | None = None,
    ) -> int:
        """UPSERT a cash reading for ``(account, broker)``; returns the new version.

        On conflict the cash + timestamp are overwritten and ``version`` bumped;
        ``extras`` is merged into the existing JSONB (not replaced).
        """
        if broker not in VALID_BROKERS:
            raise ValueError(f"unknown broker {broker!r}; expected one of {sorted(VALID_BROKERS)}")
        if not account:
            raise ValueError("account must be non-empty")
        now = datetime.now(UTC)
        extras_json = json.dumps(extras or {})
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO broker_balances (account, broker, cash_cents, reconciled_ts,
                                             version, extras)
                VALUES (%s, %s, %s, %s, 0, %s::jsonb)
                ON CONFLICT (account, broker) DO UPDATE SET
                    cash_cents    = EXCLUDED.cash_cents,
                    reconciled_ts = EXCLUDED.reconciled_ts,
                    version       = broker_balances.version + 1,
                    extras        = broker_balances.extras || EXCLUDED.extras
                RETURNING version
                """,
                (account, broker, int(cash_cents), now, extras_json),
            )
            row = cur.fetchone()
            return int(row[0]) if row else 0

    def reassign_account(self, *, old_account: str, new_account: str) -> tuple[int, int]:
        """Re-key balance rows from ``old_account`` to ``new_account``.

        Cash-side twin of ``PositionsLedger.reassign_account`` (2026-07-17
        RC-1 legacy-prefix adoption): the Alpaca account label became
        realness-derived, and UPSERTs target ``(account, broker)`` (UNIQUE,
        migration 034), so a reading written under the retired label would
        otherwise sit frozen — still folded into nav.py's ``live:`` cash.

        Collision rule: if ``(new_account, broker)`` already has a reading,
        the legacy row's cash is zeroed — never summed — and a warning
        logged. Idempotent: the ``<> 0`` guard skips already-zeroed legacy
        rows, so the steady state returns ``(0, 0)`` and logs nothing.

        Returns ``(n_moved, n_collisions_zeroed)``.
        """
        if old_account == new_account:
            return (0, 0)
        with self._db.transaction() as conn, conn.cursor() as cur:
            # Move: only rows with no counterpart under the new key, so the
            # UNIQUE(account, broker) constraint can't be violated.
            cur.execute(
                """
                UPDATE broker_balances SET
                    account = %s,
                    version = version + 1
                WHERE account = %s
                  AND NOT EXISTS (
                      SELECT 1 FROM broker_balances b2
                      WHERE b2.account = %s
                        AND b2.broker = broker_balances.broker
                  )
                """,
                (new_account, old_account, new_account),
            )
            moved = int(cur.rowcount or 0)
            # Collisions: the new key already has a (fresher) reading — zero
            # the legacy cash rather than merging two eras of money.
            cur.execute(
                """
                UPDATE broker_balances SET
                    cash_cents = 0,
                    version = version + 1
                WHERE account = %s AND cash_cents <> 0
                RETURNING broker
                """,
                (old_account,),
            )
            collided = cur.fetchall() or []
        for (broker,) in collided:
            logger.warning(
                "broker_balances: %s already has a %s reading — zeroed the "
                "legacy %s row instead of merging (adoption collision)",
                new_account,
                broker,
                old_account,
            )
        return (moved, len(collided))

    def snapshot(self, *, account: str | None = None) -> list[BalanceRow]:
        """Read all balance rows, newest-reconciled first. Filter by ``account``."""
        where = "WHERE account = %s" if account else ""
        params: tuple[Any, ...] = (account,) if account else ()
        with self._db.transaction() as conn, conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT account, broker, cash_cents, reconciled_ts, version, extras, created_at
                FROM broker_balances {where}
                ORDER BY reconciled_ts DESC, account ASC
                """,
                params,
            )
            rows = cur.fetchall()
        out: list[BalanceRow] = []
        for r in rows:
            extras = r[5] if isinstance(r[5], dict) else (json.loads(r[5]) if r[5] else {})
            out.append(
                BalanceRow(
                    account=r[0],
                    broker=r[1],
                    cash_cents=int(r[2]),
                    reconciled_ts=r[3],
                    version=int(r[4]),
                    extras=extras,
                    created_at=r[6],
                )
            )
        return out
