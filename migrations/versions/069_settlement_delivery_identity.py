"""Scoped durable settlement publication identities.

Revision ID: 069
Revises: 068 (shared nullable provenance prerequisite)
Legacy rows retain NULL identity/scope and are never automatically broadcast.
"""

from alembic import op

revision: str = "069"
down_revision: str | None = "068"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE sibyl_events ADD COLUMN event_key TEXT")
    op.execute("ALTER TABLE sibyl_events ADD COLUMN delivery_scope TEXT")
    op.execute("ALTER TABLE sibyl_events ADD COLUMN delivery_targets JSONB")
    op.execute("CREATE UNIQUE INDEX sibyl_events_event_key ON sibyl_events(event_key)")
    op.execute("CREATE INDEX sibyl_events_delivery_scope ON sibyl_events(delivery_scope, id)")


def downgrade() -> None:
    # SAFETY: deliberate refusal; deleting receipts would permit duplicate effects.
    raise RuntimeError("delivery identities are durable evidence; restore from backup instead")
