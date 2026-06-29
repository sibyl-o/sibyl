"""operator_override_audit — immutable promote-against-the-live-verdict log (ADR-021 PR-D).

Revision ID: 045
Revises: 044
Create Date: 2026-06-28

PR-C made the live-settled verdict (INSUFFICIENT / NON_INFERIORITY / SUPERIORITY /
FAIL) enter the promotion picture; PR-D makes the human ``/promote_from_shadow``
sign-off READ that verdict instead of rubber-stamping it. This table is the
anti-gaming spine of that sign-off: when an operator promotes a shadow challenger
AGAINST a non-passing live verdict (the gate said BLOCK or INSUFFICIENT), the
override is recorded here — immutably, with a REQUIRED justification — so a
challenger can never be silently shopped past a failing measurement.

THE GAP THIS CLOSES
-------------------
Without an override ledger, the live gate is theatre: an operator could promote
every challenger "anyway" and nothing would record that the measurement said no.
The verdict surface (``autopilot.promotion_candidates``) computes the combined
backtest+live picture; the promote path (``cli/models_cli.model_promote_from_shadow_impl``)
refuses to override a non-passing live verdict without a justification and writes
one row here per override. The portal ``promotion`` page surfaces the log read-only.

Append-only by construction: rows are INSERTed (never UPDATEd/DELETEd) by the
promote path. ``justification`` is NOT NULL + non-empty (CHECK) so the audit can
never carry a blank reason. ``model_version`` is the FROZEN challenger version at
override time.

Additive, no backfill: created empty; written going forward by
``autopilot.promotion_candidates.record_operator_override``.
"""

from __future__ import annotations

from alembic import op

revision: str = "045"
down_revision: str | None = "044"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS operator_override_audit (
            override_id     BIGSERIAL PRIMARY KEY,
            model_id        TEXT NOT NULL,
            model_version   INTEGER NOT NULL,
            domain          TEXT NOT NULL,
            -- The live verdict AT override time (e.g. fail_degradation, insufficient)
            live_verdict    TEXT NOT NULL,
            live_reason     TEXT,
            -- REQUIRED operator justification (the anti-rubber-stamp record)
            justification   TEXT NOT NULL,
            operator        TEXT NOT NULL,
            overridden_at   TIMESTAMPTZ NOT NULL DEFAULT now(),

            CONSTRAINT operator_override_audit_justification_nonempty
                CHECK (length(btrim(justification)) > 0)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_ooa_domain_model
            ON operator_override_audit (domain, model_id, model_version)
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_ooa_overridden_at
            ON operator_override_audit (overridden_at DESC)
        """
    )


def downgrade() -> None:
    # SAFETY: additive table introduced in 045; created empty + only written by the
    # PR-D override path going forward. No other object depends on it.
    op.execute("DROP TABLE IF EXISTS operator_override_audit CASCADE")
