"""device_tokens — APNs push device registry for the sibyl-ios companion app.

Stores one row per (token) registered by the iOS app via
``POST /api/portal/devices``. The APNs notifier daemon reads active rows to
fan out kill-switch / P&L pushes, and marks a token inactive when APNs
returns 410 (Unregistered).

Revision ID: 024
Revises: 023
"""

from __future__ import annotations

from alembic import op

revision: str = "024"
down_revision: str | None = "023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS device_tokens (
            token       TEXT PRIMARY KEY,
            platform    TEXT NOT NULL DEFAULT 'ios',
            app         TEXT NOT NULL DEFAULT 'sibyl-ios',
            active      BOOLEAN NOT NULL DEFAULT TRUE,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
            last_seen   TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_device_tokens_active ON device_tokens (active) WHERE active"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_device_tokens_active")
    op.execute("DROP TABLE IF EXISTS device_tokens CASCADE")
