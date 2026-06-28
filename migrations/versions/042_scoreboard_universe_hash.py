"""universe_hash column on model_performance_series (ADR-021 Phase-2 PR-A).

Revision ID: 042
Revises: 041
Create Date: 2026-06-28

PR-A folds the equities cross-sectional ranker into the unified
``model_performance_series`` (see ``backtesting/festina_ic_backtest.py`` +
``monitoring/scoreboard.py::persist_equities_rank_ic_point``). Equities records
ONE ``metric_kind='rank_ic'`` row per (model, version, weekly rebalance): the
composite's cross-sectional rank IC vs T+horizon realized excess returns over the
~500-name universe at that rebalance (Option A — n = rebalances, NOT names; no
per-name ledger rows).

THE GAP THIS CLOSES
-------------------
The Phase-2 promotion gate compares a challenger's per-rebalance IC against the
incumbent's at the SAME ``window_anchor`` (= rebalance date). That paired join is
only valid if BOTH models scored the IDENTICAL universe at that rebalance — a
challenger that quietly scored a smaller (e.g. survivorship-biased) universe would
produce a NON-comparable IC. The existing festina/tournament path does NOT
guarantee same-universe scoring, so the comparability must be ENFORCEABLE at gate
time. ``universe_hash`` is a deterministic hash of the sorted cohort tickers that
entered the IC for that rebalance; the gate refuses to compare two rows whose
``universe_hash`` differs.

Additive + nullable: the binary (NFL ``brier``) and scalar-bracket (crypto
``rps``) scoreboard rows leave ``universe_hash`` NULL — it is only meaningful for
a cross-sectional ranker. No backfill needed (every existing row is non-equities
and stays NULL). The column is NOT part of the natural key (migration 041): the
key is still (model_id, model_version, domain, horizon_bucket, window_days,
regime_id, window_anchor), so a re-persist of the same rebalance upserts in place
and can REFRESH a corrected universe_hash rather than minting a duplicate point.
"""

from __future__ import annotations

from alembic import op

revision: str = "042"
down_revision: str | None = "041"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE model_performance_series ADD COLUMN IF NOT EXISTS universe_hash TEXT")


def downgrade() -> None:
    op.execute("ALTER TABLE model_performance_series DROP COLUMN IF EXISTS universe_hash")
