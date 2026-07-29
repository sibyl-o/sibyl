"""incidents.pending_escalation + last_escalated_at — P1c.1 transition marker.

pending_escalation: durable marker set by record()'s upsert when a recurrence
escalated severity; cleared only after a successful projection (converts a
crash/Slack-outage between record and project into a DELAY, not a loss).
last_escalated_at: CAS anchor for the clear + digest's "escalations last 24h".
"""

from __future__ import annotations

from alembic import op

revision: str = "058"
down_revision: str | None = "057"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        "ALTER TABLE incidents ADD COLUMN IF NOT EXISTS "
        "pending_escalation BOOLEAN NOT NULL DEFAULT FALSE"
    )
    op.execute("ALTER TABLE incidents ADD COLUMN IF NOT EXISTS last_escalated_at TIMESTAMPTZ")
    # Panel finding: last_escalated_at is read on every clear_pending_escalation
    # CAS and every digest "escalations last 24h" query with no index backing
    # it — a sequential scan on a large incidents table. Partial (WHERE NOT
    # NULL) since most rows never escalate; non-concurrent is fine at this
    # table's size (thousands of rows, not millions).
    op.execute(
        "CREATE INDEX IF NOT EXISTS incidents_last_escalated_at_idx "
        "ON incidents (last_escalated_at) WHERE last_escalated_at IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS incidents_last_escalated_at_idx")
    op.execute("ALTER TABLE incidents DROP COLUMN IF EXISTS pending_escalation")
    op.execute("ALTER TABLE incidents DROP COLUMN IF EXISTS last_escalated_at")
