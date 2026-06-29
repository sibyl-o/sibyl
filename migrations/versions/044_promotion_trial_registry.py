"""promotion_trial_registry — pre-registered live-gate trials (ADR-021 Phase-2 PR-C).

Revision ID: 044
Revises: 043
Create Date: 2026-06-28

PR-C wires the live-settled measurement into the promotion verdict (the AND-gate:
``promote = Layer0_backtest ∧ Layer1_live``). This table is the anti
hypothesis-shopping spine of Layer 1.

THE GAP THIS CLOSES
-------------------
The LLM-driven flywheel generates endless challengers; without pre-registration a
gate that compares "challenger live IC vs *current* production over *whatever* window"
is gameable — the incumbent, metric, comparison window, and bar could all be chosen
*after* seeing the data. Pre-registration freezes the trial at the moment a challenger
earns the ``shadow_production`` label: the FROZEN incumbent (model_id + version), the
metric_kind, and the graduated-rule thresholds (min_n / superiority_n / epsilon /
margin / max_mismatch_frac). ``live_confirmation`` reads this record — so it compares
against the pre-registered incumbent (never a re-resolved current production) on the
pre-registered metric with the pre-registered bar.

Idempotency: the natural key ``(model_id, model_version, domain, metric_kind)`` with
``ON CONFLICT DO NOTHING`` means the FIRST registration wins — re-running the autopilot
cannot move the goalposts. A challenger with no row here is INSUFFICIENT (an
unregistered trial cannot be confirmed).

Additive, no backfill: created empty; rows are written going forward by
``autopilot.live_confirmation.pre_register_trial`` at shadow promotion.
"""

from __future__ import annotations

from alembic import op

revision: str = "044"
down_revision: str | None = "043"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS promotion_trial_registry (
            trial_id            BIGSERIAL PRIMARY KEY,
            model_id            TEXT NOT NULL,
            model_version       INTEGER NOT NULL,
            domain              TEXT NOT NULL,
            metric_kind         TEXT NOT NULL,
            -- FROZEN graduated-rule thresholds (the bar can't be edited mid-trial)
            min_n               INTEGER NOT NULL,
            superiority_n       INTEGER NOT NULL,
            epsilon_degradation DOUBLE PRECISION NOT NULL,
            margin              DOUBLE PRECISION NOT NULL,
            max_mismatch_frac   DOUBLE PRECISION NOT NULL,
            -- FROZEN incumbent baseline (never a re-resolved current production)
            incumbent_id        TEXT NOT NULL,
            incumbent_version   INTEGER NOT NULL,
            registered_at       TIMESTAMPTZ NOT NULL DEFAULT now(),

            CONSTRAINT promotion_trial_registry_natural_key
                UNIQUE (model_id, model_version, domain, metric_kind)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS ix_ptr_domain_model
            ON promotion_trial_registry (domain, model_id, model_version)
        """
    )


def downgrade() -> None:
    # SAFETY: additive table introduced in 044; created empty + only written by the
    # PR-C live gate going forward. No other object depends on it.
    op.execute("DROP TABLE IF EXISTS promotion_trial_registry CASCADE")
