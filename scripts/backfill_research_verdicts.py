#!/usr/bin/env python3
"""Backfill the failure corpus that currently exists only as prose.

The most consequential negative results in this system's history are not
machine-queryable — they are markdown. The first completed pre-registered
promotion verdict in the system's life (the MLB look-1 FAIL) lives in a
post-mortem; the equities v8 lever refutation lives in an audit doc. The
synthesizer cannot read any of them, so it can and does re-propose against
settled evidence.

This is operator tooling, run once. Every row is stamped
``source="backfill:manual"`` so a hand-entered row can NEVER masquerade as a
live-captured one — the archive's value depends on knowing which is which.

DRY-RUN BY DEFAULT. Pass ``--apply`` to write.

Deliberately NOT automated: these verdicts were rendered by people reading
documents, and encoding that judgement is exactly the kind of thing that should
require someone to type ``--apply``.

Usage::

    uv run python scripts/backfill_research_verdicts.py            # dry run
    uv run python scripts/backfill_research_verdicts.py --apply
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

logger = logging.getLogger("backfill_research_verdicts")

BACKFILL_SOURCE = "backfill:manual"

#: The corpus. Each entry cites the document it was read from, so a later reader
#: can audit the judgement rather than trust it.
CORPUS: list[dict[str, Any]] = [
    {
        "subject_kind": "model",
        "subject_id": "mlb_20260712",
        "subject_version": 0,
        "domain": "mlb",
        "definition": {"model_id": "mlb_20260712", "domain": "mlb"},
        # FAIL is correct, but the detail must carry BOTH legs: the excess bar
        # was actually MET. Recording only "FAIL" would misrepresent the verdict
        # as a total loss and could wrongly retire the whole approach.
        "outcome": "FAIL",
        "stage": "revocation",
        "reason_code": "look1_brier_ceiling_breached",
        "reason_detail": {
            "protocol": "ADR-025 look-1",
            "n": 100,
            "excess_vs_market": 0.0139,
            "excess_bar": 0.01,
            "excess_leg": "MET",
            "brier": 0.2592,
            "brier_ceiling": 0.25,
            "brier_leg": "FAILED",
            "note": (
                "First completed pre-registered promotion verdict in the system's "
                "life. Registry status flipped to deprecated 2026-08-08; "
                "/etc/sibyl/paper-mlb.toml pinned to the artifact path because "
                "get_production('mlb') now returns None."
            ),
            "source_doc": "post-mortem #1764",
        },
        "bar": {"excess_vs_market_min": 0.01, "brier_max": 0.25, "min_n": 100},
        "n_observations": 100,
    },
    {
        "subject_kind": "feature",
        "subject_id": "equities_v8_levers",
        "domain": "equities",
        "definition": {
            "parent_model_id": "equities_v7",
            "levers": ["residualize_target", "rank_normalize", "use_meta_features"],
        },
        # INSUFFICIENT, not FAIL: the numbers exist but sit on a basis ADR-028
        # retired, so "degrades vs v7" is not a claim they can support. Recording
        # this as FAIL would be the same over-claim in the opposite direction.
        "outcome": "INSUFFICIENT",
        "stage": "revocation",
        "reason_code": "invalidated_pre_adr028_basis",
        "reason_detail": {
            "measured_rank_ic": 0.1094,
            "measured_ir": 0.804,
            "measured_hit": 0.831,
            "measured_on": "2026-05-02",
            "why_insufficient": (
                "Measured on the per-ticker-phase basis ADR-028 retired: the "
                "'cross-sections' held a median ~27 names out of 439. Defaults stay "
                "False as a conservative pending-retest policy, NOT as a supported "
                "conclusion. Ablate one-at-a-time on shared-calendar cross-sections."
            ),
            "source_doc": "docs/audits/equities_v8_levers_forensic.md",
        },
        "bar": {"basis": "shared_calendar_cross_section", "note": "re-test required"},
    },
    {
        "subject_kind": "model",
        "subject_id": "equities_v9_candidates",
        "domain": "equities",
        "definition": {"parent_model_id": "equities_v7", "family": "v9"},
        "outcome": "INSUFFICIENT",
        "stage": "revocation",
        "reason_code": "pre_adr028_gate_unrescored",
        "reason_detail": {
            "promoted_on": "IC-ratio >= 1.05 gate",
            "why_insufficient": (
                "That historical auto-promotion is not evidence of clearing the "
                "corrected-basis gate and needs re-scoring. Treat as experimental "
                "until the full 6-metric gate passes on shared-calendar "
                "cross-sections."
            ),
            "source_doc": "CLAUDE.md equities model version policy (ADR-028)",
        },
        "bar": {"rank_ic_min": 0.0563, "ir_min": 1.88, "basis": "shared_calendar"},
    },
]


def _idempotency_key(entry: dict[str, Any]) -> str:
    """Stable per entry, so re-running the backfill writes nothing new."""
    return "|".join([BACKFILL_SOURCE, entry["domain"], entry["subject_id"], entry["reason_code"]])


def backfill(db: Any, *, apply: bool = False, _record: Any = None) -> list[dict[str, Any]]:
    """Write (or preview) the corpus. Returns one result dict per entry."""
    if _record is None:
        from sibyl.research.verdicts import record_verdict as _record  # noqa: N806

    results: list[dict[str, Any]] = []
    for entry in CORPUS:
        key = _idempotency_key(entry)
        if not apply:
            results.append({"subject_id": entry["subject_id"], "key": key, "written": None})
            continue
        try:
            vid = _record(
                db,
                subject_kind=entry["subject_kind"],
                subject_id=entry["subject_id"],
                subject_version=entry.get("subject_version"),
                domain=entry["domain"],
                definition=entry["definition"],
                outcome=entry["outcome"],
                stage=entry["stage"],
                reason_code=entry["reason_code"],
                reason_detail=entry.get("reason_detail"),
                bar=entry.get("bar"),
                n_observations=entry.get("n_observations"),
                # NO regime. These verdicts were rendered from documents, and the
                # conditions they were decided under were never recorded. A
                # fabricated label would be worse than the honest NULL.
                regime=None,
                idempotency_key=key,
                source=BACKFILL_SOURCE,
                written_by="operator:backfill",
                write_trigger="scripts/backfill_research_verdicts.py",
            )
            results.append({"subject_id": entry["subject_id"], "key": key, "written": vid})
        except Exception as exc:  # noqa: BLE001 — one bad row must not stop the rest
            logger.warning("backfill: %s failed: %s", entry["subject_id"], exc)
            results.append({"subject_id": entry["subject_id"], "key": key, "error": str(exc)})
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="actually write (default: dry run)")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(message)s")

    db = None
    if args.apply:
        from sibyl.db import get_db

        db = get_db()

    results = backfill(db, apply=args.apply)
    print(json.dumps({"apply": args.apply, "results": results}, indent=2, default=str))
    if not args.apply:
        print(
            f"\nDRY RUN — {len(CORPUS)} entries would be written with "
            f"source={BACKFILL_SOURCE!r}. Re-run with --apply.",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
