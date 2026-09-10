"""safe_timestamptz() + the dispatch pilot's queued-class expression index.

Revision ID: 067
Revises: 065
Create Date: 2026-09-10

Two things the dispatch pilot's claim path needs from the database, both
found by the PR #2173 panel (R5, R9).

**Why 067 and not 066 (panel round 2, S2).** A sibling branch also declares
``revision="066"`` / ``down_revision="065"``. Alembic keys
``alembic_version`` on the revision STRING, so whichever of the two stamped
first would make ``alembic upgrade head`` treat the OTHER as already
applied: its ``upgrade()`` never runs, ``safe_timestamptz`` never exists,
and every ``claim_next`` raises ``42883`` fleet-wide **while migrations
report success**. Nothing in the tree detects stamped-but-missing —
``scripts/check_migration_safety.py``'s ``check_heads`` shells ``alembic
heads`` against the LOCAL tree, which only ever holds one ``066``. So the
rule is: whichever lands second renumbers. If
``066_alpha_ledger_approval_counter`` lands first, this file's
``down_revision`` becomes ``"066"``; if this lands first, that file becomes
``068`` with ``down_revision="067"``. Either way there is exactly one head,
which ``check_migration_safety.py`` refuses to let a merge break. As a
belt-and-braces backstop, ``sibyl.dispatch.queue.claim_schema_error`` probes
for this function at driver startup, so a stamped-but-missing state is a
refusal to claim with one actionable line rather than a traceback flap.

**safe_timestamptz(text) -> timestamptz.** The claim query gates a
``::timestamptz`` cast of ``payload->>'acked_at'`` on a regex, and a regex
that matches a date PREFIX is not a parse: ``2026-99-99T99:99:99+00:00`` and
``2024-02-30T00:00:00+00:00`` both satisfy ``^\\d{4}-\\d{2}-\\d{2}`` and both
raise on the cast. Because the cast sits inside the ``WHERE`` of the claim's
``SELECT … FOR UPDATE SKIP LOCKED``, ONE hand-edited payload anywhere in the
queued set does not skip that row — it raises inside ``claim_next`` and halts
EVERY claim, fleet-wide, until a human finds it. A function whose body is a
cast inside ``EXCEPTION WHEN others THEN RETURN NULL`` moves that from
"halts the loop" to "this row was never acknowledged", which is the
conservative direction (an unacked row is skipped, never claimed early).

``STABLE``, not ``IMMUTABLE``: parsing a timestamp depends on the session's
``DateStyle``/``TimeZone`` GUCs, so it is honestly stable and must never be
used in an index expression. ``STRICT`` short-circuits the NULL input that
the ``COALESCE`` fallback then handles.

**Expression index on (payload->>'class') for status='queued'.** The pilot
claim filter adds a JSONB predicate that is not sargable against the plain
``status`` index, so every unsuccessful claim — which, with the pilot set
narrow, is most of them — scans the queued set. Partial on
``status='queued'`` because the claim only ever looks there.
"""

from __future__ import annotations

from alembic import op

revision: str = "067"
down_revision: str | None = "065"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION safe_timestamptz(txt text)
        RETURNS timestamptz
        LANGUAGE plpgsql
        STABLE
        STRICT
        AS $$
        BEGIN
            RETURN txt::timestamptz;
        EXCEPTION WHEN others THEN
            RETURN NULL;
        END;
        $$;
        """
    )
    op.execute(
        """
        COMMENT ON FUNCTION safe_timestamptz(text) IS
        'Parse a text timestamp, or NULL when it is not one. Used by '
        'sibyl.dispatch.queue.claim_next so a single hand-edited '
        'payload.acked_at cannot raise inside the FOR UPDATE SKIP LOCKED '
        'claim and halt every worker. NULL means never acknowledged.';
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dispatch_tasks_queued_class
        ON dispatch_tasks ((payload->>'class'))
        WHERE status = 'queued';
        """
    )


def downgrade() -> None:
    # SAFETY: both objects are created by THIS migration and nothing outside
    # the dispatch claim path reads either — the index is a pure planner aid
    # and the function is referenced only by SQL that queue.py composes at
    # call time. Dropping them loses no rows and no user data.
    op.execute("DROP INDEX IF EXISTS idx_dispatch_tasks_queued_class;")
    op.execute("DROP FUNCTION IF EXISTS safe_timestamptz(text);")
