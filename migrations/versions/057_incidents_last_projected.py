"""incidents.last_projected_at — durable coalesce state (spec P1a §5.3)."""

from __future__ import annotations

from alembic import op

revision: str = "057"
down_revision: str | None = "056"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute("ALTER TABLE incidents ADD COLUMN IF NOT EXISTS last_projected_at TIMESTAMPTZ")


def downgrade() -> None:
    op.execute("ALTER TABLE incidents DROP COLUMN IF EXISTS last_projected_at")
