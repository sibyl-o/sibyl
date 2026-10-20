"""nfl_prop_market_terms — the rules text each NFL prop market names, verbatim, per version.

Revision ID: 075
Revises: 074
Create Date: 2026-10-20

WHY
---
The hourly prop capture (``scripts/capture_nfl_prop_ladders.py``) reads every open
``KXNFL*`` prop market from ``GET /markets``, and that body carries each market's
``rules_primary`` and ``rules_secondary``: the venue's own statement of what the contract
settles on. ``parse_market_listing`` dropped both, so 064's tables hold the quotes and the
verdicts but not the terms, and nothing we keep says what event a rung was a bet on. The
listing parser now returns the text when asked (``with_rules=True``, opt-in), and the
capture writes it here.

WHY NOT venue_determination
---------------------------
``venue_determination`` (069/070/073/074) is the weather lane's append-only per-capture
settlement record, with its own trigger, probe and readers. These rows are a different
shape (one row per DISTINCT text per ticker, not per capture), from a different domain,
and they do not record a determination. Sharing the table would put NFL rows in front of
every weather reader of it.

ONE ROW PER (ticker, text version)
----------------------------------
``rules_sha256`` is the sha256 hex digest of
``json.dumps([rules_primary, rules_secondary], ensure_ascii=False).encode("utf-8")``,
computed in exactly one place (``sibyl.domains.nfl_props.store.rules_sha256``). The JSON
list keeps NULL (``null``) apart from ``""`` (``""``) and keeps the two fields apart from
each other, which a plain concatenation would not. ``UNIQUE (ticker, rules_sha256)``
makes the writer idempotent: the same text seen again only advances ``last_seen_at``;
an edited text is a second row for the same ticker. The API serves only a market's
CURRENT text, so this table is the only record that it ever changed.

* ``observed_at`` — the read time of the response the text was FIRST seen in (the
  capture's per-response ``read_at``). Never updated.
* ``last_seen_at`` — the latest such read time. The upsert only ever moves it forward
  (``GREATEST``); it never touches ``observed_at`` or the text.
* ``rules_primary`` / ``rules_secondary`` — verbatim TEXT, NULL when the key was absent or
  its value was not a string. A market with BOTH NULL is not written (the capture counts
  it as ``terms_missing``).

ADDITIVE ONLY
-------------
A new table nothing else reads or writes. Applying 075 before the code deploys is safe;
the code's terms write is non-fatal (logged and counted as ``terms_failed``), so the code
before 075 still captures snapshots, but the migration goes first (the PM applies it).
"""

from __future__ import annotations

from alembic import op

revision: str = "075"
down_revision: str | None = "074"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


NFL_PROP_MARKET_TERMS_DDL = """
CREATE TABLE IF NOT EXISTS nfl_prop_market_terms (
    ticker           TEXT NOT NULL,
    event_ticker     TEXT,
    rules_primary    TEXT,          -- verbatim; NULL = key absent or value not a string
    rules_secondary  TEXT,          -- verbatim; NULL = key absent or value not a string
    rules_sha256     TEXT NOT NULL, -- sha256(json.dumps([rp, rs], ensure_ascii=False))
    observed_at      TIMESTAMPTZ NOT NULL,  -- read time of the response first showing it
    last_seen_at     TIMESTAMPTZ NOT NULL,  -- read time of the latest such response
    CONSTRAINT nfl_prop_market_terms_ticker_sha_key UNIQUE (ticker, rules_sha256)
)
"""


def upgrade() -> None:
    op.execute("SET lock_timeout = '10s'")
    op.execute(NFL_PROP_MARKET_TERMS_DDL)


def downgrade() -> None:
    # SAFETY: the table is introduced by THIS migration and nothing else reads it.
    #         Downgrading loses every rules text captured while 075 was applied,
    #         unrecoverably (the venue serves only a market's CURRENT text), and the
    #         capture's terms write then fails (non-fatally) every hour. Downgrade only
    #         a database whose terms you are willing to lose, after rolling the code back.
    op.execute("DROP TABLE IF EXISTS nfl_prop_market_terms")
