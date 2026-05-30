"""Append-only paper-trading ledger event log (ADR-009 phase 2, shadow).

Revision ID: 028
Revises: 027
Create Date: 2026-05-30

The 2026-05-30 P&L audit found no canonical source of truth for paper money —
≥10 stores each accumulate independently off the same events. ADR-009's cure
is one append-only event log from which all money figures are derived.

This migration creates ``paper_ledger_events`` but does NOT switch any
authority: phase 2 runs it in SHADOW (a producer appends events alongside the
existing PnLTracker writes; a fold reconstructs tracker state and is asserted
equal to the live tracker). The UNIQUE(idempotency_key) constraint is the
single guard whose absence is the audit's root cause — every write is
idempotent, so settlement replays / mirror calls / crash double-fires become
no-ops.

The ``mtm`` event_type + ``multiplier`` column exist so the ADR-003 futures
book (daily mark-to-market, not binary 100/0 settlement) is representable in
the same schema.
"""

from __future__ import annotations

from alembic import op

revision: str = "028"
down_revision: str | None = "027"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS paper_ledger_events (
            seq                BIGSERIAL   PRIMARY KEY,
            domain             TEXT        NOT NULL,
            account            TEXT        NOT NULL DEFAULT 'paper',
            event_type         TEXT        NOT NULL
                               CHECK (event_type IN
                                      ('fill','settlement','mtm','adjustment')),
            contract_id        TEXT        NOT NULL,
            side               TEXT        NOT NULL,
            quantity           INTEGER     NOT NULL,
            price_cents        BIGINT      NOT NULL,
            fee_cents          BIGINT      NOT NULL DEFAULT 0,
            multiplier         INTEGER     NOT NULL DEFAULT 1,
            realized_pnl_cents BIGINT,
            occurred_at        TIMESTAMPTZ NOT NULL,
            trace_id           TEXT,
            idempotency_key    TEXT        NOT NULL,
            CONSTRAINT paper_ledger_events_idem_uq
                UNIQUE (domain, account, idempotency_key)
        )
        """
    )
    # Read path for the fold: replay one account's events in append order.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_paper_ledger_domain_seq
            ON paper_ledger_events (domain, account, seq)
        """
    )


def downgrade() -> None:
    # SAFETY: dropping a shadow-only table that nothing reads for authority
    # (phase 2 is shadow); inside downgrade() which is exempt from the
    # destructive-migration lint. The log is reconstructable by re-running
    # the backfill from the JSON state files.
    op.execute("DROP TABLE IF EXISTS paper_ledger_events CASCADE")
