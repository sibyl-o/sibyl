"""Recurring-anomaly meta-detector.

Today's per-anomaly triage (``scripts/triage_anomalies.py``) decides
DISMISS / WATCH / OPEN_TICKET / HALT one fire at a time. If the same
anomaly fires N times in a window and all get DISMISS verdicts, that
*pattern* is itself a signal worth surfacing — but the per-anomaly
agent never sees it.

This script clusters last-N-days of ``kind=anomaly`` lessons by their
``dedup_key`` prefix (the existing 5 prefixes from
``sibyl.learning.anomaly_router``: settlement_loss, drift, flash_crash,
alpha_decay, regime_change) and escalates any cluster of size ≥ 5
where the DISMISS rate exceeds 0.8 by:

1. Enqueuing a single ``HYPOTHESIS`` ticket in ``research_queue`` with
   ``payload.recurring=True`` plus the cluster's sample lesson IDs.
2. Writing a ``kind=manual source=auto:recurring-detector`` lesson so
   the next synthesizer pass folds it into the weekly synthesis.

Per-cluster dedup: we mark each cluster with a deterministic key and
skip if a recurring-detector lesson already exists for that key in the
window — re-runs are idempotent.

Wired as a daily systemd timer at 11:00 UTC (between the daily
synthesizer at 10:30 UTC and the morning ops digest at 13:00 UTC, so
``/whatsup`` can surface freshly-escalated clusters).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import defaultdict
from typing import Any

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
logger = logging.getLogger("recurring-detector")

# Prefixes match the dedup_keys produced by sibyl.learning.anomaly_router.
PREFIXES = ("settlement_loss", "drift", "flash_crash", "alpha_decay", "regime_change")

DEFAULT_WINDOW_DAYS = 7
DEFAULT_MIN_CLUSTER_SIZE = 5
DEFAULT_MIN_DISMISS_RATE = 0.8
DEFAULT_MAX_ESCALATIONS_PER_RUN = 3


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--window-days", type=int, default=DEFAULT_WINDOW_DAYS)
    p.add_argument("--min-cluster-size", type=int, default=DEFAULT_MIN_CLUSTER_SIZE)
    p.add_argument("--min-dismiss-rate", type=float, default=DEFAULT_MIN_DISMISS_RATE)
    p.add_argument("--max-escalations", type=int, default=DEFAULT_MAX_ESCALATIONS_PER_RUN)
    p.add_argument("--dry-run", action="store_true", help="print what would happen; no writes")
    return p.parse_args()


def _classify_prefix(dedup_key: str) -> str | None:
    """Return the matching anomaly_router prefix, or None."""
    for p in PREFIXES:
        if dedup_key.startswith(p + ":"):
            return p
    return None


def _dismiss_rate_for_cluster(
    cluster_anomaly_ids: list[int], triage_lessons: list[dict[str, Any]]
) -> float:
    """Of the triage lessons referencing IDs in this cluster, what fraction were DISMISS?

    The triage agent records each verdict with ``detail.anomaly_id`` set
    to the original lesson id, and ``detail.verdict`` set to DISMISS /
    WATCH / OPEN_TICKET / HALT.
    """
    cluster_set = set(cluster_anomaly_ids)
    matched = 0
    dismiss = 0
    for t in triage_lessons:
        detail = t.get("detail") or {}
        aid = detail.get("anomaly_id")
        if aid in cluster_set:
            matched += 1
            if detail.get("verdict") == "DISMISS":
                dismiss += 1
    if matched == 0:
        return 0.0
    return dismiss / matched


def _already_escalated(prefix: str, cluster_key: str, recent_lessons: list[Any]) -> bool:
    """Has a prior recurring-detector run already escalated this exact cluster?"""
    for r in recent_lessons:
        d = r.to_dict()
        if d.get("source") != "auto:recurring-detector":
            continue
        detail = d.get("detail") or {}
        if detail.get("prefix") == prefix and detail.get("cluster_key") == cluster_key:
            return True
    return False


def main() -> int:
    args = _parse_args()
    sys.path.insert(0, "/home/sibyl/sibyl/src")

    from sibyl.learning.lessons import LessonsStore
    from sibyl.research.queue import ResearchQueue

    store = LessonsStore()
    queue = ResearchQueue()

    # Pull anomaly lessons (the cluster source-of-truth).
    anomaly_rows = store.list_recent(kinds=["anomaly"], days=args.window_days, limit=2000)
    # Pull triage outputs (verdict per anomaly).
    triage_rows = store.list_recent(
        sources=["gmk:anomaly-triage", "auto:explain-consumer"],
        days=args.window_days,
        limit=2000,
    )
    triage_dicts = [r.to_dict() for r in triage_rows]
    # Pull recent recurring-detector lessons (idempotency check).
    recent_recurring = store.list_recent(
        sources=["auto:recurring-detector"],
        days=args.window_days,
        limit=200,
    )

    # Cluster anomalies by prefix.
    clusters: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for a in anomaly_rows:
        d = a.to_dict()
        detail = d.get("detail") or {}
        dk = detail.get("dedup_key") or ""
        prefix = _classify_prefix(dk)
        if prefix is None:
            continue
        clusters[prefix].append({"id": d["id"], "summary": d.get("summary", ""), "dedup_key": dk})

    logger.info(
        "window=%dd anomalies=%d triage_rows=%d clusters=%s",
        args.window_days,
        len(anomaly_rows),
        len(triage_dicts),
        {p: len(v) for p, v in clusters.items()},
    )

    escalated = 0
    for prefix, members in clusters.items():
        if len(members) < args.min_cluster_size:
            continue
        anomaly_ids = [m["id"] for m in members]
        dismiss_rate = _dismiss_rate_for_cluster(anomaly_ids, triage_dicts)
        cluster_key = f"{prefix}:n={len(members)}"
        logger.info(
            "cluster prefix=%s size=%d dismiss_rate=%.2f",
            prefix,
            len(members),
            dismiss_rate,
        )
        if dismiss_rate < args.min_dismiss_rate:
            continue
        if _already_escalated(prefix, cluster_key, recent_recurring):
            logger.info("cluster %s already escalated in window; skipping", cluster_key)
            continue
        if escalated >= args.max_escalations:
            logger.info("max-escalations cap reached (%d); stopping", args.max_escalations)
            break

        summary = (
            f"recurring {prefix} anomalies — {len(members)} fires "
            f"({dismiss_rate * 100:.0f}% dismissed) suggests systemic issue"
        )
        detail = {
            "prefix": prefix,
            "cluster_key": cluster_key,
            "size": len(members),
            "dismiss_rate": dismiss_rate,
            "window_days": args.window_days,
            "sample_anomaly_ids": anomaly_ids[:5],
            "sample_summaries": [m["summary"][:120] for m in members[:5]],
        }

        if args.dry_run:
            print(f"[dry-run] would escalate: {summary}")
            print(f"  detail={json.dumps(detail, indent=2)[:500]}")
            escalated += 1
            continue

        # Write the meta-lesson first (so the synthesizer sees it in the
        # next pass even if queue write fails).
        lesson_id = store.write(
            source="auto:recurring-detector",
            kind="manual",
            domain="meta",
            summary=summary,
            detail=detail,
            confidence=min(0.9, 0.5 + dismiss_rate * 0.5),
        )

        # Enqueue the HYPOTHESIS ticket pointing at this meta-pattern.
        try:
            ticket_id = queue.enqueue(
                kind="HYPOTHESIS",
                payload={
                    "recurring": True,
                    "prefix": prefix,
                    "cluster_key": cluster_key,
                    "size": len(members),
                    "dismiss_rate": dismiss_rate,
                    "summary": summary,
                    "sample_anomaly_ids": anomaly_ids[:5],
                    "meta_lesson_id": lesson_id,
                },
                priority=7,
            )
            logger.info("escalated: lesson=%d ticket=%d", lesson_id, ticket_id)
            print(f"escalated {prefix} → ticket {ticket_id} lesson {lesson_id}: {summary}")
        except Exception as exc:  # noqa: BLE001
            logger.warning("enqueue failed for %s: %s", cluster_key, exc)
            # Lesson still written; queue write can be retried next run.

        escalated += 1

    if escalated == 0:
        logger.info("no clusters met escalation gate this run")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
