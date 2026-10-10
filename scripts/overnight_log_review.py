#!/usr/bin/env python3
"""Overnight log review — LLM-powered anomaly scan of yesterday's systemd logs.

Runs at 05:00 UTC daily on the GMK box. Grabs the last 24h of logs from
every ``sibyl-*`` unit via ``journalctl``, chunks them by service, and
feeds each chunk to the local Ollama 70B through ``run_batch``. Each
chunk's output is a JSON object with an ``anomaly_score`` (0-100) and a
short action recommendation. Results are written to
``data/llm_reports/log_review_{date}.jsonl`` and anything scoring >=70
triggers a webhook alert.

Tokens/s is irrelevant — this runs while the operator is asleep. The 70B
can take 30-60s per service chunk.

A wall-clock ``--time-budget-s`` caps the total scan so the oneshot always
reaches the write step before its systemd ``TimeoutStartSec`` — without it a
slow/large fleet grinds past the limit, gets SIGTERMed, and writes *nothing*
(the JSONL is only flushed at the end). Units the budget didn't reach are
written as ``aborted`` rather than dropped.

Usage:
    uv run python scripts/overnight_log_review.py [--since "24 hours ago"]
                                                  [--units "sibyl-*"]
                                                  [--output-dir data/llm_reports]
                                                  [--webhook-url URL]
                                                  [--alert-threshold 70]
                                                  [--max-chars-per-service 20000]
                                                  [--time-budget-s 12600]
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import typer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("overnight_log_review")

app = typer.Typer(add_completion=False, help="Overnight LLM-powered log anomaly review.")


LOG_REVIEW_PROMPT = """You are a site-reliability engineer. Scan the systemd journal excerpt
below for the sibyl service "{service}" over the last 24 hours. Look for
anomalies, unexpected restarts, error clusters, stack traces, OOM kills,
auth failures, or any log pattern that would justify a human taking a
look.

Return ONLY a single JSON object matching this schema:
{{
  "service": "{service}",
  "anomaly_score": <integer 0-100; 0 = nothing interesting, 100 = page someone>,
  "summary": "<one-sentence description of findings>",
  "action_recommended": "<one-sentence action, or 'none' if nothing to do>"
}}

Log excerpt:
---
{chunk}
---
"""


def _run_journalctl(since: str, units: str) -> str:
    """Shell out to journalctl and return stdout; empty string on failure."""
    # ``--unit`` supports globs like "sibyl-*". Fall back gracefully if
    # journalctl isn't installed (dev laptops, CI).
    cmd = [
        "journalctl",
        "--since",
        since,
        "--unit",
        units,
        "--no-pager",
        "--output",
        "short-iso",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    except FileNotFoundError:
        logger.warning("journalctl not available on this host")
        return ""
    except subprocess.TimeoutExpired:
        logger.warning("journalctl timed out")
        return ""
    if proc.returncode != 0:
        logger.warning("journalctl exit=%d stderr=%s", proc.returncode, proc.stderr[:200])
    return proc.stdout or ""


def _chunk_by_service(raw: str, max_chars: int = 20_000) -> dict[str, str]:
    """Split journalctl output into ``{service: truncated_text}``.

    Uses the ``hostname service[pid]:`` prefix from ``short-iso`` output
    to detect the unit name. Keeps only the last ``max_chars`` characters
    per service to bound the prompt size.
    """
    by_service: dict[str, list[str]] = defaultdict(list)
    for line in raw.splitlines():
        # Expected form: "2026-04-24T05:00:01+00:00 host sibyl-foo[1234]: msg"
        parts = line.split(" ", 3)
        if len(parts) < 4:
            continue
        svc_bit = parts[2]
        # Strip pid suffix ``[pid]:`` and trailing colon
        svc = svc_bit.split("[", 1)[0].rstrip(":")
        if not svc.startswith("sibyl-"):
            continue
        by_service[svc].append(line)

    chunks: dict[str, str] = {}
    for svc, lines in by_service.items():
        joined = "\n".join(lines)
        if len(joined) > max_chars:
            # Keep the tail (most recent events are usually the interesting ones).
            joined = joined[-max_chars:]
        chunks[svc] = joined
    return chunks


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


def _review_chunks(
    chunks: dict[str, str],
    *,
    model: str,
    client: Any | None = None,
    time_budget_s: float | None = None,
) -> list[dict[str, Any]]:
    """Run the LLM over each service chunk; return aggregated result dicts.

    ``time_budget_s`` bounds the total wall-clock spent in the LLM loop so a
    slow/large fleet can't grind the oneshot past its systemd ``TimeoutStartSec``
    (which would SIGTERM the process and write nothing). Units the budget didn't
    reach come back flagged ``aborted`` rather than silently dropped — see
    ``run_batch``'s ``max_total_seconds``.
    """
    from sibyl.llm.batch_jobs import run_batch

    items = [{"service": svc, "chunk": text} for svc, text in sorted(chunks.items())]
    results = run_batch(
        items=items,
        prompt_template=LOG_REVIEW_PROMPT,
        schema={
            "service": str,
            "anomaly_score": int,
            "summary": str,
            "action_recommended": str,
        },
        model=model,
        client=client,
        max_total_seconds=time_budget_s,
    )

    aggregated: list[dict[str, Any]] = []
    for r in results:
        svc = r.item.get("service") if isinstance(r.item, dict) else "unknown"
        if r.parsed is not None:
            row = dict(r.parsed)
            # Make sure service label is not hallucinated — always use the
            # actual journalctl-derived name.
            row["service"] = svc
            row.setdefault("anomaly_score", 0)
            row.setdefault("summary", "")
            row.setdefault("action_recommended", "none")
        elif r.extra.get("aborted"):
            # The batch stopped before reaching this unit (time budget spent or
            # backend down). Label it honestly: an UN-reviewed unit must never
            # look like a reviewed-and-clean one (score 0), or a real anomaly in
            # a skipped unit would be silently hidden behind an all-clear.
            reason = r.extra.get("aborted_reason", "aborted")
            row = {
                "service": svc,
                # null, not 0: a score-only reader must not count an
                # un-reviewed unit as reviewed-and-clean
                "anomaly_score": None,
                "summary": f"not reviewed: {r.error or 'batch aborted before this unit'}",
                "action_recommended": "re-run review; batch did not reach this unit",
                "aborted": True,
                "aborted_reason": reason,
            }
        elif not (r.raw or "").strip():
            # No parsed result AND no text to interpret: the LLM call itself
            # raised (backend down/timeout — sibyl.llm.local_client.OllamaError)
            # or returned an empty completion, so this unit was NOT reviewed.
            # It must NEVER fall through to the score-0 "parse error" branch
            # below — a backend outage would then hide a real anomaly behind an
            # all-clear, and because a call error carries no 'aborted' flag until
            # the circuit breaker trips, a small/flapping fleet would exit 0
            # (silent green) with every failed unit scored clean. Route it into
            # the SAME not-reviewed machinery as a time-budget/circuit-breaker
            # abort: score None (never alertable), flagged aborted so it is
            # counted honestly in the run summary and drives the CLI's exit-2.
            # (OPS_TICKET #2817)
            row = {
                "service": svc,
                "anomaly_score": None,
                "summary": f"not reviewed: {r.error or 'LLM returned empty output'}",
                "action_recommended": "re-run review; LLM call returned no usable output",
                "aborted": True,
                "aborted_reason": "llm_error",
            }
        else:
            # Unparseable output is NOT a review either: score 0 counted the unit as
            # reviewed and clean, and 19-22 of 71 units fell here every night (the
            # model's context truncated their prompts; 2026-10-10 triage). It joins
            # the not-reviewed machinery: never alertable, counted, exit 2.
            row = {
                "service": svc,
                "anomaly_score": None,
                "summary": "not reviewed: LLM output did not parse as JSON",
                "action_recommended": "investigate manually",
                "parse_error": True,
                "aborted": True,
                "aborted_reason": "parse_error",
            }
        row["elapsed_s"] = round(r.elapsed_s, 2)
        aggregated.append(row)
    return aggregated


def run_log_review(
    *,
    since: str = "24 hours ago",
    units: str = "sibyl-*",
    output_dir: Path = Path("data/llm_reports"),
    webhook_url: str | None = None,
    alert_threshold: int = 70,
    max_chars_per_service: int = 20_000,
    model: str = "claude-haiku-4-5-20251001",
    time_budget_s: float | None = None,
    client: Any | None = None,
    journalctl_impl: Any | None = None,
) -> Path:
    """Main entry point; returns the path of the JSONL report.

    ``time_budget_s`` caps the total wall-clock spent scoring service chunks so
    the oneshot always reaches the write step before its systemd
    ``TimeoutStartSec`` (a SIGTERM there would produce zero output). ``None``
    means no budget. ``client`` and ``journalctl_impl`` are injected by tests.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out_path = output_dir / f"log_review_{date_tag}.jsonl"

    fetch = journalctl_impl or _run_journalctl
    raw = fetch(since, units)
    if not raw.strip():
        # No data today — write placeholder file + exit cleanly.
        with out_path.open("w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "service": "__meta__",
                        "anomaly_score": 0,
                        "summary": "no journalctl output in window",
                        "action_recommended": "none",
                        "window": since,
                        "date": date_tag,
                    }
                )
                + "\n"
            )
        logger.info("no log data; wrote placeholder to %s", out_path)
        return out_path

    chunks = _chunk_by_service(raw, max_chars=max_chars_per_service)
    if not chunks:
        with out_path.open("w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "service": "__meta__",
                        "anomaly_score": 0,
                        "summary": "journalctl output had no sibyl-* lines",
                        "action_recommended": "none",
                        "date": date_tag,
                    }
                )
                + "\n"
            )
        return out_path

    results = _review_chunks(chunks, model=model, client=client, time_budget_s=time_budget_s)

    # Run-level completeness signal (panel review of #1776, 5/7 legs): a partial
    # scan must be observable at RUN level, not only per-row — a score-only
    # aggregator over the rows would read a mostly-aborted night as all-clear.
    aborted_rows = [r for r in results if r.get("aborted")]
    with out_path.open("w", encoding="utf-8") as fh:
        for row in results:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        fh.write(
            json.dumps(
                {
                    "type": "run_summary",
                    "date": date_tag,
                    "units_total": len(results),
                    "units_reviewed": len(results) - len(aborted_rows),
                    "units_aborted": len(aborted_rows),
                    "aborted_reasons": sorted({str(r.get("aborted_reason")) for r in aborted_rows}),
                },
                sort_keys=True,
            )
            + "\n"
        )

    # Alerting path (aborted rows carry anomaly_score=None — never alertable).
    alerts = [r for r in results if int(r.get("anomaly_score") or 0) >= alert_threshold]
    webhook_url = webhook_url or os.environ.get("SIBYL_OPS_WEBHOOK_URL") or ""
    if alerts and webhook_url:
        _post_webhook(
            webhook_url,
            {
                "type": "sibyl.overnight_log_review",
                "date": date_tag,
                "alert_count": len(alerts),
                "alerts": alerts,
            },
        )

    if aborted_rows:
        # Greppable one-liner for journald consumers; the CLI turns this state
        # into exit 2 so systemd (and the incident pipeline) sees the unit as
        # NOT-successful instead of a silent partial success.
        logger.error(
            "OVERNIGHT_REVIEW_INCOMPLETE reviewed=%d aborted=%d reasons=%s",
            len(results) - len(aborted_rows),
            len(aborted_rows),
            ",".join(sorted({str(r.get("aborted_reason")) for r in aborted_rows})),
        )
    logger.info(
        "wrote %d service result(s) to %s; %d alert(s) >= %d",
        len(results),
        out_path,
        len(alerts),
        alert_threshold,
    )
    return out_path


def _count_aborted_rows(report_path: Path) -> int:
    """Count service rows flagged ``aborted`` in a written report.

    Drives the CLI's exit-2 (incomplete-scan) contract; the run_summary row
    never carries ``aborted`` so it is never counted.
    """
    aborted = 0
    for line in report_path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("aborted"):
            aborted += 1
    return aborted


@app.command()
def main(
    since: str = typer.Option("24 hours ago", "--since", help="journalctl --since value"),
    units: str = typer.Option("sibyl-*", "--units", help="journalctl --unit glob"),
    output_dir: Path = typer.Option(
        Path("data/llm_reports"), "--output-dir", help="Where to write the JSONL report"
    ),
    webhook_url: str = typer.Option(
        "", "--webhook-url", help="Override webhook URL (else uses $SIBYL_OPS_WEBHOOK_URL)"
    ),
    alert_threshold: int = typer.Option(
        70, "--alert-threshold", help="anomaly_score at/above which to fire webhook"
    ),
    max_chars_per_service: int = typer.Option(
        20_000, "--max-chars-per-service", help="Truncate each service chunk to this many chars"
    ),
    model: str = typer.Option(
        "claude-haiku-4-5-20251001", "--model", help="Claude model name (translated for Ollama)"
    ),
    time_budget_s: float = typer.Option(
        0.0,
        "--time-budget-s",
        help=(
            "Total wall-clock budget (seconds) for the LLM scan. Units not reached "
            "in time are written as 'aborted' rather than dropped, so a timeout "
            "yields partial output instead of nothing. Keep it below the unit's "
            "systemd TimeoutStartSec (leave margin for one in-flight read timeout). "
            "0 (default) means no budget."
        ),
    ),
) -> None:
    """Review yesterday's sibyl-* logs with the local LLM and alert on anomalies."""
    if time_budget_s < 0:
        raise typer.BadParameter("--time-budget-s must be >= 0 (0 disables the budget)")
    out = run_log_review(
        since=since,
        units=units,
        output_dir=output_dir,
        webhook_url=webhook_url or None,
        alert_threshold=alert_threshold,
        max_chars_per_service=max_chars_per_service,
        model=model,
        time_budget_s=time_budget_s if time_budget_s > 0 else None,
    )
    typer.echo(str(out))
    # Exit-code contract (house convention: 2 = detected, 1 = broken): an
    # incomplete scan exits 2 AFTER the partial report is written, so systemd
    # records the oneshot as failed and the unit-liveness incident pipeline
    # surfaces the under-provisioning — a partial scan must never be a silent
    # success (panel review of #1776), while a SIGTERM'd scan writes nothing.
    aborted = _count_aborted_rows(out)
    if aborted:
        typer.echo(f"INCOMPLETE: {aborted} unit(s) not reviewed — exiting 2", err=True)
        raise typer.Exit(code=2)


if __name__ == "__main__":
    try:
        app()
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("overnight_log_review failed: %s", exc)
        sys.exit(1)
