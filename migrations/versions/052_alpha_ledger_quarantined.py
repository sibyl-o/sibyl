"""alpha_event_ledger.quarantined — exclude lookahead-contaminated rows from measurement.

Revision ID: 052
Revises: 051
Create Date: 2026-07-13

The MLB paper daemon recorded lookahead-contaminated rows into
``alpha_event_ledger`` — "predictions" whose ``predicted_at`` is at/after the
game's scheduled start (the 07-11/12 burst; producer root cause addressed by the
sports record-once stopgap #1337 and the forthcoming game-start guard). Those
already-written rows inflate the ADR-021 scoreboard with fabricated forecast
skill.

Rather than DELETE them (forensics matter — we want to keep the incident
evidence), we FLAG them: ``quarantined = TRUE`` excludes a row from every
scoreboard read (`AND NOT COALESCE(quarantined, FALSE)`) WITHOUT removing it from
the ledger. Fully reversible — ``scripts/quarantine_mlb_lookahead_rows.py
--restore`` sets it back to FALSE. Default FALSE, so every existing and future
row is measured normally unless explicitly flagged. Additive + backfilled to
FALSE, so no existing consumer changes behavior until a flag is set.
"""

from __future__ import annotations

from alembic import op

revision: str = "052"
down_revision: str | None = "051"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # On PG11+ (prod is TimescaleDB pg16) ADD COLUMN with a constant DEFAULT is a
    # metadata-only change — no table rewrite, brief lock. lock_timeout keeps it
    # from queueing behind a long-running query and stalling the ledger writers.
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        "ALTER TABLE alpha_event_ledger "
        "ADD COLUMN IF NOT EXISTS quarantined BOOLEAN NOT NULL DEFAULT FALSE, "
        "ADD COLUMN IF NOT EXISTS quarantine_reason TEXT"
    )


def downgrade() -> None:
    # Additive columns introduced in 052; default FALSE means dropping them just
    # re-admits any flagged rows to measurement (no data loss — the ledger rows
    # themselves are never moved or deleted by this feature).
    op.execute(
        "ALTER TABLE alpha_event_ledger "
        "DROP COLUMN IF EXISTS quarantine_reason, "
        "DROP COLUMN IF EXISTS quarantined"
    )
