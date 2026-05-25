#!/usr/bin/env python3
"""Status probe for the Festina OCaml shadow soak (O1 / ADR-002 W2).

Reads the conviction-deltas JSONL emitted by the shadow daemon and
reports operator-visible state: is the soak running, when was the
last delta, how many cycles have fired, and whether the production
composite has diverged from the shadow.

Output is one JSON line so the dashboard / cron / chatops can ingest
it without reparsing.

Exit codes:
  0 — soak healthy (recent deltas; production-vs-shadow divergence
       within configured threshold)
  1 — soak idle (no deltas in the last 48h; flag likely not flipped)
  2 — divergence flag (production-vs-shadow conviction drift exceeded
       threshold; operator should review before any weight bump)
  3 — config error (deltas file unreadable / malformed)

Usage:
    python scripts/check_festina_ocaml_shadow_status.py
    python scripts/check_festina_ocaml_shadow_status.py \\
        --deltas data/festina_shadow/conviction_deltas.jsonl
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path


def _read_recent_deltas(path: Path, window_hours: float) -> list[dict]:
    """Read the last N hours of delta rows from the JSONL artifact.

    Returns an empty list if the file is missing — that's the "soak
    hasn't started yet" state, not an error.
    """
    if not path.exists():
        return []
    cutoff = datetime.now(UTC) - timedelta(hours=window_hours)
    out: list[dict] = []
    try:
        with path.open() as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                ts = row.get("emitted_at") or row.get("as_of")
                if not ts:
                    continue
                try:
                    when = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
                if when >= cutoff:
                    out.append(row)
    except OSError:
        return []
    return out


def _summarize(deltas: list[dict]) -> dict:
    """Compute the operator-visible health summary."""
    if not deltas:
        return {
            "n_recent": 0,
            "n_diverged": 0,
            "max_abs_delta": 0.0,
            "mean_abs_delta": 0.0,
        }
    diffs = []
    for row in deltas:
        prod = row.get("composite_prod")
        shadow = row.get("composite_shadow")
        if prod is None or shadow is None:
            continue
        try:
            diffs.append(abs(float(shadow) - float(prod)))
        except (TypeError, ValueError):
            continue
    if not diffs:
        return {
            "n_recent": len(deltas),
            "n_diverged": 0,
            "max_abs_delta": 0.0,
            "mean_abs_delta": 0.0,
        }
    # "Diverged" means the shadow flipped the verdict by enough that
    # if the weights were live, the production decision would change.
    # 0.05 conviction delta is a coarse proxy for HOLD↔WATCH boundary
    # crossing per Festina's gate thresholds.
    diverged = sum(1 for d in diffs if d > 0.05)
    return {
        "n_recent": len(deltas),
        "n_diverged": diverged,
        "max_abs_delta": round(max(diffs), 6),
        "mean_abs_delta": round(sum(diffs) / len(diffs), 6),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--deltas",
        type=Path,
        default=Path("data/festina_shadow/conviction_deltas.jsonl"),
        help="Path to conviction_deltas.jsonl (default: data/festina_shadow/)",
    )
    parser.add_argument(
        "--window-hours",
        type=float,
        default=48.0,
        help="Hours back to consider 'recent' (default 48, ~one weekly cycle + grace)",
    )
    parser.add_argument(
        "--divergence-threshold",
        type=float,
        default=0.10,
        help=(
            "Mean abs delta above which we exit 2 (divergence). The runbook "
            "treats anything > 0.10 as 'shadow is materially disagreeing' — "
            "operator should review before promoting the OCaml weights to "
            "non-zero. Default 0.10."
        ),
    )
    args = parser.parse_args(argv)

    if not args.deltas.parent.exists():
        result = {
            "status": "config_error",
            "reason": f"deltas parent dir missing: {args.deltas.parent}",
        }
        print(json.dumps(result))
        return 3

    deltas = _read_recent_deltas(args.deltas, args.window_hours)
    summary = _summarize(deltas)

    if not deltas:
        result = {
            "status": "idle",
            "reason": "no deltas in window — check FESTINA_OCAML_MODE",
            "window_hours": args.window_hours,
            **summary,
        }
        print(json.dumps(result))
        return 1

    if summary["mean_abs_delta"] > args.divergence_threshold:
        result = {
            "status": "diverged",
            "reason": (
                f"mean abs delta {summary['mean_abs_delta']:.4f} "
                f"exceeds threshold {args.divergence_threshold}"
            ),
            "window_hours": args.window_hours,
            **summary,
        }
        print(json.dumps(result))
        return 2

    result = {
        "status": "healthy",
        "reason": "soak active, divergence within threshold",
        "window_hours": args.window_hours,
        **summary,
    }
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
