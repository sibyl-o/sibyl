#!/usr/bin/env python3
"""Autopilot weekly retrospective — one-paragraph LLM summary.

Fires Sunday 04:00 UTC, two hours after ``sibyl-autopilot-retrain``
completes. Reads the last 7 days of:

  * ``data/audit_trail.jsonl`` — autopilot events (promotions,
    rejections, train failures).
  * MLflow runs in every ``sibyl-autopilot-<domain>`` experiment
    (skipped gracefully if mlflow is not installed or the tracking
    server is unreachable).
  * ``git log --since '7d ago' --oneline`` — what changed in the
    codebase since the previous retrain.

Feeds the digest to the local 70B (translated from
``claude-haiku-4-5-20251001`` by ``sibyl.llm.local_client.resolve_model``)
with a prompt asking for ONE paragraph: what changed, what worked,
what's concerning. Output is Markdown at
``data/llm_reports/autopilot_retro_{date}.md``.

Graceful: if the audit trail is empty AND mlflow yields no runs, exits
0 with a stub note ("no retrain runs this week").
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import typer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("autopilot_retrospective")

app = typer.Typer(add_completion=False, help="Weekly autopilot LLM retrospective.")


_VALID_DOMAINS: tuple[str, ...] = (
    "nfl",
    "crypto",
    "economics",
    "mlb",
    "nhl",
    "weather",
    "equities",
)


RETRO_PROMPT = """You are a senior ML platform engineer writing the weekly
retrospective for the Sibyl autopilot retrain pipeline. Below is a
structured digest covering the last {days} days: per-domain MLflow
runs, audit-trail events (promotions / rejections / failures), and
recent commits.

Write EXACTLY ONE paragraph (4-7 sentences) covering:
  - What changed (which domains retrained, which were promoted).
  - What worked (improvements in IC / Sharpe / hit-rate, code changes
    that look connected).
  - What's concerning (rejected candidates, train failures, regressions,
    code churn that may have introduced risk).

Do NOT use bullet points. Do NOT speculate beyond the digest. Do NOT
include a header. Start directly with the prose.

Digest:
```
{digest}
```
"""


# ---------------------------------------------------------------------------
# Audit trail
# ---------------------------------------------------------------------------


def _parse_ts(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(raw, str):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    return None


def load_audit_events(audit_path: Path, *, since: datetime) -> list[dict[str, Any]]:
    """Read ``data/audit_trail.jsonl`` and return events newer than ``since``."""
    if not audit_path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        for line in audit_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict):
                continue
            ts_raw = row.get("timestamp") or row.get("ts") or row.get("created_at")
            ts_dt = _parse_ts(ts_raw)
            if ts_dt is None or ts_dt < since:
                continue
            out.append(row)
    except OSError as exc:
        logger.warning("failed to read %s: %s", audit_path, exc)
    return out


def summarize_audit(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Group audit events into a compact per-domain summary."""
    by_domain: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"events": [], "decisions": defaultdict(int)}
    )
    for ev in events:
        domain = str(ev.get("domain") or ev.get("event_domain") or "_global")
        decision = str(ev.get("decision") or ev.get("event_type") or "")
        by_domain[domain]["events"].append(
            {
                "ts": ev.get("timestamp") or ev.get("ts"),
                "decision": decision,
                "reason": ev.get("reason", ""),
                "candidate": ev.get("candidate_model_id", ""),
                "production": ev.get("production_model_id", ""),
            }
        )
        if decision:
            by_domain[domain]["decisions"][decision] += 1
    # Convert defaultdict counters back to plain dicts for JSON dumping.
    return {dom: {"events": data["events"], "decisions": dict(data["decisions"])}
            for dom, data in by_domain.items()}


# ---------------------------------------------------------------------------
# MLflow
# ---------------------------------------------------------------------------


def load_mlflow_runs(
    *,
    domains: tuple[str, ...],
    since: datetime,
    tracking_uri: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Pull recent runs per domain via ``mlflow.search_runs``.

    No-op (returns ``{}``) if ``mlflow`` cannot be imported or the
    tracking server is unreachable.
    """
    try:
        import mlflow  # type: ignore[import-not-found]
    except ImportError:
        logger.info("mlflow not installed; skipping experiment fetch")
        return {}

    if tracking_uri:
        try:
            mlflow.set_tracking_uri(tracking_uri)
        except Exception as exc:  # pragma: no cover
            logger.warning("could not set tracking uri %s: %s", tracking_uri, exc)

    out: dict[str, list[dict[str, Any]]] = {}
    # MLflow uses a Java-style timestamp filter (ms since epoch).
    since_ms = int(since.timestamp() * 1000)
    for domain in domains:
        exp_name = f"sibyl-autopilot-{domain}"
        try:
            runs_df = mlflow.search_runs(
                experiment_names=[exp_name],
                filter_string=f"attributes.start_time >= {since_ms}",
                output_format="list",
                max_results=50,
            )
        except Exception as exc:  # pragma: no cover - network/integration path
            logger.info("mlflow search failed for %s: %s", exp_name, exc)
            continue

        rows: list[dict[str, Any]] = []
        for run in runs_df or []:
            # Each ``run`` is an ``mlflow.entities.Run`` when output_format=list.
            try:
                info = run.info
                data = run.data
                rows.append(
                    {
                        "run_id": getattr(info, "run_id", ""),
                        "run_name": getattr(info, "run_name", ""),
                        "status": getattr(info, "status", ""),
                        "start_time": getattr(info, "start_time", 0),
                        "metrics": dict(getattr(data, "metrics", {}) or {}),
                        "params": dict(getattr(data, "params", {}) or {}),
                        "tags": dict(getattr(data, "tags", {}) or {}),
                    }
                )
            except AttributeError:
                # Tolerate dict-shaped rows (some mlflow versions).
                if isinstance(run, dict):
                    rows.append(run)
        if rows:
            out[domain] = rows
    return out


# ---------------------------------------------------------------------------
# Git log
# ---------------------------------------------------------------------------


def load_git_log(*, repo_dir: Path, since: str = "7 days ago") -> list[str]:
    """Return ``git log --since=<since> --oneline`` as a list of lines.

    Returns ``[]`` if git fails (no repo, missing binary, etc.).
    """
    cmd = ["git", "-C", str(repo_dir), "log", f"--since={since}", "--oneline"]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=30, check=False
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.info("git log unavailable: %s", exc)
        return []
    if proc.returncode != 0:
        logger.info("git log exit=%d stderr=%s", proc.returncode, proc.stderr[:200])
        return []
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    return lines


# ---------------------------------------------------------------------------
# Digest assembly
# ---------------------------------------------------------------------------


def build_digest(
    *,
    audit_events: list[dict[str, Any]],
    mlflow_runs: dict[str, list[dict[str, Any]]],
    git_lines: list[str],
    days: int,
    now: datetime,
) -> dict[str, Any]:
    return {
        "window_days": days,
        "window_end": now.isoformat(),
        "audit_events_count": len(audit_events),
        "audit_summary": summarize_audit(audit_events),
        "mlflow_runs": mlflow_runs,
        "git_commits": git_lines,
    }


# ---------------------------------------------------------------------------
# Top-level entry point
# ---------------------------------------------------------------------------


def run_retrospective(
    *,
    audit_path: Path = Path("data/audit_trail.jsonl"),
    repo_dir: Path = Path("."),
    output_dir: Path = Path("data/llm_reports"),
    days: int = 7,
    model: str = "claude-haiku-4-5-20251001",
    domains: tuple[str, ...] = _VALID_DOMAINS,
    tracking_uri: str | None = None,
    client: Any | None = None,
    mlflow_loader: Any | None = None,
    git_loader: Any | None = None,
    now: datetime | None = None,
) -> Path:
    """Main entry point. Returns the Markdown report path."""
    now = now or datetime.now(UTC)
    since = now - timedelta(days=days)
    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = now.strftime("%Y-%m-%d")
    out_path = output_dir / f"autopilot_retro_{date_tag}.md"

    audit_events = load_audit_events(audit_path, since=since)

    mlflow_loader = mlflow_loader or load_mlflow_runs
    try:
        mlflow_runs = mlflow_loader(
            domains=domains, since=since, tracking_uri=tracking_uri
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("mlflow loader failed: %s", exc)
        mlflow_runs = {}

    git_loader = git_loader or load_git_log
    try:
        git_lines = git_loader(repo_dir=repo_dir, since=f"{days} days ago")
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("git loader failed: %s", exc)
        git_lines = []

    digest = build_digest(
        audit_events=audit_events,
        mlflow_runs=mlflow_runs,
        git_lines=git_lines,
        days=days,
        now=now,
    )

    # Graceful no-op: nothing to summarize.
    if not audit_events and not mlflow_runs:
        body = (
            f"# Sibyl Autopilot Retrospective — week ending {date_tag}\n\n"
            f"No retrain runs detected in the last {days} days "
            "(empty audit trail, no MLflow runs). No retrospective generated.\n"
        )
        out_path.write_text(body, encoding="utf-8")
        logger.info("no autopilot data; wrote stub to %s", out_path)
        return out_path

    if client is None:
        from sibyl.llm.factory import get_llm_client

        client = get_llm_client()

    digest_text = json.dumps(digest, indent=2, default=str, sort_keys=True)
    if len(digest_text) > 20_000:
        digest_text = digest_text[:20_000] + "\n... [truncated]"
    prompt = RETRO_PROMPT.format(days=days, digest=digest_text)

    paragraph = ""
    try:
        resp = client.messages.create(
            model=model,
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
        )
        try:
            paragraph = resp.content[0].text if resp.content else ""
        except (AttributeError, IndexError):
            paragraph = ""
    except Exception as exc:
        logger.exception("LLM call failed: %s", exc)
        paragraph = f"(LLM call failed: {exc})"

    paragraph = (paragraph or "").strip()
    if not paragraph:
        paragraph = "(LLM returned empty response — please inspect the digest below.)"

    md = (
        f"# Sibyl Autopilot Retrospective — week ending {date_tag}\n\n"
        f"{paragraph}\n\n"
        "---\n\n"
        "## Supporting digest\n\n"
        f"```json\n{digest_text}\n```\n"
    )
    out_path.write_text(md, encoding="utf-8")
    logger.info("wrote retrospective to %s", out_path)
    return out_path


@app.command()
def main(
    audit_path: Path = typer.Option(
        Path("data/audit_trail.jsonl"), "--audit-path"
    ),
    repo_dir: Path = typer.Option(Path("."), "--repo-dir"),
    output_dir: Path = typer.Option(Path("data/llm_reports"), "--output-dir"),
    days: int = typer.Option(7, "--days"),
    model: str = typer.Option("claude-haiku-4-5-20251001", "--model"),
    tracking_uri: str = typer.Option(
        "", "--tracking-uri", help="Override MLFLOW_TRACKING_URI"
    ),
) -> None:
    """Generate the weekly autopilot retrospective."""
    out = run_retrospective(
        audit_path=audit_path,
        repo_dir=repo_dir,
        output_dir=output_dir,
        days=days,
        model=model,
        tracking_uri=tracking_uri or os.environ.get("MLFLOW_TRACKING_URI") or None,
    )
    typer.echo(str(out))


if __name__ == "__main__":
    try:
        app()
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("autopilot_retrospective failed: %s", exc)
        sys.exit(1)
