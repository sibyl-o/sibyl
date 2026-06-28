"""Idempotent series natural key: window_anchor REPLACES computed_at (ADR-021 Phase-2).

Revision ID: 041
Revises: 040
Create Date: 2026-06-28

Phase-2 entry-criterion hardening (panel sign-off 2026-06-28, systemic-risk #1).

THE PROBLEM
-----------
``model_performance_series`` is append-only and the migration-039 natural key
``model_performance_series_natural_key`` carried ``computed_at``
(model_id, model_version, domain, horizon_bucket, window_days, regime_id,
**computed_at**). The ScoreboardSubscriber recomputes the FULL rolling window on
every settlement, so each settlement minted a fresh ``computed_at`` → a new row.
That is the desired longitudinal "one point per genuine new settlement" growth —
but it also meant a process RESTART (PgEventBus replays the last 24h of
settlements) re-scored the SAME settlement set with a NEW ``computed_at`` → a
DUPLICATE longitudinal point. Every downstream consumer (esp. the Phase-2
promotion gate) had to remember to read latest-by-``computed_at`` —
correctness-by-convention, fragile.

THE FIX
-------
Replace ``computed_at`` in the natural key with a deterministic
``window_anchor`` = the MAX ``settled_at`` of the rows in the scored window at
compute time (the latest settlement the point reflects):

* A NEW settlement advances the window's max(settled_at) → a NEW ``window_anchor``
  → a new point. The longitudinal series STILL grows one point per genuine new
  settlement (the desired plot-over-time behavior — the series is NOT collapsed
  to one row).
* A REPLAY re-scoring the SAME settlement set → the SAME ``window_anchor`` →
  ``ON CONFLICT ... DO UPDATE`` refreshes the metrics in place (no duplicate).
  ``computed_at`` stays a plain column = the wall-clock of the latest compute.

``NULLS NOT DISTINCT`` is load-bearing: ``regime_id`` is NULL on every scoreboard
row today (PR-2 / PR-3a aggregate across regimes), and a default UNIQUE treats
NULLs as distinct (NULL <> NULL), so two otherwise-identical replay rows would
NOT collide and the ``ON CONFLICT DO UPDATE`` would never fire. Treating NULLs as
equal makes the replay upsert collapse onto the existing row (PostgreSQL 15+).

The table is currently EMPTY (no settlements yet), so no data migration is
needed — but the ADD COLUMN is nullable and existing rows (if any ship before
deploy) are backfilled ``window_anchor = computed_at`` before the new constraint
is added, so the key is well-defined for them.
"""

from __future__ import annotations

from alembic import op

revision: str = "041"
down_revision: str | None = "040"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # Additive, nullable column. The scoreboard sets it to max(settled_at) of the
    # scored window going forward; existing rows are backfilled below.
    op.execute(
        "ALTER TABLE model_performance_series ADD COLUMN IF NOT EXISTS window_anchor TIMESTAMPTZ"
    )
    # Backfill any pre-existing rows so the new natural key is well-defined for
    # them. ``computed_at`` is the closest historical proxy for the window anchor.
    # No-op in practice (table empty at write time), defensive if prod has rows.
    op.execute(
        "UPDATE model_performance_series "
        "SET window_anchor = computed_at WHERE window_anchor IS NULL"
    )
    # Swap the longitudinal natural key: window_anchor REPLACES computed_at (same
    # other columns).
    # SAFETY: the table is append-only and currently EMPTY (0 settlements), so
    #   dropping the old UNIQUE(..., computed_at) loses no data. The replacement
    #   UNIQUE(..., window_anchor) is added in the SAME migration so the table is
    #   never left unconstrained at rest. This is the Phase-2 idempotency fix.
    op.execute(
        "ALTER TABLE model_performance_series "
        "DROP CONSTRAINT IF EXISTS model_performance_series_natural_key"
    )
    # NULLS NOT DISTINCT: regime_id is NULL on every row today, so a default
    # (NULLS DISTINCT) UNIQUE would never detect a replay collision — see the
    # module docstring.
    op.execute(
        "ALTER TABLE model_performance_series "
        "ADD CONSTRAINT model_performance_series_natural_key "
        "UNIQUE NULLS NOT DISTINCT "
        "(model_id, model_version, domain, horizon_bucket, window_days, "
        "regime_id, window_anchor)"
    )


def downgrade() -> None:
    # Restore the migration-039 natural key (computed_at, default NULLS DISTINCT)
    # and drop the column. DROPs in downgrade() are the revert contract.
    op.execute(
        "ALTER TABLE model_performance_series "
        "DROP CONSTRAINT IF EXISTS model_performance_series_natural_key"
    )
    op.execute(
        "ALTER TABLE model_performance_series "
        "ADD CONSTRAINT model_performance_series_natural_key "
        "UNIQUE (model_id, model_version, domain, horizon_bucket, window_days, "
        "regime_id, computed_at)"
    )
    op.execute("ALTER TABLE model_performance_series DROP COLUMN IF EXISTS window_anchor")
