#!/usr/bin/env python3
"""Daily commit review — LLM-powered risk scan of yesterday's commits.

Runs at 09:30 UTC daily on the GMK box. Lists every commit landed in
the last 24h via ``git log --since=...``, fetches the diff and stat for
each, and feeds the per-commit chunk to the local Ollama 70B through
``run_batch``. Each commit's output is a JSON object with a
``risk_score`` (0-100), a list of ``categories``, and a one-sentence
summary. Results are written to ``data/llm_reports/commit_review_{date}.jsonl``
and any commit scoring >= 70 triggers a webhook alert (via
``WebhookNotifier.from_env()``) plus a fallback POST to
``$SIBYL_OPS_WEBHOOK_URL``.

Tokens/s is irrelevant — this runs while the operator is asleep. The
70B can take 30-60s per commit. "No commits today" is a normal outcome:
an empty placeholder JSONL is written and the script exits 0.

Risk categories the model classifies:
  - kill_switch_bypass: anything weakening the Kill Switch / risk gates
  - registry_mutation: model_registry.json / research_registry.json edits
  - hardcoded_credential: API keys, tokens, secrets in code
  - removed_safety_gate: deletes of risk-checks / circuit breakers
  - suspicious_dep: new third-party deps, especially install-time hooks
  - other: anything else the reviewer thinks is worth surfacing

Usage:
    uv run python scripts/daily_commit_review.py [--since "24 hours ago"]
                                                  [--repo-dir .]
                                                  [--output-dir data/llm_reports]
                                                  [--webhook-url URL]
                                                  [--alert-threshold 70]
                                                  [--max-diff-chars 5000]
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import typer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("daily_commit_review")

app = typer.Typer(add_completion=False, help="Daily LLM-powered commit risk review.")


COMMIT_REVIEW_PROMPT = """You are a paranoid security-minded code reviewer for the Sibyl
prediction-market trading system. Review the commit below for risky
patterns. Be concise: most commits are routine and should score < 20.

Categories:
  - kill_switch_bypass: anything weakening Kill Switch / risk gates / fail-closed flags
  - registry_mutation: edits to model_registry.json, research_registry.json
  - hardcoded_credential: API keys, tokens, passphrases, private keys committed in code
  - removed_safety_gate: deletes of risk checks / circuit breakers / drawdown limits
  - suspicious_dep: new third-party deps (especially with install-time hooks)
  - other: anything else worth surfacing to a human reviewer

Return ONLY a single JSON object matching this schema:
{{
  "sha": "{sha}",
  "risk_score": <integer 0-100; 0 = boring routine commit, 100 = page someone>,
  "categories": [<zero or more of the strings above>],
  "summary": "<one sentence describing what the commit does and why the score>"
}}

Commit metadata:
{stat}

Commit diff (truncated):
---
{diff}
---
"""


def _run_git(args: list[str], repo_dir: Path) -> str:
    """Run a git subcommand and return stdout. Empty string on failure."""
    cmd = ["git", "-C", str(repo_dir), *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except FileNotFoundError:
        logger.warning("git not available on this host")
        return ""
    except subprocess.TimeoutExpired:
        logger.warning("git %s timed out", args[0] if args else "?")
        return ""
    if proc.returncode != 0:
        logger.warning(
            "git %s exit=%d stderr=%s", args[0] if args else "?", proc.returncode, proc.stderr[:200]
        )
        return ""
    return proc.stdout or ""


def _list_shas(since: str, repo_dir: Path) -> list[str]:
    """Return list of commit SHAs in the given window. Newest first."""
    raw = _run_git(
        ["log", f"--since={since}", "--pretty=format:%H"],
        repo_dir,
    )
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _commit_stat(sha: str, repo_dir: Path) -> str:
    """Return ``git show --stat`` output for a commit."""
    return _run_git(
        ["show", "--stat", "--no-color", "--format=fuller", sha],
        repo_dir,
    )


def _commit_diff(sha: str, repo_dir: Path, max_chars: int = 5_000) -> str:
    """Return the commit diff, truncated to ``max_chars``.

    The 70B's context isn't infinite and overnight throughput matters
    less than predictable prompt sizes. Long diffs are truncated with a
    clear marker so the model knows it's seeing only a head.
    """
    raw = _run_git(["show", "--no-color", sha], repo_dir)
    if len(raw) <= max_chars:
        return raw
    head = raw[:max_chars]
    return head + f"\n... (truncated; full diff was {len(raw)} chars)"


def _post_webhook(url: str, payload: dict[str, Any]) -> bool:
    """POST ``payload`` as JSON. Swallow errors; return success flag."""
    try:
        import httpx

        with httpx.Client(timeout=10.0) as client:
            resp = client.post(url, json=payload)
        return 200 <= resp.status_code < 300
    except Exception as exc:  # pragma: no cover - network path
        logger.warning("webhook post failed: %s", exc)
        return False


def _fire_webhook_notifier(
    alerts: list[dict[str, Any]],
    date_tag: str,
) -> bool:
    """Fire the structured WebhookNotifier (if configured).

    Uses ``WebhookNotifier.from_env()`` so the same Slack/Discord/generic
    URLs sibyl-* services already use receive these alerts. Returns True
    on at least one successful delivery (or if disabled).
    """
    try:
        from sibyl.monitoring.webhooks import EVENT_RISK_BREACH, WebhookNotifier
    except Exception as exc:  # pragma: no cover - only if module missing
        logger.warning("WebhookNotifier import failed: %s", exc)
        return False
    try:
        notifier = WebhookNotifier.from_env()
    except Exception as exc:  # pragma: no cover - bad env config
        logger.warning("WebhookNotifier.from_env() failed: %s", exc)
        return False
    msg = f"daily commit review: {len(alerts)} risky commit(s) on {date_tag}"
    details = {
        "type": "sibyl.daily_commit_review",
        "date": date_tag,
        "alert_count": len(alerts),
        "alerts": alerts,
    }
    return notifier.notify_sync(EVENT_RISK_BREACH, msg, details)


def _review_commits(
    sha_chunks: list[dict[str, str]],
    *,
    model: str,
    client: Any | None = None,
) -> list[dict[str, Any]]:
    """Run the LLM over each commit; return aggregated result dicts."""
    from sibyl.llm.batch_jobs import run_batch

    results = run_batch(
        items=sha_chunks,
        prompt_template=COMMIT_REVIEW_PROMPT,
        schema={
            "sha": str,
            "risk_score": int,
            "summary": str,
        },
        model=model,
        client=client,
    )

    aggregated: list[dict[str, Any]] = []
    for r in results:
        sha = r.item.get("sha") if isinstance(r.item, dict) else "unknown"
        if r.parsed is not None:
            row = dict(r.parsed)
            # Categories pass through as a list (run_batch only coerces
            # types declared in schema; lists aren't a primitive type).
            cats = row.get("categories", [])
            if not isinstance(cats, list):
                cats = []
            row["categories"] = cats
            row["sha"] = sha  # always use the actual sha, not what model echoed
            row.setdefault("risk_score", 0)
            row.setdefault("summary", "")
        else:
            row = {
                "sha": sha,
                "risk_score": 0,
                "categories": [],
                "summary": "LLM output did not parse as JSON",
                "parse_error": True,
            }
        row["elapsed_s"] = round(r.elapsed_s, 2)
        aggregated.append(row)
    return aggregated


def run_commit_review(
    *,
    since: str = "24 hours ago",
    repo_dir: Path = Path("."),
    output_dir: Path = Path("data/llm_reports"),
    webhook_url: str | None = None,
    alert_threshold: int = 70,
    max_diff_chars: int = 5_000,
    model: str = "claude-haiku-4-5-20251001",
    client: Any | None = None,
    git_impl: Any | None = None,
) -> Path:
    """Main entry point; returns the path of the JSONL report.

    ``client`` and ``git_impl`` are injected by tests.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out_path = output_dir / f"commit_review_{date_tag}.jsonl"

    if git_impl is not None:
        list_shas = lambda: git_impl("list_shas", since=since, repo_dir=repo_dir)
        get_stat = lambda sha: git_impl("stat", sha=sha, repo_dir=repo_dir)
        get_diff = lambda sha: git_impl(
            "diff", sha=sha, repo_dir=repo_dir, max_chars=max_diff_chars
        )
    else:
        list_shas = lambda: _list_shas(since, repo_dir)
        get_stat = lambda sha: _commit_stat(sha, repo_dir)
        get_diff = lambda sha: _commit_diff(sha, repo_dir, max_chars=max_diff_chars)

    shas = list_shas()
    if not shas:
        # No commits today — write a placeholder + exit cleanly.
        with out_path.open("w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "sha": "__meta__",
                        "risk_score": 0,
                        "categories": [],
                        "summary": "no commits in window",
                        "window": since,
                        "date": date_tag,
                    }
                )
                + "\n"
            )
        logger.info("no commits in window; wrote placeholder to %s", out_path)
        return out_path

    sha_chunks: list[dict[str, str]] = []
    for sha in shas:
        sha_chunks.append(
            {
                "sha": sha,
                "stat": get_stat(sha),
                "diff": get_diff(sha),
            }
        )

    results = _review_commits(sha_chunks, model=model, client=client)

    with out_path.open("w", encoding="utf-8") as fh:
        for row in results:
            fh.write(json.dumps(row, sort_keys=True) + "\n")

    # Alerting path: anything >= threshold wakes someone up.
    alerts = [r for r in results if int(r.get("risk_score", 0)) >= alert_threshold]
    if alerts:
        # Try the structured WebhookNotifier first (uses configured Slack
        # / Discord URLs). Fall back to plain POST for compatibility with
        # the overnight log reviewer's simpler endpoint.
        _fire_webhook_notifier(alerts, date_tag)
        fallback_url = webhook_url or os.environ.get("SIBYL_OPS_WEBHOOK_URL") or ""
        if fallback_url:
            _post_webhook(
                fallback_url,
                {
                    "type": "sibyl.daily_commit_review",
                    "date": date_tag,
                    "alert_count": len(alerts),
                    "alerts": alerts,
                },
            )

    logger.info(
        "wrote %d commit result(s) to %s; %d alert(s) >= %d",
        len(results),
        out_path,
        len(alerts),
        alert_threshold,
    )
    return out_path


@app.command()
def main(
    since: str = typer.Option("24 hours ago", "--since", help="git log --since value"),
    repo_dir: Path = typer.Option(Path("."), "--repo-dir", help="Repository directory to scan"),
    output_dir: Path = typer.Option(
        Path("data/llm_reports"), "--output-dir", help="Where to write the JSONL report"
    ),
    webhook_url: str = typer.Option(
        "", "--webhook-url", help="Override fallback webhook URL (else uses $SIBYL_OPS_WEBHOOK_URL)"
    ),
    alert_threshold: int = typer.Option(
        70, "--alert-threshold", help="risk_score at/above which to fire webhook"
    ),
    max_diff_chars: int = typer.Option(
        5_000, "--max-diff-chars", help="Truncate each commit's diff to this many chars"
    ),
    model: str = typer.Option(
        "claude-haiku-4-5-20251001", "--model", help="Claude model name (translated for Ollama)"
    ),
) -> None:
    """Review yesterday's commits with the local LLM and alert on risky ones."""
    out = run_commit_review(
        since=since,
        repo_dir=repo_dir,
        output_dir=output_dir,
        webhook_url=webhook_url or None,
        alert_threshold=alert_threshold,
        max_diff_chars=max_diff_chars,
        model=model,
    )
    typer.echo(str(out))


if __name__ == "__main__":
    sys.exit(app())
