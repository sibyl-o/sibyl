"""Per-(strategy, version) PSR/expectancy columns on model_performance_series.

Revision ID: 048
Revises: 047
Create Date: 2026-07-01

ADR-015/ADR-021 strategy-flywheel measurement. Continuous-PnL strategies
(futures TSMOM, commodity/FX) and event-driven option strategies (CSP overlay)
have no per-event forecast to Brier-score — their quality series are the
**Probabilistic/Deflated Sharpe** over daily returns and the **per-trade
realized expectancy** (with the CVaR₅ tail carried separately as the degeneracy
guard, mirroring ``execution/csp_executor/expectancy.py``). Until now those
numbers lived only in ``data/research/tournament_state_<domain>.json`` — no
longitudinal, replay-idempotent series existed. These columns give
``persist_strategy_series_point`` (``monitoring/scoreboard.py``) a place to
write, exactly parallel to the migration-040 ``rps`` and migration-046 ``crps``
per-family columns.

Per-family columns rather than overloading ``rank_ic``/``brier``: a PSR is not
an IC and an expectancy-in-cents is not a Brier — a reader/gate keying on one
family must never pick up the other. ``metric_kind`` ∈
{'psr','expectancy','cvar_reduction'} discriminates the rows and is ALSO
written to the migration-046 ``metric`` natural-key column so two strategy
metric families for the same (model, window, anchor) never collide on the
replay upsert. All columns are nullable (additive; every existing row leaves
them NULL). ``expectancy_cents``/``cvar5_cents`` are MEANS over trades —
fractional cents, hence DOUBLE PRECISION (the underlying per-trade P&L stays
integer cents in the ledger).
"""

from __future__ import annotations

from alembic import op

revision: str = "048"
down_revision: str | None = "047"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_STRATEGY_COLUMNS = (
    "psr DOUBLE PRECISION",
    "psr_ci_low DOUBLE PRECISION",
    "psr_ci_high DOUBLE PRECISION",
    "dsr DOUBLE PRECISION",
    "expectancy_cents DOUBLE PRECISION",
    "profit_factor DOUBLE PRECISION",
    "cvar5_cents DOUBLE PRECISION",
    "cvar_reduction DOUBLE PRECISION",
)


def upgrade() -> None:
    for col in _STRATEGY_COLUMNS:
        op.execute(f"ALTER TABLE model_performance_series ADD COLUMN IF NOT EXISTS {col}")


def downgrade() -> None:
    for col in _STRATEGY_COLUMNS:
        name = col.split()[0]
        op.execute(f"ALTER TABLE model_performance_series DROP COLUMN IF EXISTS {name}")
