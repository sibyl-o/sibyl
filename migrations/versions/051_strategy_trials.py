"""strategy_trials — global monotonic n_trials counter (Phase-4 seeding, design D3).

Revision ID: 051
Revises: 050
Create Date: 2026-07-07

The honesty-layer spine for multiple-testing deflation: EVERY strategy trial
(seed now; variants and gate-runs in Phase 5+) appends one row here, including
discarded ones — so the Phase-5 DSR deflates against the true global trial
count, not a curated one. Append-only: rows are never deleted or updated, so
``COUNT(*)`` is monotonic.

Distinct from ``promotion_trial_registry`` (044: per-challenger FROZEN live-gate
thresholds) and from the per-tournament JSON ``cumulative_trials`` (per-domain
registration tally). This is the single global counter across all of them.

Idempotent seeding: a partial unique index on ``(strategy, domain) WHERE
reason='seed'`` lets the seeder re-run without inflating the count (first seed
wins). Keyed on (strategy, domain) — not strategy alone — so a same-named
strategy seeded in a DIFFERENT domain is a distinct trial, not a silent no-op
that would under-count n_trials. Non-seed reasons (Phase 5) insert freely.
"""

from __future__ import annotations

from alembic import op

revision: str = "051"
down_revision: str | None = "050"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS strategy_trials (
            trial_id      BIGSERIAL PRIMARY KEY,
            strategy      TEXT NOT NULL,
            domain        TEXT NOT NULL,
            reason        TEXT NOT NULL DEFAULT 'seed',
            registered_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS ux_strategy_trials_seed
            ON strategy_trials (strategy, domain) WHERE reason = 'seed'
        """
    )


def downgrade() -> None:
    # SAFETY: additive table introduced in 051; written only by the Phase-4
    # seeder going forward. No other object depends on it.
    op.execute("DROP TABLE IF EXISTS strategy_trials CASCADE")
