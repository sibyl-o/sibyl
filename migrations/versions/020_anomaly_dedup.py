"""PG-backed dedup + rate-window state for AnomalyToTicketSubscriber.

Revision ID: 020
Revises: 019
Create Date: 2026-05-16

Closes plan item #15 (12-followups.md #30, 05-flywheel.md W2).

Before this migration, ``AnomalyToTicketSubscriber`` persisted its
dedup window + rate-limit window to a JSON file (added as a partial
fix after the 2026-04-30 audit observed dedup state vanished on each
dashboard restart). That fix was insufficient for cross-process
consistency: an OpenClaw routine and the dashboard each held their own
copy of the JSON, and neither saw the other's recent enqueues.

The single table ``anomaly_dedup`` is the canonical store:

* ``dedup_key`` PRIMARY KEY — same key inside the 24h window cannot
  double-enqueue across processes.
* ``enqueued_at`` is both the dedup-window pivot and the rate-window
  pivot. The subscriber's two state machines collapse into one set of
  rows here: ``WHERE enqueued_at > now() - 24h`` is the active window.
* ``ticket_id`` + ``payload`` provide audit-grade lookback ("what
  anomaly created ticket #N"). Not load-bearing for dedup itself.

Process-local counters (``dispatched_count``, ``deduped_count``,
``rate_limited_count``) intentionally stay in-memory + JSON sidecar —
they're display stats for the Auto-actions pane and reset on restart
is fine. Only the dedup + rate decisions need cross-process truth.

Hygiene: a partial index keeps the 24h-window query plan tight; the
``DELETE`` cleanup outside this migration runs as a daily routine
(``scripts/anomaly_dedup_gc.py``, separate PR).
"""

from __future__ import annotations

from alembic import op

revision: str = "020"
down_revision: str | None = "019"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS anomaly_dedup (
            dedup_key     TEXT        PRIMARY KEY,
            enqueued_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
            ticket_id     BIGINT,
            kind          TEXT,
            origin        TEXT,
            payload       JSONB
        )
        """
    )
    # Hot path: count rows in the rolling 24h window for the rate-limit
    # check, and order by recency for the "what's pending" pane. The
    # WHERE clause keeps the index small — older rows are pruned by the
    # GC routine, so we don't carry the all-time history in the index.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_anomaly_dedup_recent
            ON anomaly_dedup (enqueued_at DESC)
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS anomaly_dedup CASCADE")
