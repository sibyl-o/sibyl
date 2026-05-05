"""Auto-deprecate lessons whose conditioned cohort underperforms.

Once trades carry attribution (Phase 2.2) and the conditioning eval
(Phase 3.4) can compute per-lesson PnL, the natural extension is:
*lessons whose presence consistently coincides with worse trades are
the opposite of useful*. This module finds them and marks them
superseded so the synthesizer + relevance scorer stop surfacing them.

Algorithm:

1. Compute ``pnl_by_lesson`` over the recent window via
   :class:`TradesAttribution`.
2. For each row where ``n_trades >= min_n`` AND ``mean_pnl_cents <
   neg_threshold_cents``, treat the lesson as a deprecation candidate.
3. Write a single ``kind="auto_deprecation"`` lesson per candidate,
   summarizing the cohort's PnL.
4. Call ``LessonsStore.supersede(old_id, new_id)`` so future
   ``relevant_to`` calls skip the underperformer (it filters
   ``superseded_by IS NOT NULL``).

The threshold + min_n defaults are conservative: 30 trades with
mean PnL below -100¢ before a lesson gets killed. Operators can tune
when they wire this into a routine.

Idempotent: if a lesson is already superseded, it's skipped — re-runs
won't double-deprecate.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sibyl.learning.lessons import LessonsStore
from sibyl.positions.attribution import TradesAttribution

logger = logging.getLogger(__name__)


# Deprecation gates — operator-tunable.
DEFAULT_MIN_TRADES = 30
DEFAULT_NEG_PNL_THRESHOLD_CENTS = -100  # mean PnL must be below this to deprecate
DEFAULT_MAX_DEPRECATIONS_PER_RUN = 5  # bound the blast radius


@dataclass
class DeprecationOutcome:
    """One lesson's deprecation result."""

    old_lesson_id: int
    new_lesson_id: int
    n_trades: int
    sum_pnl_cents: int
    mean_pnl_cents: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "old_lesson_id": self.old_lesson_id,
            "new_lesson_id": self.new_lesson_id,
            "n_trades": self.n_trades,
            "sum_pnl_cents": self.sum_pnl_cents,
            "mean_pnl_cents": self.mean_pnl_cents,
        }


@dataclass
class DeprecationReport:
    n_evaluated: int = 0
    n_deprecated: int = 0
    n_skipped_already_superseded: int = 0
    deprecated: list[DeprecationOutcome] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "n_evaluated": self.n_evaluated,
            "n_deprecated": self.n_deprecated,
            "n_skipped_already_superseded": self.n_skipped_already_superseded,
            "deprecated": [d.to_dict() for d in self.deprecated],
        }


def auto_deprecate_underperformers(
    *,
    domain: str | None = None,
    since: datetime | None = None,
    min_trades: int = DEFAULT_MIN_TRADES,
    neg_threshold_cents: int = DEFAULT_NEG_PNL_THRESHOLD_CENTS,
    max_deprecations: int = DEFAULT_MAX_DEPRECATIONS_PER_RUN,
    attribution: TradesAttribution | None = None,
    store: LessonsStore | None = None,
) -> DeprecationReport:
    """Find + supersede lessons whose cohort PnL is underperforming.

    Returns the :class:`DeprecationReport`. Logs at INFO for each
    deprecation; never raises on individual lesson errors (a single
    bad write shouldn't take down the whole pass).
    """
    attribution = attribution or TradesAttribution()
    store = store or LessonsStore()

    rows = attribution.pnl_by_lesson(domain=domain, since=since)
    report = DeprecationReport(n_evaluated=len(rows))

    for row in rows:
        if report.n_deprecated >= max_deprecations:
            logger.info(
                "auto_deprecate: hit max_deprecations cap (%d); stopping",
                max_deprecations,
            )
            break

        n_trades = int(row["n_trades"])
        sum_pnl = int(row["sum_pnl_cents"])
        if n_trades < min_trades:
            continue
        mean_pnl = sum_pnl / n_trades
        if mean_pnl >= neg_threshold_cents:
            continue

        old_id = int(row["lesson_id"])

        # Idempotency: skip if already superseded.
        existing = store.list_recent(days=365, limit=1000)
        already = next(
            (ll for ll in existing if ll.id == old_id and ll.superseded_by is not None),
            None,
        )
        if already is not None:
            report.n_skipped_already_superseded += 1
            continue

        # Write the auto_deprecation lesson explaining the kill.
        summary = (
            f"auto-deprecated lesson #{old_id}: cohort PnL "
            f"{mean_pnl:.0f}¢ × {n_trades} trades = {sum_pnl}¢"
        )
        try:
            new_id = int(
                store.write(
                    source="auto:auto_deprecate",
                    kind="auto_deprecation",
                    summary=summary[:120],
                    detail={
                        "supersedes_lesson_id": old_id,
                        "n_trades": n_trades,
                        "mean_pnl_cents": mean_pnl,
                        "sum_pnl_cents": sum_pnl,
                        "domain_filter": domain,
                    },
                    domain="meta",
                    confidence=0.7,
                )
            )
            store.supersede(old_id=old_id, new_id=new_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("auto_deprecate failed for lesson %d: %s", old_id, exc)
            continue

        report.n_deprecated += 1
        report.deprecated.append(
            DeprecationOutcome(
                old_lesson_id=old_id,
                new_lesson_id=new_id,
                n_trades=n_trades,
                sum_pnl_cents=sum_pnl,
                mean_pnl_cents=mean_pnl,
            )
        )
        logger.info(
            "auto_deprecate: lesson %d → superseded by %d (mean %.0f¢ × %d)",
            old_id,
            new_id,
            mean_pnl,
            n_trades,
        )

    return report
