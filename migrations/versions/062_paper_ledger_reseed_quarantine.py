"""paper-ledger reseed: preserve what the healer deletes, and count how often it fires.

`reseed_events` is DELETE-all-then-INSERT for a `(domain, account)` book. It is
reached two ways: an operator running `scripts/paper_ledger_reseed.py --execute`,
and — the problem — AUTOMATICALLY at every book boot from
`cli/factory._shadow_reseed_on_boot` whenever the shadow log stops folding back to
the checkpoint.

WHAT THAT COST, measured. The automatic path fired 5 times in 30 days
(weather_ensemble x3, futures, mlb). On 2026-08-04 21:34 it deleted the 26 fills
that were the sole evidence for the split-identity bug PR #1697 went on to fix —
and the drift it was "healing" WAS that bug's symptom: fills recorded under one
domain, settlements under another, so the log showed purchases that never settled.
The healer erased the symptom and the evidence, the book came back looking clean,
and the defect re-accumulated until the next restart. Its own WARNING says
"investigate the live emitter coverage if it recurs every boot"; it recurred three
times on one book and nothing consumed the line.

TWO PROPERTIES, ONE TABLE.

1. PRESERVE, DON'T DELETE. Rows are copied here inside the SAME transaction as the
   DELETE, so a reseed is auditable and reversible. This is the house pattern, not
   a new invention: the 1.03M fabricated 50c price rows were quarantined rather
   than dropped, and the 276 mis-tagged `state.json` rows got a backup table before
   they were re-tagged.

2. COUNT RECURRENCE. `reseed_batch_id` groups one reseed, so
   `count(DISTINCT reseed_batch_id)` per book is the recurrence counter the boot
   path needs to tell "possibly-benign first heal" from "a live defect healing
   itself in a loop". A first occurrence has a known-benign explanation (the
   `from_checkpoint` restore gap, documented in `_shadow_reseed_on_boot`); a second
   does not.

Deliberately NOT a foreign key to `paper_ledger_events`: the referent is deleted by
construction, which is the entire point.

Revision ID: 062
Revises: 061
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "062"
down_revision: str | None = "061"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.create_table(
        "paper_ledger_reseed_quarantine",
        # --- provenance of the reseed that displaced these rows ---
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column(
            "reseed_batch_id",
            sa.Text(),
            nullable=False,
            comment="One id per reseed call; count(DISTINCT) per book = recurrence counter.",
        ),
        sa.Column(
            "reseed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "reseed_reason",
            sa.Text(),
            nullable=True,
            comment="Free text from the caller, e.g. 'boot_drift' or 'operator_reseed'.",
        ),
        # --- the displaced row, verbatim. Same columns as paper_ledger_events,
        # --- including its original `seq`, so the log is reconstructable.
        sa.Column("orig_seq", sa.BigInteger(), nullable=True),
        sa.Column("domain", sa.Text(), nullable=False),
        sa.Column("account", sa.Text(), nullable=False),
        sa.Column("event_type", sa.Text(), nullable=False),
        sa.Column("contract_id", sa.Text(), nullable=False),
        sa.Column("side", sa.Text(), nullable=True),
        sa.Column("quantity", sa.Integer(), nullable=True),
        sa.Column("price_cents", sa.BigInteger(), nullable=True),
        sa.Column("fee_cents", sa.BigInteger(), nullable=True),
        sa.Column("multiplier", sa.Integer(), nullable=True),
        sa.Column("realized_pnl_cents", sa.BigInteger(), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("trace_id", sa.Text(), nullable=True),
        sa.Column("idempotency_key", sa.Text(), nullable=True),
        # TYPES MIRROR `paper_ledger_events` EXACTLY, including `text` rather than
        # `varchar`. Postgres treats an unbounded varchar as text, so this is not a
        # truncation risk — but a name-and-type parity test is only meaningful if
        # the two tables genuinely match, and the test that caught this (a source
        # `ALTER COLUMN ... TYPE bigint` is the case that DOES lose data) has to be
        # green on the honest schema, not calibrated around a known divergence.
    )
    # The recurrence count is read on every book boot, so it gets an index.
    op.create_index(
        "idx_reseed_quarantine_book",
        "paper_ledger_reseed_quarantine",
        ["domain", "account", "reseed_at"],
    )
    # NO unique constraint on (domain, account, idempotency_key): the same row may
    # legitimately be quarantined more than once across repeated reseeds, and that
    # repetition is exactly the signal worth keeping.


def downgrade() -> None:
    op.drop_index("idx_reseed_quarantine_book", table_name="paper_ledger_reseed_quarantine")
    op.drop_table("paper_ledger_reseed_quarantine")
