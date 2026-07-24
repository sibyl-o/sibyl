"""Emit Prometheus textfile metrics from `gh api` workflow runs.

Phase L.29 — DIY Prometheus exporter for the self-hosted runner's
workflow history. Designed to be invoked from a systemd timer every
60s; writes ``/var/lib/prometheus-textfile/sibyl_ci.prom`` (or
``$SIBYL_GH_METRICS_OUT``) in Prometheus textfile-collector format.

Why DIY rather than community gh-runner exporter: the existing options
(grafana/github-exporter, jrivers/gh-actions-exporter) want a long-
running service + Docker; we already have the gh CLI authed and a
single repo to track. ~60-line script + systemd timer is simpler and
needs no extra dependencies.

Metrics emitted (all labelled by ``workflow`` + ``branch``):
  sibyl_ci_workflow_run_duration_seconds_sum     counter (sum of completed)
  sibyl_ci_workflow_run_duration_seconds_count   counter (count of completed)
  sibyl_ci_workflow_run_total                    counter (per-conclusion)
  sibyl_ci_workflow_last_conclusion              gauge (1 success, 0 fail, -1 in_progress)
  sibyl_ci_workflow_last_completed_timestamp     gauge (unix seconds)

Usage (one-shot):
  python scripts/gh_workflow_metrics.py [--out PATH] [--repo OWNER/REPO]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path


def _gh_run_list(repo: str, limit: int = 100) -> list[dict]:
    """Pull recent workflow runs via the gh CLI."""
    cmd = [
        "gh",
        "run",
        "list",
        "--repo",
        repo,
        "--limit",
        str(limit),
        "--json",
        "name,status,conclusion,headBranch,createdAt,updatedAt,startedAt,databaseId",
    ]
    out = subprocess.check_output(cmd, text=True, timeout=30)
    return json.loads(out)


def _conclusion_to_gauge(conclusion: str | None, status: str) -> float:
    """Map GH conclusion strings to a gauge value.

    1   → success
    0   → failure / cancelled / timed_out
    -1  → in_progress / queued / waiting (anything not yet conclusive)
    """
    if status != "completed":
        return -1.0
    if conclusion == "success":
        return 1.0
    return 0.0


def _emit_metrics(runs: list[dict]) -> str:
    """Format runs into Prometheus textfile output.

    Aggregations:
      - per (workflow, branch, conclusion): count
      - per (workflow, branch): duration sum + count of completed
      - per (workflow, branch): last conclusion + last completed ts
    """
    # Sort newest-first so "last" picks reflect reality.
    runs = sorted(runs, key=lambda r: r.get("createdAt") or "", reverse=True)

    counts: dict[tuple[str, str, str], int] = defaultdict(int)
    duration_sum: dict[tuple[str, str], float] = defaultdict(float)
    duration_count: dict[tuple[str, str], int] = defaultdict(int)
    last_conclusion: dict[tuple[str, str], float] = {}
    last_ts: dict[tuple[str, str], float] = {}

    for r in runs:
        workflow = r.get("name") or "unknown"
        branch = r.get("headBranch") or "unknown"
        status = r.get("status") or "unknown"
        conclusion = r.get("conclusion") or status

        counts[(workflow, branch, conclusion)] += 1

        # Compute duration only for completed runs with both timestamps.
        if status == "completed":
            try:
                started = datetime.fromisoformat((r.get("startedAt") or "").replace("Z", "+00:00"))
                updated = datetime.fromisoformat((r.get("updatedAt") or "").replace("Z", "+00:00"))
                dur = (updated - started).total_seconds()
                if dur > 0:
                    duration_sum[(workflow, branch)] += dur
                    duration_count[(workflow, branch)] += 1
            except (ValueError, TypeError):
                pass

        # Capture latest per (workflow, branch) — runs are sorted newest
        # first so the first hit wins.
        if (workflow, branch) not in last_conclusion:
            last_conclusion[(workflow, branch)] = _conclusion_to_gauge(r.get("conclusion"), status)
            try:
                ts = datetime.fromisoformat((r.get("updatedAt") or "").replace("Z", "+00:00"))
                last_ts[(workflow, branch)] = ts.timestamp()
            except (ValueError, TypeError):
                pass

    lines: list[str] = []
    now = int(datetime.now(UTC).timestamp())
    lines.append("# HELP sibyl_ci_exporter_last_scrape_timestamp Last successful scrape (unix s)")
    lines.append("# TYPE sibyl_ci_exporter_last_scrape_timestamp gauge")
    lines.append(f"sibyl_ci_exporter_last_scrape_timestamp {now}")

    lines.append("# HELP sibyl_ci_workflow_run_total Total workflow runs by conclusion")
    lines.append("# TYPE sibyl_ci_workflow_run_total counter")
    for (workflow, branch, conclusion), n in sorted(counts.items()):
        lines.append(
            f'sibyl_ci_workflow_run_total{{workflow="{_q(workflow)}",branch="{_q(branch)}",'
            f'conclusion="{_q(conclusion)}"}} {n}'
        )

    lines.append("# HELP sibyl_ci_workflow_run_duration_seconds_sum Sum of completed-run durations")
    lines.append("# TYPE sibyl_ci_workflow_run_duration_seconds_sum counter")
    for (workflow, branch), s in sorted(duration_sum.items()):
        lines.append(
            f'sibyl_ci_workflow_run_duration_seconds_sum{{workflow="{_q(workflow)}",'
            f'branch="{_q(branch)}"}} {s:.1f}'
        )
    lines.append(
        "# HELP sibyl_ci_workflow_run_duration_seconds_count Count of completed runs (for avg)"
    )
    lines.append("# TYPE sibyl_ci_workflow_run_duration_seconds_count counter")
    for (workflow, branch), n in sorted(duration_count.items()):
        lines.append(
            f'sibyl_ci_workflow_run_duration_seconds_count{{workflow="{_q(workflow)}",'
            f'branch="{_q(branch)}"}} {n}'
        )

    lines.append("# HELP sibyl_ci_workflow_last_conclusion 1=success 0=fail -1=in_progress")
    lines.append("# TYPE sibyl_ci_workflow_last_conclusion gauge")
    for (workflow, branch), g in sorted(last_conclusion.items()):
        lines.append(
            f'sibyl_ci_workflow_last_conclusion{{workflow="{_q(workflow)}",'
            f'branch="{_q(branch)}"}} {g}'
        )

    lines.append("# HELP sibyl_ci_workflow_last_completed_timestamp Unix s of latest completion")
    lines.append("# TYPE sibyl_ci_workflow_last_completed_timestamp gauge")
    for (workflow, branch), ts in sorted(last_ts.items()):
        lines.append(
            f'sibyl_ci_workflow_last_completed_timestamp{{workflow="{_q(workflow)}",'
            f'branch="{_q(branch)}"}} {ts:.0f}'
        )

    lines.append("")
    return "\n".join(lines)


def _q(s: str) -> str:
    """Escape Prometheus label value (backslash, quote, newline)."""
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _atomic_write(path: Path, content: str) -> None:
    """Write content via temp file + rename so the textfile collector
    never reads a partial line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out",
        default=os.environ.get(
            "SIBYL_GH_METRICS_OUT", "/var/lib/prometheus-textfile/sibyl_ci.prom"
        ),
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("SIBYL_GH_REPO", "sibyl-o/sibyl"),
    )
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()

    try:
        runs = _gh_run_list(args.repo, limit=args.limit)
    except subprocess.CalledProcessError as exc:
        print(f"gh run list failed: {exc}", file=sys.stderr)
        return 1
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        print(f"gh CLI error: {exc}", file=sys.stderr)
        return 1

    text = _emit_metrics(runs)
    _atomic_write(Path(args.out), text)
    print(f"wrote {len(runs)} runs → {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
