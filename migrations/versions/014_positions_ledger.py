"""Unified positions ledger.

Revision ID: 014
Revises: 013
Create Date: 2026-05-04

Introduces ``positions_ledger`` as the single canonical source of truth for
"where am I" across every domain and broker. Existing per-domain JSON state
files and ``paper_trading_positions`` continue to be authoritative until the
dual-write + cutover phases (Phase 1.6 / 1.7) — this migration only creates
the new table and supporting indexes.

Schema notes:

- One row per logical position keyed by ``(account, contract_id, side)``.
  ``account`` distinguishes paper from live for the same domain
  (e.g. ``paper:equities`` vs ``live:equities-alpaca``) so a single row can't
  cross those boundaries.
- ``local_*`` columns hold what Sibyl thinks it has (written by paper traders
  + the trade emitter). ``broker_*`` columns hold what the broker reports
  (written by the per-broker reconcilers in Phase 1.4); NULL until first
  reconcile.
- ``drift_qty`` and ``drift_cents`` are STORED generated columns so Phase 1.5
  drift-halt queries can use a partial index instead of a full table scan.
- ``version`` enables optimistic concurrency control: writers UPDATE WHERE
  version = previous_version, retry on miss.
- Closed positions (qty=0 on both sides) stay in the table — they're history
  and the ``open_positions_idx`` filters them out for hot reads.
"""

from __future__ import annotations

from alembic import op

revision: str = "014"
down_revision: str | None = "013"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS positions_ledger (
            id                      BIGSERIAL PRIMARY KEY,

            -- Identity
            domain                  TEXT NOT NULL,
            account                 TEXT NOT NULL,
            broker                  TEXT NOT NULL,
            contract_id             TEXT NOT NULL,
            side                    TEXT NOT NULL,

            -- Local truth (what Sibyl believes it holds)
            local_qty               INTEGER NOT NULL DEFAULT 0,
            local_basis_cents       BIGINT  NOT NULL DEFAULT 0,
            local_updated_ts        TIMESTAMPTZ NOT NULL DEFAULT now(),
            local_source            TEXT NOT NULL DEFAULT 'unknown',

            -- Broker truth (what the broker reports). NULL = never reconciled.
            broker_qty              INTEGER,
            broker_basis_cents      BIGINT,
            broker_reconciled_ts    TIMESTAMPTZ,

            -- Drift = local - broker (NULL broker_qty → drift = 0 by treating
            -- broker as equal-to-local, so unreconciled rows don't trip alerts).
            drift_qty               INTEGER GENERATED ALWAYS AS
                (local_qty - COALESCE(broker_qty, local_qty)) STORED,
            drift_cents             BIGINT  GENERATED ALWAYS AS
                (local_basis_cents - COALESCE(broker_basis_cents, local_basis_cents)) STORED,

            -- Optimistic concurrency.
            version                 INTEGER NOT NULL DEFAULT 0,

            -- Broker-specific overflow (Polymarket market_id, Kalshi event_ticker,
            -- Alpaca asset_id, etc).
            extras                  JSONB NOT NULL DEFAULT '{}'::jsonb,

            created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),

            UNIQUE (account, contract_id, side),

            CHECK (side IN ('YES','NO','BUY','SELL','LONG','SHORT')),
            CHECK (broker IN ('alpaca','kalshi','polymarket','kraken','bybit','paper')),
            CHECK (local_qty >= 0),
            CHECK (broker_qty IS NULL OR broker_qty >= 0)
        )
    """)

    # Hot-path index: open positions only. Partial index keeps it small.
    op.execute("""
        CREATE INDEX IF NOT EXISTS positions_ledger_open_idx
            ON positions_ledger (account, contract_id)
            WHERE local_qty > 0 OR broker_qty > 0
    """)

    # Per-domain rollups (dashboard).
    op.execute("""
        CREATE INDEX IF NOT EXISTS positions_ledger_domain_idx
            ON positions_ledger (domain)
    """)

    # Drift-halt queries — partial index over rows where drift is non-zero.
    op.execute("""
        CREATE INDEX IF NOT EXISTS positions_ledger_drift_idx
            ON positions_ledger (account, contract_id)
            WHERE drift_qty <> 0 OR drift_cents <> 0
    """)

    # Reconciler latency monitoring — find rows that haven't reconciled recently.
    op.execute("""
        CREATE INDEX IF NOT EXISTS positions_ledger_reconciled_ts_idx
            ON positions_ledger (broker_reconciled_ts NULLS FIRST)
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS positions_ledger")
