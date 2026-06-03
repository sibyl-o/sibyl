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
