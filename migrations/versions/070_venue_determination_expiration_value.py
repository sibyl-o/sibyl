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

A PRE-070 ROW KEEPS ITS NULL FOREVER; ITS CONTRACT MIGHT NOT
------------------------------------------------------------
No row can be backfilled through this table — the trigger refuses UPDATE by design.
But "the contract can never acquire a scalar" is a stronger claim and it is FALSE:
a pre-070 capture whose ``venue_result`` was EMPTY (an unsettled market), or which
carried a ``fetch_error``, or whose attachment was ``unverifiable``, does NOT satisfy
``_UNCAPTURED_SETTLED``'s ``NOT EXISTS`` (it requires ``fetch_error IS NULL AND
attachment = 'confirmed' AND venue_result <> ''``). Such a contract IS re-offered, and
a fresh capture INSERTs a NEW row — INSERT is not blocked by the append-only trigger —
which does carry a scalar. So the ROW keeps its NULL forever; the CONTRACT may still
acquire one. Only a contract already holding a clean, confirmed, non-empty verdict is
permanently without a scalar.

One more exception, from the same review: a capture whose scalar arrived NON-STRING is
refused and stored as NULL, yet still satisfies ``_UNCAPTURED_SETTLED`` (clean fetch,
confirmed attachment, non-empty verdict). So that contract is never re-offered either,
and never acquires a scalar.

WHAT A NULL IN THIS COLUMN MEANS
--------------------------------
Two things, and the table cannot tell you which: the venue omitted the key, or it sent
a non-string and the decode path refused to coerce it. The distinction lives on
``VenueDetermination.scalar_anomaly`` in memory and in a WARNING log; it is NOT stored.
That is deliberate — this table stores what SQL consumes, and nothing consumes the
anomaly — but it means a query over this column alone cannot separate "not published"
from "published unreadably". Every live probe to date returned strings.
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
