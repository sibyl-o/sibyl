"""low_sample flag on model_performance_series (ADR-021 Phase-2 PR-B).

Revision ID: 043
Revises: 042
Create Date: 2026-06-28

PR-B makes the series trustworthy to GATE on. A confidence interval computed over
too few observations is not "tentative" — it is ABSENT: a bootstrap on n=8 yields a
number that LOOKS decisive but has no power, and a marginal per-model CI is gameable
(a challenger that shadowed a calm 8-event window clears the incumbent's wider CI on
noise). The small-sample guards (``monitoring/scoreboard_metrics.py::guard_small_sample``)
therefore:

* NULL the persisted CI columns when ``n_observations < min_n_for_ci`` (the HARD
  count floor — an underpowered row can never present a decisive-looking interval),
  and
* set this ``low_sample`` flag — also when a CI clears the count floor but its
  half-width exceeds ``max_ci_halfwidth`` (underpowered despite the count).

``low_sample`` is surfaced as its own nullable BOOLEAN column (rather than folded
into an existing field) so the Phase-2 promotion gate (PR-C) can read it directly
and DROP / down-weight a flagged row from the paired challenger-vs-incumbent set —
e.g. equities drops a rebalance scored over too few names.

Additive + nullable: every existing row predates the flag and stays NULL (= "not
evaluated for small-sample"), which the gate treats conservatively. The binary,
scalar-bracket, and equities persist paths all write it going forward. NOT part of
the migration-041 natural key (it is a derived metric attribute, refreshed in place
on a re-persist via ``ON CONFLICT DO UPDATE``).
"""

from __future__ import annotations

from alembic import op

revision: str = "043"
down_revision: str | None = "042"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE model_performance_series ADD COLUMN IF NOT EXISTS low_sample BOOLEAN")


def downgrade() -> None:
    op.execute("ALTER TABLE model_performance_series DROP COLUMN IF EXISTS low_sample")
