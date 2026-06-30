"""Relabel equities series metric_kind 'rank_ic' -> 'composite_rank_ic'.

Revision ID: 047
Revises: 046
Create Date: 2026-06-30

ADR-021 measurement-ruler fix (#20 — the mislabel-bug class). The equities
``model_performance_series`` rows were persisted under ``metric_kind='rank_ic'``,
but the value they carry is the 7-source FESTINA CONVICTION COMPOSITE's
cross-sectional IC (with the row's ``model_id`` in the equity-signal slot), NOT
that model_id's STANDALONE predictive IC. A row keyed
``(model_id=equities_v7, metric_kind=rank_ic, rank_ic=-0.15)`` therefore read as
"v7 is broken" when it actually measured the composite at a non-native horizon.

The code now persists / reads / pre-registers this series under the
self-documenting ``EQUITIES_COMPOSITE_METRIC_KIND='composite_rank_ic'`` constant
(scoreboard_metrics). This migration relabels the EXISTING equities rows to match,
so they are not orphaned from the new read-path (which filters on the new kind) and
so the historical rows stop mislabelling v7.

SAFETY:
* DOMAIN-SCOPED — only ``domain='equities'`` rows are touched. The generic
  ``metric_kind='rank_ic'`` that NFL's binary scoreboard shares for its rank_ic
  COLUMN (its ``metric_kind`` is 'brier', but rank_ic-kind rows can exist) is left
  untouched: a strict ``domain='equities'`` predicate.
* ``metric_kind`` is NOT part of the migration-041/046 natural key, so this pure
  column UPDATE cannot collide on the upsert constraint.
* Idempotent and reversible. No equities live-confirmation pre-registration is
  active today (equities is not promoting), so no in-flight paired comparison
  depends on the old label.
"""

from __future__ import annotations

from alembic import op

revision: str = "047"
down_revision: str | None = "046"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    # (1) The series rows. metric_kind is NOT in this table's natural key, so each key
    # already holds exactly one row (a rank_ic and a composite_rank_ic row for the same
    # key cannot both exist) — the relabel can never create a duplicate.
    op.execute(
        "UPDATE model_performance_series "
        "SET metric_kind = 'composite_rank_ic' "
        "WHERE domain = 'equities' AND metric_kind = 'rank_ic'"
    )
    # (2) The live-gate pre-registrations (promotion_trial_registry, migration 044) —
    # keep the frozen prereg key consistent with the new series/comparison metric_kind
    # so a re-registration can't mint a duplicate trial under the new kind. metric_kind
    # IS in THIS table's unique key (model_id, model_version, domain, metric_kind), so
    # the NOT EXISTS guard makes the relabel collision-proof + idempotent regardless of
    # code/migration deploy order.
    op.execute(
        "UPDATE promotion_trial_registry t "
        "SET metric_kind = 'composite_rank_ic' "
        "WHERE t.domain = 'equities' AND t.metric_kind = 'rank_ic' "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM promotion_trial_registry t2 "
        "  WHERE t2.model_id = t.model_id AND t2.model_version = t.model_version "
        "  AND t2.domain = t.domain AND t2.metric_kind = 'composite_rank_ic')"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE promotion_trial_registry t "
        "SET metric_kind = 'rank_ic' "
        "WHERE t.domain = 'equities' AND t.metric_kind = 'composite_rank_ic' "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM promotion_trial_registry t2 "
        "  WHERE t2.model_id = t.model_id AND t2.model_version = t.model_version "
        "  AND t2.domain = t.domain AND t2.metric_kind = 'rank_ic')"
    )
    op.execute(
        "UPDATE model_performance_series "
        "SET metric_kind = 'rank_ic' "
        "WHERE domain = 'equities' AND metric_kind = 'composite_rank_ic'"
    )
