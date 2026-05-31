"""One-shot diagnostic for the v8c shadow-soak n_fills=0 pipeline rot.

Run on gmk after PR #361 deploys to determine which of three branches caused
the silent pipeline failure:

  (1) v8c-shadow paper daemon is not running / stuck
  (2) strategy tag drifted away from ``equities_baseline`` / ``equities_v8c_shadow``
  (3) RecommendationQueue is empty entirely

Outputs structured JSON to stdout so the operator can pipe to a file and
paste into the next web session for branch-point selection.

Usage::

    ssh gmk
    cd /home/sibyl/sibyl
    .venv/bin/python scripts/equities_v8c_pipeline_diagnose.py \\
        | tee /tmp/v8c_diag_$(date -u +%Y-%m-%d).json

The script is read-only — never mutates queue state, never touches systemd.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

V7_VARIANT = "equities_baseline"
V8C_VARIANT = "equities_v8c_shadow"
DAEMON_UNITS = (
    "sibyl-paper-equities.service",
    "sibyl-equities-v8c-paper.service",
)


@dataclass
class DaemonStatus:
    unit: str
    active_state: str
    sub_state: str
    main_pid: int
    error: str = ""


@dataclass
class QueueSummary:
    total_recs: int
    by_status: dict[str, int]
    by_strategy: dict[str, int]
    filled_v7_count: int
    filled_v8c_count: int
    most_recent_v7_filled_at: str = ""
    most_recent_v8c_filled_at: str = ""
    sample_strategies_last_50: list[str] = field(default_factory=list)
    error: str = ""


def collect_daemon_status(unit: str) -> DaemonStatus:
    """Read 4 properties via ``systemctl --user show`` — no parsing of human output."""
    try:
        result = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                unit,
                "--property=ActiveState",
                "--property=SubState",
                "--property=MainPID",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return DaemonStatus(unit=unit, active_state="", sub_state="", main_pid=0, error=str(exc))

    props: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            props[k] = v
    try:
        main_pid = int(props.get("MainPID", "0") or 0)
    except ValueError:
        main_pid = 0
    return DaemonStatus(
        unit=unit,
        active_state=props.get("ActiveState", ""),
        sub_state=props.get("SubState", ""),
        main_pid=main_pid,
    )


def collect_queue_summary() -> QueueSummary:
    """Walk the RecommendationQueue once and return histograms.

    Imports lazily so the script can still produce useful output (with the
    error captured) if the queue module is broken or the venv is wrong.
    """
    try:
        from sibyl.monitoring.recommendations import RecommendationQueue
    except Exception as exc:  # noqa: BLE001 - intentional fail-soft diagnostic  # pragma: no cover — captured at runtime
        return QueueSummary(
            total_recs=0,
            by_status={},
            by_strategy={},
            filled_v7_count=0,
            filled_v8c_count=0,
            error=f"import: {exc}",
        )

    try:
        recs = list(RecommendationQueue().current_state().values())
    except Exception as exc:  # noqa: BLE001 - intentional fail-soft diagnostic  # pragma: no cover
        return QueueSummary(
            total_recs=0,
            by_status={},
            by_strategy={},
            filled_v7_count=0,
            filled_v8c_count=0,
            error=f"read: {exc}",
        )

    status_hist: Counter[str] = Counter()
    strategy_hist: Counter[str] = Counter()
    most_recent_v7 = ""
    most_recent_v8c = ""
    filled_v7 = 0
    filled_v8c = 0

    for rec in recs:
        status_hist[getattr(rec, "status", "?")] += 1
        strategy = getattr(rec, "strategy", "?")
        strategy_hist[strategy] += 1
        if getattr(rec, "status", "") == "filled":
            ts = getattr(rec, "updated_at", "") or ""
            if strategy == V7_VARIANT:
                filled_v7 += 1
                if ts > most_recent_v7:
                    most_recent_v7 = ts
            elif strategy == V8C_VARIANT:
                filled_v8c += 1
                if ts > most_recent_v8c:
                    most_recent_v8c = ts

    last_50 = [getattr(r, "strategy", "?") for r in recs[-50:]]
    return QueueSummary(
        total_recs=len(recs),
        by_status=dict(status_hist),
        by_strategy=dict(strategy_hist),
        filled_v7_count=filled_v7,
        filled_v8c_count=filled_v8c,
        most_recent_v7_filled_at=most_recent_v7,
        most_recent_v8c_filled_at=most_recent_v8c,
        sample_strategies_last_50=sorted(set(last_50)),
    )


def classify_branch_point(daemons: list[DaemonStatus], queue: QueueSummary) -> str:
    """Map collected state → one of three diagnoses (or 'unclear')."""
    if queue.error:
        return "queue_unreadable"
    if queue.total_recs == 0:
        return "branch_3_queue_empty"
    has_either_variant = queue.filled_v7_count > 0 or queue.filled_v8c_count > 0
    if not has_either_variant and queue.total_recs > 0:
        return "branch_2_strategy_tag_drift"
    # Both variants empty + queue empty handled above. Now check daemon side.
    v8c_daemon = next((d for d in daemons if "v8c" in d.unit), None)
    if v8c_daemon is not None and v8c_daemon.active_state not in ("active", ""):
        return "branch_1_daemon_down"
    if queue.filled_v8c_count == 0 and queue.filled_v7_count > 0:
        # v7 fills landing but v8c not — could be daemon, could be strat tag
        return "branch_1_or_2_v8c_specific"
    return "looks_healthy"


def build_report() -> dict[str, Any]:
    """Top-level orchestration. Pure dict output, JSON-safe."""
    daemons = [collect_daemon_status(u) for u in DAEMON_UNITS]
    queue = collect_queue_summary()
    diagnosis = classify_branch_point(daemons, queue)

    return {
        "as_of_utc": datetime.now(UTC).isoformat(),
        "diagnosis": diagnosis,
        "daemons": [
            {
                "unit": d.unit,
                "active_state": d.active_state,
                "sub_state": d.sub_state,
                "main_pid": d.main_pid,
                "error": d.error,
            }
            for d in daemons
        ],
        "queue": {
            "total_recs": queue.total_recs,
            "by_status": queue.by_status,
            "by_strategy": queue.by_strategy,
            "filled_v7_count": queue.filled_v7_count,
            "filled_v8c_count": queue.filled_v8c_count,
            "most_recent_v7_filled_at": queue.most_recent_v7_filled_at,
            "most_recent_v8c_filled_at": queue.most_recent_v8c_filled_at,
            "sample_strategies_last_50": queue.sample_strategies_last_50,
            "error": queue.error,
        },
        "hints": _hints_for(diagnosis),
    }


def _hints_for(diagnosis: str) -> list[str]:
    return {
        "branch_1_daemon_down": [
            "systemctl --user status sibyl-equities-v8c-paper.service",
            "journalctl --user -u sibyl-equities-v8c-paper.service --since '24h ago' | tail -100",
            "If exit-code, see PWD guard postmortem 2026-05-13 §14.",
        ],
        "branch_1_or_2_v8c_specific": [
            (
                "journalctl --user -u sibyl-equities-v8c-paper.service --since '7 days ago'"
                " | grep -iE 'signal|publish|recommend|skip'"
            ),
            "Verify config: cat configs/paper_equities_v8c.toml | grep -E 'tournament|variant'",
        ],
        "branch_2_strategy_tag_drift": [
            "Inspect sample_strategies_last_50 — what tag IS the v8c daemon publishing under?",
            (
                "Diff configs/paper_equities_v8c.toml against paper_equities.toml"
                " for the tournament.variant_name field."
            ),
        ],
        "branch_3_queue_empty": [
            "ls -la data/recommendations/ — is the file even there?",
            "PR #361 may not have landed yet — git log --oneline -5 inside the repo.",
        ],
        "queue_unreadable": [
            "Check Python venv: which python; .venv/bin/python -c 'import sibyl' || echo broken",
        ],
        "looks_healthy": [
            (
                "Pipeline appears intact. If soak still shows n_fills=0, the gap is downstream"
                " — check equities_v8c_soak_monitor cron logs."
            ),
        ],
    }.get(diagnosis, [])


def main() -> int:
    report = build_report()
    json.dump(report, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
