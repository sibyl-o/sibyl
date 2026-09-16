"""Immutable weather target and scalar-source provenance, new rows only.

Revision ID: 068
Revises: 067
Create Date: 2026-09-16

Nullable additions deliberately leave historical rows unchanged. Corrected
weather measurement requires both the decision target and matching scalar proof;
NULL historical compact targets cannot be reparsed into the corrected cohort.
"""

from __future__ import annotations

from alembic import op

revision: str = "068"
down_revision: str | None = "067"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE alpha_event_ledger ADD COLUMN IF NOT EXISTS weather_target JSONB")
    op.execute("ALTER TABLE alpha_event_ledger ADD COLUMN IF NOT EXISTS realized_source JSONB")


def downgrade() -> None:
    # SAFETY: provenance is evidence and must never be silently discarded.
    raise RuntimeError("weather provenance downgrade requires an explicit archival plan")
