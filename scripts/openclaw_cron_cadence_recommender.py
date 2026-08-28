"""Auto-tuning of OpenClaw cron cadences via lesson signal — Phase 8.

Reads the last 7d of `lessons` rows tagged `source LIKE 'gmk:%'` and
analyzes per-routine fire-vs-trigger ratios. When a routine fires
many times but rarely produces an actionable outcome (e.g. freshness
checks that consistently no-op), recommend a longer cadence. When a
routine fires rarely but each fire produces a noteworthy outcome,
recommend a shorter cadence or move it to a triggered topology.

Output is a `kind=synthesis` lesson row tagged `auto:cadence-tuner`
with `detail.recommendations` — a structured list the operator
applies manually (no auto-edit of cron files; this is advisory).

Usage:
    python scripts/openclaw_cron_cadence_recommender.py [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import logging
from collections import Counter
from typing import Any

logger = logging.getLogger("cadence-tuner")


# Heuristic thresholds — tuned for typical 7d windows.
NOOP_FIRE_RATIO_THRESHOLD = 0.95  # >95% no-op fires → cadence too tight
ACTIONABLE_FIRE_THRESHOLD = 5  # ≥5 actionable fires/week → cadence sane
SPARSE_ACTIONABLE_THRESHOLD = (
    3  # <3 actionable fires/week with avg gap > cadence → consider tightening
)
MIN_FIRES_FOR_RECOMMENDATION = 14  # Need at least 2 fires/day to have data


def _gather_routine_outcomes(days: int = 7) -> list[dict[str, Any]]:
    """Pull all gmk-source routine_outcome lessons from the last N days."""
    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()
    lessons = store.list_recent(
        kinds=["routine_outcome"],
        sources=["gmk:%"],
        days=days,
        limit=2000,
    )
    return [lesson.to_dict() for lesson in lessons]


def _classify(lesson: dict[str, Any]) -> str:
    """Classify a routine_outcome row as 'actionable' or 'noop'.

    Heuristics on the summary + detail JSON:
      - 'skip' / 'no-op' / 'NO_REPLY' / 'unchanged' / 'already' → noop
      - 'fail' / 'error' / 'TRIPPED' / 'alert' → actionable
      - everything else → actionable (give benefit of the doubt)
    """
    summary = (lesson.get("summary") or "").lower()
    detail = lesson.get("detail") or {}
    detail_action = (detail.get("action") or "").lower()

    if any(tok in summary for tok in ("skip", "no-op", "noop", "unchanged", "already")):
        return "noop"
    if detail_action in {"skip", "noop"}:
        return "noop"
    return "actionable"


def _summarize_routines(lessons: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Group lessons by source (routine name), classify, count, and stats."""
    by_routine: dict[str, list[dict[str, Any]]] = {}
    for lesson in lessons:
        src = lesson.get("source") or "?"
        # Strip the 'gmk:' prefix for readability in recommendations.
        name = src[4:] if src.startswith("gmk:") else src
        by_routine.setdefault(name, []).append(lesson)

    summary: dict[str, dict[str, Any]] = {}
    for name, rows in by_routine.items():
        counts = Counter(_classify(r) for r in rows)
        n_total = len(rows)
        n_actionable = counts.get("actionable", 0)
        n_noop = counts.get("noop", 0)
        ratio_noop = n_noop / n_total if n_total else 0.0
        summary[name] = {
            "n_total_fires": n_total,
            "n_actionable": n_actionable,
            "n_noop": n_noop,
            "ratio_noop": round(ratio_noop, 3),
        }
    return summary


def _recommend(name: str, stats: dict[str, Any]) -> str | None:
    """Return a one-line recommendation string, or None if no change advised."""
    n = stats["n_total_fires"]
    ratio_noop = stats["ratio_noop"]
    n_actionable = stats["n_actionable"]

    if n < MIN_FIRES_FOR_RECOMMENDATION:
        # Not enough data for a recommendation either way.
        return None

    if ratio_noop >= NOOP_FIRE_RATIO_THRESHOLD and n_actionable < ACTIONABLE_FIRE_THRESHOLD:
        # Lots of fires, almost all no-op — cadence too tight.
        return (
            f"{name}: {n} fires, {ratio_noop:.0%} no-op, only {n_actionable} actionable "
            f"in 7d → consider HALVING fire frequency (e.g. 1m → 2m)"
        )

    if n_actionable >= ACTIONABLE_FIRE_THRESHOLD * 3 and ratio_noop < 0.3:
        # Most fires actionable — could mean we're missing fires between cadences.
        return (
            f"{name}: {n} fires, {n_actionable} actionable ({(1 - ratio_noop):.0%}) "
            f"in 7d → could TIGHTEN to catch faster signals (or convert to event-triggered)"
        )

    return None


def _write_synthesis(
    summary: dict[str, dict[str, Any]],
    recommendations: list[str],
    *,
    dry_run: bool,
) -> int | None:
    """Persist a kind=synthesis lesson tagged auto:cadence-tuner."""
    if dry_run:
        return None

    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()
    n_changes = len(recommendations)
    head = (
        f"cron cadence audit: {n_changes} recommendation(s) across "
        f"{len(summary)} routine(s) over last 7d"
    )
    detail = {
        "stats": summary,
        "recommendations": recommendations,
    }
    return store.write(
        source="auto:cadence-tuner",
        kind="synthesis",
        summary=head,
        detail=detail,
        domain="meta",
        confidence=0.6,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print analysis without writing the lesson row",
    )
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    logger.info("[cadence-tuner] gathering routine_outcome lessons (%dd)...", args.days)
    lessons = _gather_routine_outcomes(args.days)
    logger.info("[cadence-tuner] %d rows", len(lessons))
    if not lessons:
        logger.info("[cadence-tuner] no data; skipping")
        return 0

    summary = _summarize_routines(lessons)
    logger.info("[cadence-tuner] %d distinct routines", len(summary))

    recommendations: list[str] = []
    for name, stats in sorted(summary.items()):
        rec = _recommend(name, stats)
        if rec:
            recommendations.append(rec)
            logger.info("  REC: %s", rec)
        else:
            logger.info(
                "  ok:  %s (n=%d, noop=%.0f%%, actionable=%d)",
                name,
                stats["n_total_fires"],
                stats["ratio_noop"] * 100,
                stats["n_actionable"],
            )

    if not recommendations:
        logger.info("[cadence-tuner] no cadence changes recommended this pass")
        return 0

    lesson_id = _write_synthesis(summary, recommendations, dry_run=args.dry_run)
    if args.dry_run:
        print(
            f"[cadence-tuner] DRY RUN: would write synthesis lesson with {len(recommendations)} recs"
        )
    else:
        print(
            f"[cadence-tuner] wrote synthesis lesson_id={lesson_id} with {len(recommendations)} recs"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
