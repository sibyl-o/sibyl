"""venue_determination.venue_expiration_value — the venue's own settlement scalar.

Revision ID: 070
Revises: 069
Create Date: 2026-09-20

WHY 070 AND NOT 068
-------------------
The task that commissioned this change pre-assigned revision ``068``. That number
cannot be used, and the reason is the failure 067's docstring was written about:
alembic keys ``alembic_version`` on the revision STRING, so two files declaring
``068`` make whichever stamps first mark the other as already applied — its
``upgrade()`` never runs while migrations report success.

Measured 2026-09-20 with ``gh pr diff --name-only``: PR #2233 and PR #2236 are both
OPEN and both carry ``migrations/versions/068_weather_target_provenance.py``.
``069`` is this tree's head (it took 069 for the same reason — see its docstring).
So this file is ``070`` with ``down_revision="069"``: one head, no string collision
with either open PR, and nothing for a later lander to re-resolve here.

WHAT THIS COLUMN IS
-------------------
``expiration_value`` as Kalshi's public market endpoint sends it — the scalar the
venue says it settled on. It is stored as TEXT because that is the wire type, and
because parsing is interpretation: a column holding ``float("77583.15")`` is a
number we computed from the venue's bytes, and ADR-031 §1.0's whole claim is that
this table holds the venue's bytes. The reader parses; the writer transcribes.

Live probes, 2026-09-20 (unauthenticated GET of
``/trade-api/v2/markets/{ticker}``), which is why TEXT and why NULLABLE:

* ``KXBTC-26AUG2909-B69750`` → ``status='finalized'``, ``result='no'``,
  ``expiration_value='77583.15'`` — a STRING, not a JSON number.
* ``KXHIGHCHI-26SEP16-T78`` → ``expiration_value='75.00'`` — weather carries it too.
* three ``status='active'`` markets → ``expiration_value=''``, exactly as
  ``result`` reads before settlement.

So the NULL / ``''`` distinction 069 documents for ``venue_result`` applies here
unchanged: NULL means the key was absent from the response (or the fetch failed),
``''`` means the venue sent an empty string.

WHAT IT IS NOT
--------------
It is not a realized value, not a strike comparison and not a scoring input — not
yet. Nothing in this change reads the column. Interpreting it (parsing the number,
comparing it to a bracket, feeding a scoreboard) is a later step that gets its own
review, because each of those is a place a wrong reading can hide.

ADDITIVE ONLY
-------------
One nullable column. The append-only trigger installed by 069 is untouched:
``venue_determination_no_mutate`` fires ``BEFORE UPDATE OR DELETE ... FOR EACH ROW``,
which ``ALTER TABLE ... ADD COLUMN`` is not, and adding a nullable column with no
default is a catalog-only change in PostgreSQL 11+ — no table rewrite, no row
touched, so no existing row is restated.

ROWS CAPTURED BEFORE THIS MIGRATION KEEP A NULL HERE, PERMANENTLY
-----------------------------------------------------------------
Backfilling them is impossible through this table: the trigger refuses UPDATE by
design, and re-asking the venue does not help either — ``_UNCAPTURED_SETTLED`` in
``sibyl/reality/determination_store.py`` drops any contract that already holds a
clean, ``confirmed``, non-empty-``venue_result`` determination, so a market captured
that way is never re-offered. Those rows are evidence about the verdict only. This is
recorded in ``src/sibyl/reality/README.md`` rather than papered over.
"""

from __future__ import annotations

from alembic import op

revision: str = "070"
down_revision: str | None = "069"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        """
        ALTER TABLE venue_determination
            ADD COLUMN IF NOT EXISTS venue_expiration_value TEXT
        """
    )


def downgrade() -> None:
    # SAFETY: `venue_expiration_value` is introduced by THIS migration (070) and no
    #         code outside it reads the column, so downgrading breaks no reader.
    #         It is NOT a no-op for data: any determination captured while 070 was
    #         applied loses its venue scalar, and the append-only trigger makes that
    #         loss unrecoverable (the row cannot be UPDATEd back, and a settled
    #         market is never re-offered for capture). Downgrade only a database
    #         whose captures you are willing to lose.
    op.execute("ALTER TABLE venue_determination DROP COLUMN IF EXISTS venue_expiration_value")
