"""Add broker_balances table (dashboard audit H3/M3 — account cash).

Revision ID: 034
Revises: 033
Create Date: 2026-06-02

The dashboard money-truth audit left one gap after positions + marks landed: the
Positions page shows what's *held* and what it's *worth*, but not the **uninvested
cash** in each account. "What's in each account" isn't complete without it. All six
broker clients already expose ``async get_balance_cents()``; this table is where a
reconciler parks the latest reading so the dashboard can render a per-account cash
row without a live broker round-trip on every page load.

One row per ``(account, broker)`` — UPSERT on that key, ``version`` bumped each
write, ``reconciled_ts`` ages the reading. Additive + isolated: no existing table
or writer is touched; the positions ledger stays the source of truth for holdings,
this is the parallel cash side.
"""

from __future__ import annotations

from alembic import op

revision: str = "034"
down_revision: str | None = "033"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS broker_balances (
            id            BIGSERIAL PRIMARY KEY,
            account       TEXT NOT NULL,
            broker        TEXT NOT NULL,
            cash_cents    BIGINT NOT NULL,
            reconciled_ts TIMESTAMPTZ NOT NULL,
            version       INTEGER NOT NULL DEFAULT 0,
            extras        JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT broker_balances_account_broker_uniq UNIQUE (account, broker),
            CONSTRAINT broker_balances_broker_chk CHECK (
                broker IN ('alpaca','kalshi','polymarket','kraken','bybit','paper','ibkr','public')
            )
        )
        """
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_broker_balances_account ON broker_balances (account)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS broker_balances")
