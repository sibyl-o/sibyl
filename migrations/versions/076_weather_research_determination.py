"""weather_research_determination — the v4 20-series research capture's own determination table.

Revision ID: 076
Revises: 075
Create Date: 2026-10-23

WHY A SEPARATE TABLE (#2676, PM ruling B)
-----------------------------------------
``scripts/weather_v4_capture_determinations.py`` asks the venue for the determination of every
settled leg of the 20 v4 KXHIGH series, 15 of which nobody trades. Writing those rows into
``venue_determination`` would contaminate running instruments, and a ``domain`` label cannot
isolate them, because several readers of that table are domain-blind by design:

* ``scripts/weather_v4_capture.py`` ``gmk_venue``: the v4 falsifier's join, by
  ``venue_ticker like 'KXHIGH%-<day>-%'``;
* the weather straddle doctor probe (``doctor/probes/weather_straddle.py``);
* ``scripts/check_determination_agreement.py``: domain-wide on purpose
  (``determination_store.record`` documents ``domain`` as descriptive only);
* ``research/weather_fitness.py`` ``_EVENT_LEGS_SQL``: v3's scored leg sets, built from every
  ``domain='weather'`` row.

So the research capture writes HERE, and every existing reader of ``venue_determination``
stays byte-identical. ``DeterminationStore(table=...)`` admits exactly this name and the venue
table; nothing else in ``src/`` or ``scripts/`` names it except the capture itself and the
hunt's SQL (``scripts/hunt/sql/*.sql``), pinned by a test.

WHAT THIS TABLE IS
------------------
A schema CLONE of ``venue_determination`` as 069 + 070 + 073 + 074 leave it: the same
columns in the same order, with the same types, NOT NULLs, primary key, default and CHECK,
the same two indexes, and the same append-only trigger, each under its own name. Every
column's meaning is 069's, 070's, 073's or 074's docstring, unchanged. It is a TABLE, never a
view over ``venue_determination`` and never ``LIKE`` it: a later ``ALTER`` of either table is a
deliberate change to that table alone, and the clone test fails until the other is matched.

ADDITIVE ONLY
-------------
A new, empty table. Nothing that exists is altered, so applying 076 before the code deploys
is safe; the capture's INSERT fails on a database without it, so the migration goes first.
"""

from __future__ import annotations

from alembic import op

revision: str = "076"
down_revision: str | None = "075"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS weather_research_determination (
            determination_id   UUID PRIMARY KEY,
            -- VENUE-SOURCED, VERBATIM (069) -------------------------------
            venue_ticker       TEXT,
            venue_result       TEXT,
            venue_status       TEXT,
            -- TRANSPORT (069) ---------------------------------------------
            fetched_at         TIMESTAMPTZ NOT NULL,
            http_status        INTEGER,
            fetch_error        TEXT,
            source_url         TEXT NOT NULL,
            -- OURS, LABELLED (069) ----------------------------------------
            venue              TEXT NOT NULL,
            requested_ticker   TEXT NOT NULL,
            domain             TEXT NOT NULL,
            attachment         TEXT NOT NULL,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            -- VENUE-SOURCED, VERBATIM (070, 073, 074) ---------------------
            venue_expiration_value TEXT,
            venue_settlement_value TEXT,
            venue_rules_primary TEXT,
            CONSTRAINT weather_research_determination_attachment_ck
                CHECK (attachment IN ('confirmed', 'unverifiable'))
        )
        """
    )
    # The X-of-N and terms join key. Not UNIQUE: re-capture appends.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_weather_research_determination_requested
            ON weather_research_determination (requested_ticker)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_weather_research_determination_domain_fetched
            ON weather_research_determination (domain, fetched_at)
        """
    )
    # Append-only, enforced by the database, exactly as 069 does for venue_determination.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION weather_research_determination_append_only()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION
                'weather_research_determination is append-only (ADR-031 §1.0); % refused',
                TG_OP;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute(
        "DROP TRIGGER IF EXISTS weather_research_determination_no_mutate "
        "ON weather_research_determination"
    )
    op.execute(
        """
        CREATE TRIGGER weather_research_determination_no_mutate
            BEFORE UPDATE OR DELETE ON weather_research_determination
            FOR EACH ROW EXECUTE FUNCTION weather_research_determination_append_only()
        """
    )


def downgrade() -> None:
    # SAFETY: `weather_research_determination` is created by THIS migration (076). Its only
    #         writer is the v4 research capture and no settler, probe or agreement check
    #         reads it. Downgrading loses every research capture made while 076 was applied
    #         (the append-only trigger means none can be restated); stop the capture's timer
    #         and roll the code back first. The trigger and its function go before the table.
    op.execute(
        "DROP TRIGGER IF EXISTS weather_research_determination_no_mutate "
        "ON weather_research_determination"
    )
    op.execute("DROP FUNCTION IF EXISTS weather_research_determination_append_only()")
    # SAFETY: same justification as above — the table is introduced by 076.
    op.execute("DROP TABLE IF EXISTS weather_research_determination")
