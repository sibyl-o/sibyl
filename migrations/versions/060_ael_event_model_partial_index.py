"""alpha_event_ledger: partial index for the scoreboard partition pre-filter.

PR #1594 added a cheap completeness pre-filter so the scoreboard stops re-reading
~15k ledger rows once per settlement LEG. That pre-filter is only cheap WITH this
index. Measured on the live 1,011,110-row table (gmk, 2026-07-31), on the busiest
real event (`KXETH-26JUL2314` / crypto_v16b v0):

    before:  Parallel Seq Scan, 5 workers, rows=3300   64.648 ms
    after:   Index Scan using ix_ael_event_model        1.064 ms      (61x)

The pre-existing `ix_ael_model_settled (model_id, model_version, settled_at)` does
not help: a hot model matches a large fraction of the table, so the planner falls
back to a parallel sequential scan — per settlement leg, on a box that was already
under memory pressure. Panel review caught this; an earlier EXPLAIN of mine looked
fine only because it happened to probe a (model_id, model_version) pair with zero
rows, which the planner satisfied from an index.

PARTIAL, matching the query predicate exactly, so the flag columns do not have to
be re-checked row-by-row after the index scan (they are non-sargable under
COALESCE). Both flags are almost always false, so the index stays small.

CONCURRENTLY + an autocommit block: this table is written on the live settle path,
and a plain CREATE INDEX takes an ACCESS EXCLUSIVE lock that would stall it.
"""

from __future__ import annotations

from alembic import op

revision: str = "060"
down_revision: str | None = "059"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_INDEX = "ix_ael_event_model"

_CREATE = f"""
CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX}
    ON alpha_event_ledger (event_ticker, model_id, model_version, domain)
    WHERE COALESCE(is_backtest, FALSE) = FALSE
      AND NOT COALESCE(quarantined, FALSE)
"""


def upgrade() -> None:
    # CONCURRENTLY cannot run inside a transaction block, and alembic wraps
    # migrations in one by default.
    with op.get_context().autocommit_block():
        op.execute(_CREATE)


def downgrade() -> None:
    # SAFETY: additive index only — dropping it removes no data. The scoreboard
    # pre-filter still returns correct answers without it, just slowly (a parallel
    # seq scan per settlement leg), so this is a performance rollback, not a
    # correctness one.
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
