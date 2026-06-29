"""Weather-CRPS scoreboard enablement: per-metric series key + ledger realized_value.

Revision ID: 046
Revises: 045
Create Date: 2026-06-29

ADR-021 #52-weather — operator-approved measurement design (PR #1137 review, panel
unanimous). Two additive, backward-compatible schema changes that make the weather
CRPS scoreboard wiring possible. NOTHING is activated by this migration; it only
makes the columns/key exist so the (default-inert) ``crps_domains`` machinery has a
place to write.

1. ``model_performance_series.metric`` + a per-metric natural key (DECISION 3)
   ------------------------------------------------------------------------------
   Weather is the first ONE-domain-MANY-series domain: ``daily_high`` (degrees) and
   ``snowfall`` (inches) are different scales that must NEVER blend. The migration-041
   natural key is
   ``(model_id, model_version, domain, horizon_bucket, window_days, regime_id,
   window_anchor)`` — ``metric_kind`` is a column but NOT in the key — so two weather
   metric families for the same (model, window, anchor) would COLLIDE on the
   ``ON CONFLICT DO UPDATE`` upsert (the second silently overwrites the first). We add
   a ``metric`` column and put it IN the natural key.

   Backward-compatible by construction: every existing single-metric domain (nfl /
   mlb / crypto / equities) keeps writing ``metric = NULL`` (the column default — the
   existing INSERTs don't list it), and under the load-bearing ``NULLS NOT DISTINCT``
   constraint a NULL metric still collides with a NULL metric, so their replay-upsert
   behavior is UNCHANGED. Only the weather CRPS INSERT passes an explicit ``metric``.

2. ``alpha_event_ledger.realized_value`` (DECISION 1)
   --------------------------------------------------
   The CRPS scorer is width-invariant only when the realized value ``y`` is the TRUE
   observed scalar (the actual NWS high temp), not a value reconstructed from which
   strikes settled (the boundary derivation moves with ladder density). ``mark_settled``
   stamps this column from ``SettlementEvent.realized_value`` when present; the CRPS
   ledger SELECT reads it; the scorer prefers it and falls back to the boundary only
   when NULL. Nullable + additive: every other domain leaves it NULL and is unaffected.

Both tables are append-only and ``model_performance_series`` is effectively empty for
the affected key today (no weather rows exist), so the key swap loses no data; the new
constraint is added in the SAME migration so the table is never left unconstrained.
"""

from __future__ import annotations

from alembic import op

revision: str = "046"
down_revision: str | None = "045"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # (1) Per-metric series discriminator. Additive, nullable — legacy single-metric
    # rows stay NULL and keep colliding-correctly under NULLS NOT DISTINCT.
    op.execute("ALTER TABLE model_performance_series ADD COLUMN IF NOT EXISTS metric TEXT")
    # Swap the natural key to include ``metric`` (same other columns + window_anchor
    # from migration 041). SAFETY: append-only table, no weather rows today, and the
    # replacement constraint is added in the SAME migration so the table is never left
    # unconstrained at rest.
    op.execute(
        "ALTER TABLE model_performance_series "
        "DROP CONSTRAINT IF EXISTS model_performance_series_natural_key"
    )
    # NULLS NOT DISTINCT is load-bearing (migration 041): regime_id is NULL on every
    # row today AND metric is NULL on every non-weather row, so a default UNIQUE would
    # treat them as distinct and the replay ON CONFLICT DO UPDATE would never fire.
    op.execute(
        "ALTER TABLE model_performance_series "
        "ADD CONSTRAINT model_performance_series_natural_key "
        "UNIQUE NULLS NOT DISTINCT "
        "(model_id, model_version, domain, horizon_bucket, window_days, "
        "regime_id, metric, window_anchor)"
    )

    # (1b) CRPS headline columns (parallel to the migration-040 ``rps`` columns).
    # CRPS is "lower is better" in the metric's own units; it gets its OWN columns so a
    # reader/gate keying on ``rps`` never picks up a CRPS value (and vice versa). The
    # per-leg Brier/ECE diagnostic reuses the existing ``brier``/``calibration_mae``
    # columns (as the RPS path does); ``rank_ic`` stays NULL (a CDF forecast has no
    # single IC); ``metric_kind='crps'`` discriminates the rows.
    op.execute(
        "ALTER TABLE model_performance_series ADD COLUMN IF NOT EXISTS crps DOUBLE PRECISION"
    )
    op.execute(
        "ALTER TABLE model_performance_series ADD COLUMN IF NOT EXISTS crps_ci_low DOUBLE PRECISION"
    )
    op.execute(
        "ALTER TABLE model_performance_series "
        "ADD COLUMN IF NOT EXISTS crps_ci_high DOUBLE PRECISION"
    )

    # (2) Realized observed value on the ledger (DECISION 1). Additive, nullable.
    op.execute(
        "ALTER TABLE alpha_event_ledger ADD COLUMN IF NOT EXISTS realized_value DOUBLE PRECISION"
    )


def downgrade() -> None:
    op.execute("ALTER TABLE alpha_event_ledger DROP COLUMN IF EXISTS realized_value")
    op.execute("ALTER TABLE model_performance_series DROP COLUMN IF EXISTS crps_ci_high")
    op.execute("ALTER TABLE model_performance_series DROP COLUMN IF EXISTS crps_ci_low")
    op.execute("ALTER TABLE model_performance_series DROP COLUMN IF EXISTS crps")
    # Restore the migration-041 natural key (drop ``metric`` from the key) then the column.
    op.execute(
        "ALTER TABLE model_performance_series "
        "DROP CONSTRAINT IF EXISTS model_performance_series_natural_key"
    )
    op.execute(
        "ALTER TABLE model_performance_series "
        "ADD CONSTRAINT model_performance_series_natural_key "
        "UNIQUE NULLS NOT DISTINCT "
        "(model_id, model_version, domain, horizon_bucket, window_days, "
        "regime_id, window_anchor)"
    )
    op.execute("ALTER TABLE model_performance_series DROP COLUMN IF EXISTS metric")
