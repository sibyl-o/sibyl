"""research_verdicts — append-only terminal-decision archive (Phase 1 spine).

Revision ID: 063
Revises: 062
Create Date: 2026-08-27

The archive half of a compounding research loop. ``promotion_trial_registry``
(044) deliberately has no verdict column — the Layer-1 verdict is computed on
read so it reflects live-settled evidence as of now. That is correct for a
CURRENT-RELEVANCE model, and it is also why nothing accumulates: there is no
insertion target for a negative conclusion. This table is the separate,
permanent archive. It does not replace the on-read verdict; writers snapshot it
at terminal moments.

Three properties are enforced here rather than by convention:

* **Append-only, by trigger.** ``strategy_trials`` (051) holds its monotonicity
  by convention plus a quarantine prefix; this table holds it in the database.
  Correcting a row is a NEW row with ``stage='correction'`` and
  ``reason_detail.corrects_verdict_id``.
* **regime_label and regime_asof are paired.** A label with no as-of date is
  unrepresentable, so a NULL label can never be silently read as a bucket.
  ``alpha_event_ledger.regime_id`` carries 1,113,233 rows of the literal ``1``
  because a missing signal defaulted to "neutral"; the paired CHECK is what
  stops that recurring here.
* **regime_asof strictly precedes decided_at.** The label is read one business
  day back because ``VIXCLS`` for day D is stamped ``D 00:00`` but is D's close,
  published ~21:15 UTC. An equality constraint would re-admit that ~21h
  lookahead.

Deliberately NOT indexed on ``subject_id``: identity is ``subject_fingerprint``,
a content hash of the hypothesis definition. Re-running a failed idea under a
new name must not detach it from its history.

Design: ``docs/superpowers/specs/2026-08-27-research-verdicts-design.md``.
"""

from __future__ import annotations

from alembic import op

revision: str = "063"
down_revision: str | None = "062"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS research_verdicts (
            verdict_id          BIGSERIAL PRIMARY KEY,
            subject_kind        TEXT NOT NULL,
            subject_id          TEXT NOT NULL,
            subject_fingerprint TEXT NOT NULL,
            subject_version     INTEGER,
            domain              TEXT NOT NULL,
            trial_id            BIGINT REFERENCES promotion_trial_registry(trial_id),
            idempotency_key     TEXT NOT NULL,
            outcome             TEXT NOT NULL,
            stage               TEXT NOT NULL,
            reason_code         TEXT NOT NULL,
            reason_detail       JSONB,
            bar                 JSONB,
            decided_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
            evidence_start      TIMESTAMPTZ,
            evidence_end        TIMESTAMPTZ,
            n_observations      INTEGER,
            regime_label        TEXT,
            regime_asof         DATE,
            regime_inputs       JSONB,
            regime_inputs_hash  TEXT,
            regime_taxonomy     TEXT,
            build_sha           TEXT,
            source              TEXT NOT NULL,
            written_by          TEXT NOT NULL,
            write_trigger       TEXT NOT NULL,

            CONSTRAINT research_verdicts_outcome_ck
                CHECK (outcome IN ('PASS','FAIL','INSUFFICIENT','ABANDONED')),
            CONSTRAINT research_verdicts_regime_pair_ck
                CHECK ((regime_label IS NULL) = (regime_asof IS NULL)),
            CONSTRAINT research_verdicts_regime_lag_ck
                CHECK (regime_asof IS NULL OR regime_asof < decided_at::date),
            CONSTRAINT research_verdicts_idem_uq
                UNIQUE (idempotency_key)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_research_verdicts_subject
            ON research_verdicts (domain, subject_kind, subject_fingerprint)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_research_verdicts_regime
            ON research_verdicts (regime_taxonomy, regime_label)
            WHERE regime_label IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_research_verdicts_decided
            ON research_verdicts (decided_at DESC)
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION research_verdicts_append_only()
        RETURNS TRIGGER AS $$
        BEGIN
            RAISE EXCEPTION
                'research_verdicts is append-only: % rejected. Correct a row by '
                'INSERTing a new one with stage=''correction'' and '
                'reason_detail.corrects_verdict_id.', TG_OP;
        END;
        $$ LANGUAGE plpgsql
        """
    )
    # DROP-then-CREATE rather than a bare CREATE: CREATE TRIGGER has no
    # IF NOT EXISTS, so a re-run of this migration on a partially-applied
    # database would otherwise abort here.
    op.execute("DROP TRIGGER IF EXISTS research_verdicts_no_mutate ON research_verdicts")
    op.execute(
        """
        CREATE TRIGGER research_verdicts_no_mutate
            BEFORE UPDATE OR DELETE ON research_verdicts
            FOR EACH ROW EXECUTE FUNCTION research_verdicts_append_only()
        """
    )
    # A FOR EACH ROW trigger does NOT fire on TRUNCATE, so the row-level trigger
    # above leaves `TRUNCATE research_verdicts` free to erase the whole archive.
    # TRUNCATE is statement-level only, hence the separate FOR EACH STATEMENT
    # trigger. Without this the append-only claim is simply false.
    op.execute("DROP TRIGGER IF EXISTS research_verdicts_no_truncate ON research_verdicts")
    # SAFETY: this statement DESTROYS NO DATA — it is the opposite. The word
    # TRUNCATE appears because the trigger's event is `BEFORE TRUNCATE`, i.e. it
    # BLOCKS truncation of research_verdicts. Nothing here deletes rows; the
    # trigger function only ever RAISEs.
    op.execute(
        """
        CREATE TRIGGER research_verdicts_no_truncate
            BEFORE TRUNCATE ON research_verdicts
            FOR EACH STATEMENT EXECUTE FUNCTION research_verdicts_append_only()
        """
    )


def downgrade() -> None:
    # SAFETY: additive table introduced in 063, created empty, no other object
    # depends on it. The trigger and its function go with it — leaving an orphan
    # function behind would break the next upgrade's CREATE OR REPLACE ordering.
    op.execute("DROP TRIGGER IF EXISTS research_verdicts_no_truncate ON research_verdicts")
    op.execute("DROP TRIGGER IF EXISTS research_verdicts_no_mutate ON research_verdicts")
    op.execute("DROP TABLE IF EXISTS research_verdicts CASCADE")
    op.execute("DROP FUNCTION IF EXISTS research_verdicts_append_only()")
