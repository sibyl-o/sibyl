"""alpha_event_ledger approval counters — a decision is a COUNTER, not a row.

Revision ID: 066
Revises: 065
Create Date: 2026-09-01

Crypto traded for six weeks recording zero decisions: commit d296a135 suppressed
the mid-loop write at all four ``_record_alpha_prediction`` call sites and
replaced them with an end-of-cycle full-ladder pass that only writes
``record_only = TRUE``. Its final day logged ``Approved: 40  Fills: 12`` against
zero decision rows.

The obvious repair — insert a decision row at the post-approval sites — is wrong
twice over, and panel review was unanimous on both:

* **Unbounded.** Approvals are not rare, they are merely rare *on the day we
  measured* (40 of 1007). A persistent mispricing whose order TTL is shorter than
  the signal re-approves the same contract every cycle: ~200 contracts × ~100
  cycles/day is ~20k rows/day expressing ONE economic decision. Re-quote loops,
  retry storms and a daemon restart re-approving a resting book do the same.
* **It corrupts the measurement it exists to enable.** The crypto RPS reader
  (``_SCALAR_LEDGER_SELECT``) selects every ledger row for an event's ticker and
  does NOT filter ``record_only``; ``_EVENT_PARTITION_SETTLED`` counts legs the
  same way. A decision row for a traded bracket would appear as a SECOND leg for
  that bracket, with a different ``predicted_prob``, so the partition stops
  telescoping to Σp≈1 and RPS is computed over a corrupted ladder.

So an approval increments a counter on the forecast row that already exists.
Bounded by construction — no repetition can add a row — which leaves every
consumer's cohort untouched: the binary series' ``DISTINCT ON (contract_id)``
still sees one row, and the scalar ladder still contains exactly the ladder.

Additive with defaults, so this migration alone changes no behaviour and no
reader. The producer keeps writing exactly what it writes today; wiring the
counters is a separate change, deliberately, because a consumer must understand a
shape before a producer emits it.
"""

from __future__ import annotations

from alembic import op

revision: str = "066"
down_revision: str | None = "065"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_INDEX = "ix_alpha_event_ledger_approved"

# Partial index on the acted-upon rows only. Decision-quality reads ask "which
# forecasts were traded", a small minority of a table whose crypto partition alone
# carries ~1.8M rows.
_CREATE_INDEX = f"""
CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX}
    ON alpha_event_ledger (domain, model_id, model_version)
    WHERE approval_count > 0
"""


def upgrade() -> None:
    # Tight timeout for the ADD COLUMNs. Each takes an ACCESS EXCLUSIVE lock, and
    # although NOT NULL DEFAULT has been metadata-only since PG11 (no table
    # rewrite), ACQUIRING that lock still queues behind any open transaction on
    # the table — and the live settle path writes here. Fail fast rather than
    # stall the book.
    op.execute("SET lock_timeout = '10s'")
    # NOT NULL DEFAULT 0 rather than nullable: "never approved" and "approval
    # count unknown" must not render the same way, and a NULL would let a reader
    # silently treat an unmeasured row as an unacted one.
    op.execute(
        "ALTER TABLE alpha_event_ledger "
        "ADD COLUMN IF NOT EXISTS approval_count INTEGER NOT NULL DEFAULT 0"
    )
    # Nullable on purpose: these ARE genuinely absent until a first approval, and
    # a sentinel timestamp would be a lie a query could not distinguish from a
    # real one.
    op.execute(
        "ALTER TABLE alpha_event_ledger ADD COLUMN IF NOT EXISTS first_approved_at TIMESTAMPTZ"
    )
    op.execute(
        "ALTER TABLE alpha_event_ledger ADD COLUMN IF NOT EXISTS last_approved_at TIMESTAMPTZ"
    )
    # CONCURRENTLY, following migration 060 on this SAME table for the same
    # reason: it is written on the live settle path, and a plain CREATE INDEX
    # holds a SHARE lock for the whole build — which blocks every INSERT and
    # UPDATE for its duration while still permitting reads.
    #
    # The row count is what settles it. 060 measured 1,011,110 rows on
    # 2026-07-31, and this table's crypto partition alone carries ~1.8M today.
    # The partial predicate does NOT shrink the build: `approval_count > 0` has
    # to be evaluated per row, so it is a full heap scan of the whole table
    # either way — seconds to tens of seconds on a box 060 already described as
    # under memory pressure. Blocking settlement writes for that long to build a
    # purely additive index is the wrong trade at any of those row counts, and
    # the trade gets worse every day the table grows.
    #
    # CONCURRENTLY cannot run inside a transaction block and alembic wraps
    # migrations in one, hence the autocommit block (060's pattern). Entering it
    # commits the ADD COLUMNs above, which is also what makes the
    # `approval_count > 0` predicate resolvable here at all.
    with op.get_context().autocommit_block():
        # Clear the timeout FIRST. `SET lock_timeout` is session-scoped, so the
        # 10s above still applies on this connection — and CONCURRENTLY waits for
        # concurrent transactions to drain before it can finish, so a 10s cap
        # turns a slow-but-healthy build into a failure that leaves an INVALID
        # index behind. Safe to relax: CONCURRENTLY takes only SHARE UPDATE
        # EXCLUSIVE, which does not block DML at all — the wait it is doing is
        # precisely the thing that keeps the settle path running.
        op.execute("SET lock_timeout = 0")
        op.execute(_CREATE_INDEX)


def downgrade() -> None:
    # SAFETY: everything here is additive-only in `upgrade` — three columns that
    # did not exist before this revision and one index over them. Dropping them
    # removes no data that predates the migration, and no reader outside this
    # PR's own consumers can be reading them.
    #
    # CONCURRENTLY here too, and for the identical reason: a plain DROP INDEX
    # takes an ACCESS EXCLUSIVE lock on the table, so the rollback path would
    # stall the live settle path exactly as the forward path would have.
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}")
    op.execute("ALTER TABLE alpha_event_ledger DROP COLUMN IF EXISTS last_approved_at")
    op.execute("ALTER TABLE alpha_event_ledger DROP COLUMN IF EXISTS first_approved_at")
    op.execute("ALTER TABLE alpha_event_ledger DROP COLUMN IF EXISTS approval_count")
