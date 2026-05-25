#!/usr/bin/env python3
"""Soak-gate enforcement for equities_v9_metafeats (F2 / #44 follow-up).

Reads the soak metrics JSON written by the autopilot during the 4-week
shadow_production soak and applies the kill-switches codified in
``docs/runbooks/equities_v9_metafeats_soak.md``.

Exit codes feed cron / chatops / autopilot:
    0 — healthy, continue soaking
    1 — warming up (insufficient sample size yet)
    2 — REJECT (one or more hard kill-switches tripped)
    3 — BORDERLINE (one threshold within 5% of the cut; extend soak)
    4 — READY TO PROMOTE (all gates passed + window satisfied)

Output is one JSON line so downstream consumers parse without re-reading
the metrics file.

Usage:
    python scripts/check_v9_metafeats_soak.py \\
      --model-id equities_v9_metafeats_2026-05-25
    python scripts/check_v9_metafeats_soak.py \\
      --metrics data/equities_v9_metafeats_soak.json \\
      --min-window-days 28
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

# Kill-switch defaults match docs/runbooks/equities_v9_metafeats_soak.md.
# Keep this file as the source of truth so the runbook and the script
# can't drift — the runbook quotes these values.
DEFAULT_MIN_IR = 0.70
DEFAULT_MIN_HIT_RATE = 0.75
DEFAULT_MIN_RANK_IC = 0.1391  # v7 baseline
DEFAULT_BORDERLINE_MARGIN_PCT = 0.05
DEFAULT_MIN_WINDOW_DAYS = 28  # 4 weeks
DEFAULT_METRICS_PATH = Path("data/equities_v9_metafeats_soak.json")


def _read_metrics(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _evaluate(
    metrics: dict,
    *,
    min_ir: float,
    min_hit_rate: float,
    min_rank_ic: float,
    borderline_margin_pct: float,
    min_window_days: int,
) -> tuple[int, dict]:
    """Apply the kill-switches. Returns (exit_code, report_dict)."""

    realized_ir = metrics.get("realized_ir")
    realized_hit = metrics.get("realized_hit_rate")
    realized_ic = metrics.get("realized_rank_ic")
    window_days = metrics.get("window_days", 0)

    # Warming-up state: less than min_window_days of data. Don't apply
    # kill-switches yet — early metrics on small samples are too noisy.
    if window_days < min_window_days:
        return 1, {
            "status": "warming_up",
            "reason": f"window_days={window_days} < min_window_days={min_window_days}",
            "realized_ir": realized_ir,
            "realized_hit_rate": realized_hit,
            "realized_rank_ic": realized_ic,
            "window_days": window_days,
            "min_window_days": min_window_days,
        }

    # All three metrics must be present once we're past the warm-up
    # window. Missing values now indicate a metrics-pipeline failure.
    missing = [
        k
        for k, v in (
            ("realized_ir", realized_ir),
            ("realized_hit_rate", realized_hit),
            ("realized_rank_ic", realized_ic),
        )
        if v is None
    ]
    if missing:
        return 2, {
            "status": "reject",
            "reason": f"missing metrics after warm-up: {missing}",
            "realized_ir": realized_ir,
            "realized_hit_rate": realized_hit,
            "realized_rank_ic": realized_ic,
            "window_days": window_days,
        }
    # After the missing-check, all three are guaranteed non-None. mypy
    # can't narrow through the list-comprehension above, so re-cast here.
    assert realized_ir is not None
    assert realized_hit is not None
    assert realized_ic is not None

    # Hard kill-switches.
    hard_fails = []
    borderlines = []

    def _check(name: str, value: float, threshold: float, comparator: str) -> None:
        # comparator: ">=" means we need value >= threshold to pass.
        # Borderline = passes the threshold but only barely — within
        # (1 + margin_pct) of the cut from above. E.g. threshold=0.70,
        # margin=0.05 → borderline band is [0.70, 0.735]: values in
        # that band passed but are too close to the cut for the soak
        # to be conclusive; recommend extending. Values below 0.70 fail.
        if comparator == ">=":
            failed = value < threshold
            borderline_upper = threshold * (1 + borderline_margin_pct)
            in_borderline = (not failed) and value <= borderline_upper
            margin = value - threshold
        else:
            raise ValueError(f"unsupported comparator: {comparator}")
        if failed:
            hard_fails.append(
                {
                    "metric": name,
                    "value": round(value, 6),
                    "threshold": threshold,
                    "margin": round(margin, 6),
                }
            )
        elif in_borderline:
            borderlines.append(
                {
                    "metric": name,
                    "value": round(value, 6),
                    "threshold": threshold,
                    "margin": round(margin, 6),
                }
            )

    _check("realized_ir", realized_ir, min_ir, ">=")
    _check("realized_hit_rate", realized_hit, min_hit_rate, ">=")
    _check("realized_rank_ic", realized_ic, min_rank_ic, ">=")

    base_report = {
        "realized_ir": realized_ir,
        "realized_hit_rate": realized_hit,
        "realized_rank_ic": realized_ic,
        "window_days": window_days,
        "hard_fails": hard_fails,
        "borderlines": borderlines,
    }

    if hard_fails:
        return 2, {
            "status": "reject",
            "reason": f"{len(hard_fails)} hard kill-switch(es) tripped",
            **base_report,
        }
    if borderlines:
        return 3, {
            "status": "borderline",
            "reason": (
                f"{len(borderlines)} metric(s) within "
                f"{borderline_margin_pct:.0%} of the cut — extend soak"
            ),
            **base_report,
        }

    return 4, {
        "status": "ready_to_promote",
        "reason": "all kill-switches passed + window satisfied",
        **base_report,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model-id",
        default="equities_v9_metafeats",
        help=(
            "Model id; informational only, the script reads --metrics. "
            "Default 'equities_v9_metafeats' (date suffix not required)."
        ),
    )
    parser.add_argument(
        "--metrics",
        type=Path,
        default=DEFAULT_METRICS_PATH,
        help=f"Soak metrics JSON path (default: {DEFAULT_METRICS_PATH})",
    )
    parser.add_argument("--min-ir", type=float, default=DEFAULT_MIN_IR)
    parser.add_argument("--min-hit-rate", type=float, default=DEFAULT_MIN_HIT_RATE)
    parser.add_argument("--min-rank-ic", type=float, default=DEFAULT_MIN_RANK_IC)
    parser.add_argument(
        "--borderline-margin-pct",
        type=float,
        default=DEFAULT_BORDERLINE_MARGIN_PCT,
    )
    parser.add_argument("--min-window-days", type=int, default=DEFAULT_MIN_WINDOW_DAYS)
    args = parser.parse_args(argv)

    metrics = _read_metrics(args.metrics)
    if metrics is None:
        report = {
            "status": "warming_up",
            "reason": f"metrics file missing: {args.metrics}",
            "model_id": args.model_id,
            "checked_at": datetime.now(UTC).isoformat(),
        }
        print(json.dumps(report))
        return 1

    rc, report = _evaluate(
        metrics,
        min_ir=args.min_ir,
        min_hit_rate=args.min_hit_rate,
        min_rank_ic=args.min_rank_ic,
        borderline_margin_pct=args.borderline_margin_pct,
        min_window_days=args.min_window_days,
    )
    report["model_id"] = args.model_id
    report["checked_at"] = datetime.now(UTC).isoformat()
    print(json.dumps(report))
    return rc


if __name__ == "__main__":
    sys.exit(main())
