"""venue_determination — the venue's own settlement verdict, transcribed (ADR-031 §1.0).

Revision ID: 069
Revises: 067
Create Date: 2026-09-17

WHY 069 AND NOT 066 OR 068
--------------------------
``main``'s head is ``067`` (``down_revision="065"``; ``066`` was never landed).
Two numbers below that are claimed by OPEN, unmerged PRs and taking either would
create a FILE collision rather than a chain re-point:

* ``066`` — PR #2082 (``066_alpha_ledger_approval_counter.py``)
* ``068`` — PRs #2233 and #2236 (both carry ``068_weather_target_provenance.py``)

``069`` collides with neither file. ``scripts/check_migration_safety.py`` refuses
multiple heads, so whichever of those PRs lands after this one re-points its
``down_revision`` to ``"069"`` — a one-line re-resolution the plan already budgets
("whoever lands second re-resolves"), and strictly cheaper than two files fighting
over one name.

WHAT THIS TABLE IS
------------------
ADR-031's precondition deliverable: a SECOND record of how a contract settled,
whose truth does not depend on any code of ours. The acceptance question is

    "if our parser is wrong about what this contract settles, does this column
     still hold the right answer?"

so every VENUE-sourced column here is the venue's own field stored **verbatim** —
no case folding, no ``yes``/``no`` → boolean mapping, no join through our contract
model, ticker→event table, strike geometry, side convention, settled outcome,
terminal book or ledger cash movement. Interpretation happens in the reader
(``scripts/check_determination_agreement.py``), never on the way in.

Three columns are OURS and are labelled as such:

* ``requested_ticker`` — the literal key we handed the venue (the ledger's
  ``contract_id``). Stored so ATTACHMENT is confirmable rather than assumed: a
  determination is only evidence about the contract we scored if the venue echoed
  back the identifier we asked about.
* ``domain`` — which ledger sweep fired the capture. Descriptive only; the
  agreement check joins on ``requested_ticker`` alone, never on this.
* ``attachment`` — ``confirmed`` iff ``venue_ticker`` is byte-identical to
  ``requested_ticker``; otherwise ``unverifiable``.

APPEND-ONLY, ENFORCED IN THE DATABASE
-------------------------------------
A capture is evidence about an instant, so a later capture APPENDS rather than
overwrites — two captures that disagree are the interesting case (a venue
restatement, or an unstable capture path), and an UPDATE would destroy exactly
that. The trigger below makes UPDATE and DELETE raise, so "append-only" is a
property of the table and not of the discipline of every future writer.

FAILED FETCHES ARE ROWS
-----------------------
A capture attempt that could not reach the venue is INSERTed with
``fetch_error``/``http_status`` set and ``venue_result`` NULL. ADR-031's predicted
death is a shrinking denominator — "fetches start failing intermittently, failures
become nulls, the comparison runs as an inner join, and the report says
``mismatches: 0``". Recording the failed attempt makes a dead capture path visible
as a row, and the agreement check still counts a settled ledger row with no USABLE
determination as a FAILURE, never as an excluded row.

NO OBSERVATION COLUMN, DELIBERATELY
-----------------------------------
ADR-031 asks for three things: the determination, the supporting official
observation, and the vintage. Kalshi's market endpoint supplies only the first.
The temperature behind a weather settlement comes from The Weather Company (see
``rules_primary``), a source we do not hold, and weather has no release vintage.
There is therefore NO observation column here: a column named "observation" that
held an NWS value we fetched ourselves would be our own number wearing the venue's
label, which is the precise failure ADR-031 §1.0 was written to exclude. The gap is
recorded in ``src/sibyl/reality/README.md`` and in ADR-031's "Open gaps" section.
"""

from __future__ import annotations

from alembic import op

revision: str = "069"
down_revision: str | None = "067"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS venue_determination (
            determination_id   UUID PRIMARY KEY,
            -- VENUE-SOURCED, VERBATIM -------------------------------------
            -- `ticker`, `result` and `status` exactly as the venue's JSON
            -- carried them. NULL means the field was absent from the response
            -- (or the fetch failed); '' means the venue sent an empty string,
            -- which is what an unsettled market's `result` looks like. The two
            -- are deliberately distinguishable.
            venue_ticker       TEXT,
            venue_result       TEXT,
            venue_status       TEXT,
            -- TRANSPORT ---------------------------------------------------
            fetched_at         TIMESTAMPTZ NOT NULL,
            http_status        INTEGER,
            fetch_error        TEXT,
            source_url         TEXT NOT NULL,
            -- OURS, LABELLED ----------------------------------------------
            venue              TEXT NOT NULL,
            requested_ticker   TEXT NOT NULL,
            domain             TEXT NOT NULL,
            attachment         TEXT NOT NULL,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT venue_determination_attachment_ck
                CHECK (attachment IN ('confirmed', 'unverifiable'))
        )
        """
    )
    # The agreement check's join key. Not UNIQUE: re-capture appends.
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_venue_determination_requested
            ON venue_determination (requested_ticker)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_venue_determination_domain_fetched
            ON venue_determination (domain, fetched_at)
        """
    )
    # Append-only, enforced by the database rather than by convention. Any
    # UPDATE or DELETE raises — including one issued by a future version of our
    # own writer, which is the point: a second record that our code can rewrite
    # is not a second record.
    op.execute(
        """
        CREATE OR REPLACE FUNCTION venue_determination_append_only()
        RETURNS trigger AS $$
        BEGIN
            RAISE EXCEPTION
                'venue_determination is append-only (ADR-031 §1.0); % refused',
                TG_OP;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    op.execute("DROP TRIGGER IF EXISTS venue_determination_no_mutate ON venue_determination")
    op.execute(
        """
        CREATE TRIGGER venue_determination_no_mutate
            BEFORE UPDATE OR DELETE ON venue_determination
            FOR EACH ROW EXECUTE FUNCTION venue_determination_append_only()
        """
    )


def downgrade() -> None:
    # SAFETY: `venue_determination` is created by THIS migration (069) and has no
    #         other writer or reader outside it. Downgrading below 069 removes a
    #         table that did not exist at 067, so there is no pre-existing data to
    #         lose. The trigger must go first — it refuses DELETE, and dropping
    #         the table with it attached would still succeed, but dropping the
    #         function it calls would not.
    op.execute("DROP TRIGGER IF EXISTS venue_determination_no_mutate ON venue_determination")
    op.execute("DROP FUNCTION IF EXISTS venue_determination_append_only()")
    # SAFETY: same justification as above — the table is introduced by 069.
    op.execute("DROP TABLE IF EXISTS venue_determination")
