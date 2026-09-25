"""alpha_event_ledger.prob_convention: WHICH EVENT each predicted_prob is a probability OF.

Revision ID: 071
Revises: 070
Create Date: 2026-09-24

WHY
---
`predicted_prob` has been a bare DOUBLE PRECISION since 039. The writer stored
`metadata['forecast_prob']` when stamped, else `signal.model_prob`, and nothing on the
row said which, or whether the stamped value was P(YES) of the row's contract at all.

Measured 2026-09-24 on gmk, read-only, all 1,905,276 rows
(`docs/process/2026-09-24-prob-convention/MEASUREMENT_TABLE.md`):

- 1,589,052 are provably P(YES) of their contract.
- 18,997 are provably P(YES) of a DIFFERENT event:
  - CPI YoY written on month-over-month contracts;
  - MLB P(home wins) on away tickers (#2315);
  - weather survival values before the cell geometry.
- 288,750 cannot be established.
- 8,477 are not probabilities at all.

No consumer could tell these apart, which is why no domain but weather has a
venue-anchored fitness function.

WHAT THIS ADDS
--------------
`prob_convention TEXT NOT NULL DEFAULT 'unknown'`: `'p_yes'` | `'unknown'` |
`'not_p_yes'` | `'not_probability'`. The vocabulary is the writer's `ProbConvention`,
drift-locked by `tests/unit/scripts/test_migration_prob_convention.py`.

**The DEFAULT is the fail-closed mechanism, and it stays in place permanently.**
`'unknown'` is what a scoring consumer refuses. So every row that is not written by a
producer that declared otherwise is born unscoreable:
- every existing row;
- every row from a daemon still running pre-071 code, since its INSERT omits the column;
- every row from an operator's hand-written INSERT;
- every row from a future writer that forgets to declare.

Nothing in this migration writes `'p_yes'`. History is `'unknown'` until a later,
separately reviewed change proves otherwise.

`prob_convention_basis TEXT`: WHY a row carries its label. Writers stamp
`writer:<producer>`. A later backfill would stamp `backfill:<rule>@<sha>`, which is what
makes such a backfill revertible on exactly the rows it touched.

Two CHECKs:

- `ael_prob_convention_valid`: the vocabulary.
- `ael_prob_convention_basis_required`: `prob_convention = 'unknown' OR
  (prob_convention_basis IS NOT NULL AND prob_convention_basis ~ '[^[:space:]]')`. No
  non-default label exists without a non-blank reason. `IS NOT NULL` alone admitted `''`
  and whitespace (#2330 round 1). The regex is used rather than `btrim(...) <> ''`
  because `btrim(text)` trims only SPACES: a tab basis passed it (measured on a dev DB).

The CHECKs enforce SHAPE only. Raw SQL can still write `('p_yes', 'writer:garbage')`.
WHICH bases may vouch for WHICH label (the registry, `prob_convention.KNOWN_BASES`) is
enforced at the ledger writer, not by the database. An explicit `'unknown'` is recorded
as `('unknown', NULL)` by the writer even when a basis is declared.

LOCKING (gmk, verified 2026-09-24 23:09:25Z by tau)
---------------------------------------------------
Facts:
- PostgreSQL 16.11.
- `alpha_event_ledger` is NOT a hypertable (`timescaledb_information.hypertables`
  returns 0 rows).
- It has no user triggers and is 1,134 MB.

How this migration takes its locks:

1. ONE `ALTER TABLE` adds both columns and both CHECKs `NOT VALID`.
   - A constant DEFAULT is stored in the catalog on PG >= 11, so there is no rewrite.
   - `NOT VALID` skips the scan.
   - So the ACCESS EXCLUSIVE lock is held for milliseconds. As in 061, the hazard is
     the QUEUE while waiting for it, which `lock_timeout` bounds.
2. `VALIDATE CONSTRAINT` runs in an autocommit block, AFTER that transaction commits.
   - Inside alembic's transaction it would scan 1.1 GB while still holding the ADD's
     ACCESS EXCLUSIVE, blocking every settle-path writer.
   - Outside it, it takes SHARE UPDATE EXCLUSIVE, which does not conflict with
     INSERT/UPDATE/SELECT.
   - Every pre-existing row carries the DEFAULT ('unknown', NULL), which satisfies both
     CHECKs, so the scan cannot fail on existing data.
   - The block runs with its OWN session `lock_timeout` (3s), reset in a `finally`.
     `SET LOCAL` in step 1 dies with the transaction the block commits, so without it
     VALIDATE's wait would be unbounded behind any conflicting SHARE UPDATE EXCLUSIVE
     holder (a manual VACUUM, another DDL). On timeout the migration fails with step 1
     committed and the revision unstamped, and the re-run below completes it.

Idempotent: if VALIDATE fails, step 1 is already committed and the revision is not
stamped. A re-run then skips what exists (`IF NOT EXISTS`, and the `pg_constraint`
lookup). The guard is by constraint NAME, so a database that ran an earlier draft of 071
keeps that draft's CHECK definition until it is downgraded and re-upgraded (dev DBs only;
gmk never ran a draft).

DEPLOY ORDER AND THE ROW-LOSS WINDOW (both directions)
------------------------------------------------------
- UPGRADE: any ledger writer that imports post-071 code BEFORE 071 is applied loses its
  INSERTs. The column does not exist yet, so the INSERT fails with `UndefinedColumn` and
  the fail-soft ledger returns None with a WARNING: the row is lost, the process
  survives. Run `scripts/deploy-local.sh` (it migrates before it restarts) right after
  the pull.
- DOWNGRADE: the same hazard in reverse. Post-071 code still running after
  `downgrade 070` names dropped columns in every INSERT and loses every row. Stop or
  revert the writers first.
"""

from __future__ import annotations

from alembic import op

revision: str = "071"
down_revision: str | None = "070"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_VALID = "ael_prob_convention_valid"
_BASIS = "ael_prob_convention_basis_required"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    op.execute(
        "ALTER TABLE alpha_event_ledger "
        "ADD COLUMN IF NOT EXISTS prob_convention TEXT NOT NULL DEFAULT 'unknown', "
        "ADD COLUMN IF NOT EXISTS prob_convention_basis TEXT"
    )
    op.execute(
        f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'alpha_event_ledger'::regclass AND conname = '{_VALID}'
            ) THEN
                ALTER TABLE alpha_event_ledger ADD CONSTRAINT {_VALID}
                    CHECK (prob_convention IN ('p_yes', 'unknown', 'not_p_yes', 'not_probability'))
                    NOT VALID;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'alpha_event_ledger'::regclass AND conname = '{_BASIS}'
            ) THEN
                ALTER TABLE alpha_event_ledger ADD CONSTRAINT {_BASIS}
                    CHECK (
                        prob_convention = 'unknown'
                        OR (
                            prob_convention_basis IS NOT NULL
                            AND prob_convention_basis ~ '[^[:space:]]'
                        )
                    )
                    NOT VALID;
            END IF;
        END
        $$;
        """
    )
    # Outside the migration transaction: see the module docstring, LOCKING step 2.
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '3s'")
        try:
            op.execute(f"ALTER TABLE alpha_event_ledger VALIDATE CONSTRAINT {_VALID}")
            op.execute(f"ALTER TABLE alpha_event_ledger VALIDATE CONSTRAINT {_BASIS}")
        finally:
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    # SAFETY: drops the label + its provenance; `predicted_prob` (the VALUE) is untouched.
    #         Post-071 labels cannot be re-derived (the declaration lived on the in-memory
    #         Signal). After PR-3, consumers that filter on the column would refuse all.
    op.execute(
        f"ALTER TABLE alpha_event_ledger "
        f"DROP CONSTRAINT IF EXISTS {_BASIS}, "
        f"DROP CONSTRAINT IF EXISTS {_VALID}, "
        "DROP COLUMN IF EXISTS prob_convention_basis, "
        "DROP COLUMN IF EXISTS prob_convention"
    )
