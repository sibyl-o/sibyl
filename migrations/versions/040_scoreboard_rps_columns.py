"""Event-level RPS columns on model_performance_series (ADR-021 PR-3a).

Revision ID: 040
Revises: 039
Create Date: 2026-06-28

PR-3a brings the scalar-bracket (crypto) domains under the ADR-021 scoreboard.
A scalar-bracket EVENT (e.g. "BTC price at 1pm") is a mutually-exclusive ORDERED
partition — exactly one bracket settles YES — so the authoritative score is the
**Ranked Probability Score (RPS)** computed PER EVENT (discrete CRPS, lower is
better), NOT per-bracket Brier (which is deceptively low for a partition and
gives no ordinal credit). See ``monitoring/scoreboard_metrics.py``.

RPS gets its OWN real columns rather than overloading ``brier`` (migration 039):

* ``rps`` / ``rps_ci_low`` / ``rps_ci_high`` — the headline mean per-event RPS
  with a bootstrap CI resampled OVER EVENTS (honest N).
* ``top1_hit_rate`` / ``top1_baseline`` — argmax-bracket accuracy vs the ``1/M``
  no-skill floor (read together — top1 alone is meaningless without its base
  rate).
* ``n_events`` — the count of complete partitions scored (the RPS denominator;
  ``n_observations`` mirrors it for the longitudinal series, but ``n_events`` is
  the explicit, self-documenting name).

For a crypto (``metric_kind='rps'``) row the existing ``brier`` / ``calibration_mae``
columns carry the per-bracket calibration **DIAGNOSTIC** (never the headline);
``metric_kind`` discriminates rps rows from the binary ``brier`` rows so a reader
never confounds the two. ``rank_ic`` is left NULL for rps rows (a cross-bracket
rank IC is degenerate for a partition).

All columns are nullable (additive; binary ``brier`` rows leave them NULL).
"""

from __future__ import annotations

from alembic import op

revision: str = "040"
down_revision: str | None = "039"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_RPS_COLUMNS = (
    "rps DOUBLE PRECISION",
    "rps_ci_low DOUBLE PRECISION",
    "rps_ci_high DOUBLE PRECISION",
    "top1_hit_rate DOUBLE PRECISION",
    "top1_baseline DOUBLE PRECISION",
    "n_events INTEGER",
)


def upgrade() -> None:
    for col in _RPS_COLUMNS:
        op.execute(f"ALTER TABLE model_performance_series ADD COLUMN IF NOT EXISTS {col}")


def downgrade() -> None:
    for col in _RPS_COLUMNS:
        name = col.split()[0]
        op.execute(f"ALTER TABLE model_performance_series DROP COLUMN IF EXISTS {name}")
