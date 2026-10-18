#!/usr/bin/env python3
"""Overnight log review — LLM-powered anomaly scan of yesterday's systemd logs.

Runs at 04:45 America/New_York daily on the GMK box, after the 01:00-04:30
batch window (#2578). Grabs the last 26h of logs (``--since``; see the
unit for why 26h) from every ``sibyl-*`` unit via ``journalctl``, chunks them by service, and
feeds each chunk to the local CPU-only Ollama (llama3.1:8b) through ``run_batch``. Each
chunk's output is a JSON object with an ``anomaly_score`` (0-100) and a
short action recommendation. Results are written to
``data/llm_reports/log_review_{date}.jsonl`` and anything scoring >=70
triggers a webhook alert.

Tokens/s is irrelevant — this runs while the operator is asleep. A full
20k-char chunk can take minutes on CPU.

A wall-clock ``--time-budget-s`` caps the total scan so the oneshot always
reaches the write step before its systemd ``TimeoutStartSec`` — without it a
slow/large fleet grinds past the limit, gets SIGTERMed, and writes *nothing*
(the JSONL is only flushed at the end). Units the budget didn't reach are
written as ``aborted`` rather than dropped.

Exit-code contract (#2578, operator decision "Both"; 2 = detected, 1 = broken).
The report, with its ``run_summary`` row, is always written first:

* ``complete`` (every unit reviewed): exit 0.
* ``partial``: exit 0, with an ``OVERNIGHT_REVIEW_INCOMPLETE`` WARNING line.
  Some units were not reviewed, but at least ``--coverage-floor`` of them were
  (default 0.5; exactly at the floor passes, since the rule is "fail when FEWER
  than half were reviewed"), and the backend was not declared down.
* ``failed``: exit 2, with the same line at ERROR. This covers three cases.
  Zero units reviewed, which includes an empty journal or one with no sibyl-*
  lines. Reviewed share below the floor. Or any abort reason outside
  ``BENIGN_ABORT_REASONS`` (``llm_error``, ``parse_error``, ``time_budget``),
  whatever the ratio: ``backend_down`` / ``model_missing`` from the pre-flight
  or circuit breaker, and any reason this script does not know.

Post-flight probe. When any unit was not reviewed and no backend reason is
recorded yet, the run re-probes the backend after the batch with the same
structured ``check_available`` verdict as the pre-flight. The probe is a
``GET /api/tags``: it sees the Ollama HTTP server, not the model runner. The
decision is an allowlist (#2592 panel round 2, R2-1): only ``ok`` (a ``None``
verdict) passes. Every other outcome is not ok: ``backend_down`` (a refused
connection), ``model_missing``, ``timeout``, ``inconclusive:<kind>`` for an
error the probe swallowed (``transport_error``, ``http_<status>``,
``unparseable``), ``inconclusive:raised`` (any other raise, including a
``TypeError`` from a client that rejects the post-flight kwargs) and
``inconclusive:unstructured`` (no ``check_available``, or a verdict with an
unknown reason). A non-ok first outcome is retried ONCE after
``POSTFLIGHT_RETRY_WAIT_S``. If the retry is ok, the post-flight does not fail
the run, but the outcome is recorded as ``ok_after_retry:<first outcome>``
and shown in the INCOMPLETE line and the operator brief. Otherwise the run
fails with ``postflight_reason`` = the retry's outcome; two timeouts in a row
are ``backend_unresponsive``. The worst case is two probes and one wait. The
pre-flight (#1851) is unchanged: there a timeout stays inconclusive, since a
slow backend before the batch is not a dead one. A server that still answers
``/api/tags`` while its chat calls time out is NOT caught: those units stay
``llm_error`` and the run passes on the coverage floor (#2592 fold-1 verify
F1, a known limit). Every run_summary records a ``postflight_outcome``:
``not_run``, ``ok``, ``ok_after_retry:<first>``, or the failing reason. The
operator brief and the stderr line show any outcome other than ``ok`` /
``not_run``.

Usage:
    uv run python scripts/overnight_log_review.py [--since "26 hours ago"]
                                                  [--units "sibyl-*"]
                                                  [--output-dir data/llm_reports]
                                                  [--webhook-url URL]
                                                  [--alert-threshold 70]
                                                  [--max-chars-per-service 20000]
                                                  [--time-budget-s 12600]
                                                  [--coverage-floor 0.5]
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

import typer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("overnight_log_review")

app = typer.Typer(add_completion=False, help="Overnight LLM-powered log anomaly review.")

DEFAULT_COVERAGE_FLOOR = 0.5
DEFAULT_SINCE = "26 hours ago"
# Abort reasons that mean the LLM backend itself was unusable (run_batch's
# pre-flight verdicts and its circuit breaker). A backend_down night (10-15)
# still reviewed 40 of 71; a recorded one also makes the post-flight redundant.
BACKEND_DOWN_REASONS = frozenset({"backend_down", "model_missing"})
# The only abort reasons a run may carry and still pass on coverage (#2592
# panel row 3). A fail-closed consumer is an allowlist: backend_down,
# model_missing and any reason this script does not know fail the run.
BENIGN_ABORT_REASONS = frozenset({"llm_error", "parse_error", "time_budget"})
# The one post-flight probe outcome that passes (#2592 panel round 2, R2-1).
# A fail-closed consumer is an allowlist: every other outcome is retried once,
# and a second non-ok outcome fails the run.
POSTFLIGHT_OK = "ok"
# Post-flight outcomes the stderr line and the operator brief do not mention.
# operator_brief.py keeps its own copy; a test pins that the two agree (R2-5).
POSTFLIGHT_QUIET_OUTCOMES = frozenset({POSTFLIGHT_OK, "not_run"})
# Wait before the one post-flight retry after a non-ok probe.
POSTFLIGHT_RETRY_WAIT_S = 30.0


def _postflight_sleep(seconds: float) -> None:
    """The post-flight retry wait (a module function so tests can replace it)."""
    time.sleep(seconds)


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


def _coverage_status(
    *,
    units_total: int,
    units_reviewed: int,
    aborted_reasons: list[str],
    coverage_floor: float,
    postflight_reason: str | None = None,
) -> str:
    """Classify a run as ``complete`` / ``partial`` / ``failed`` (see module doc).

    ``partial`` and ``complete`` exit 0; ``failed`` exits 2. The floor compares
    ``units_reviewed >= coverage_floor * units_total`` in exact arithmetic (the
    floor's decimal text as a fraction), so a run exactly at the floor is
    ``partial``, not ``failed``, for any floor: 0.56 * 75 is 42.00000000000001
    in binary floating point.
    """
    if units_reviewed <= 0:  # also covers units_total == 0 (reviewed <= total)
        return "failed"
    if not BENIGN_ABORT_REASONS.issuperset(aborted_reasons):
        return "failed"
    if postflight_reason is not None:  # any post-flight reason fails (R2-1)
        return "failed"
    if units_reviewed == units_total:
        return "complete"
    if units_reviewed >= Fraction(repr(coverage_floor)) * units_total:
        return "partial"
    return "failed"


def _probe_once(client: Any, model: str) -> str:
    """One post-flight probe; returns its outcome (only ``ok`` passes).

    ``None`` is ``ok``. A structured ``backend_down`` / ``model_missing``
    verdict is that reason. A :class:`~sibyl.llm.local_client.ProbeTimeout` is
    ``timeout``. A :class:`~sibyl.llm.local_client.ProbeInconclusive` (an error
    the probe would otherwise swallow into ``None``) is ``inconclusive:<kind>``.
    Any other raise is ``inconclusive:raised``. No ``check_available``, or any
    other verdict, is ``inconclusive:unstructured``. Never raises.
    """
    from sibyl.llm.local_client import ProbeInconclusive, ProbeTimeout

    check = getattr(client, "check_available", None)
    if not callable(check):
        logger.warning("post-flight: client has no check_available; inconclusive")
        return "inconclusive:unstructured"
    try:
        verdict = check(model=model, raise_on_timeout=True, raise_on_inconclusive=True)
    except ProbeTimeout as exc:
        logger.warning("post-flight probe timed out (%s)", exc)
        return "timeout"
    except ProbeInconclusive as exc:
        logger.warning("post-flight probe inconclusive (%s): %s", exc.kind, exc)
        return f"inconclusive:{exc.kind}"
    except Exception as exc:  # noqa: BLE001 - a raising probe must never crash the run
        logger.warning("post-flight probe raised (%s: %s); inconclusive", type(exc).__name__, exc)
        return "inconclusive:raised"
    if verdict is None:
        return POSTFLIGHT_OK
    reason = getattr(verdict, "reason", None)
    if reason in BACKEND_DOWN_REASONS:
        logger.warning("post-flight: LLM backend %s after the batch", reason)
        return str(reason)
    logger.warning("post-flight probe returned an unstructured result (%r); inconclusive", verdict)
    return "inconclusive:unstructured"


def _postflight(
    client: Any,
    model: str,
    *,
    retry_wait_s: float = POSTFLIGHT_RETRY_WAIT_S,
    sleep: Callable[[float], None] | None = None,
) -> tuple[str | None, str]:
    """Re-probe the backend after the batch: ``(postflight_reason, outcome)``.

    An allowlist: only ``ok`` passes. Any other first outcome is retried once
    after ``retry_wait_s``. An ``ok`` retry passes as
    ``ok_after_retry:<first outcome>`` (reason ``None``); otherwise the reason
    and the outcome are the retry's outcome, and two timeouts in a row are
    ``backend_unresponsive``. At most two probes and one wait.
    """
    first = _probe_once(client, model)
    if first == POSTFLIGHT_OK:
        return None, POSTFLIGHT_OK
    logger.warning("post-flight probe 1 of 2 was %s; retrying once in %.0fs", first, retry_wait_s)
    (sleep or _postflight_sleep)(retry_wait_s)
    second = _probe_once(client, model)
    if second == POSTFLIGHT_OK:
        outcome = f"ok_after_retry:{first}"
        logger.warning("post-flight: backend answered ok only on the retry (%s)", outcome)
        return None, outcome
    reason = "backend_unresponsive" if first == second == "timeout" else second
    logger.error("post-flight: LLM backend not ok after the batch (%s, then %s)", first, second)
    return reason, reason


def _empty_run_summary(date_tag: str, coverage_floor: float, reason: str) -> dict[str, Any]:
    """The run_summary for a run that found no sibyl-* unit to review: failed."""
    return {
        "type": "run_summary",
        "date": date_tag,
        "units_total": 0,
        "units_reviewed": 0,
        "units_aborted": 0,
        "aborted_reasons": [],
        "coverage_floor": coverage_floor,
        "failure_reason": reason,
        "postflight_reason": None,
        "postflight_outcome": "not_run",
        "status": "failed",
    }


def run_log_review(
    *,
    since: str = DEFAULT_SINCE,
    units: str = "sibyl-*",
    output_dir: Path = Path("data/llm_reports"),
    webhook_url: str | None = None,
    alert_threshold: int = 70,
    max_chars_per_service: int = 20_000,
    model: str = "claude-haiku-4-5-20251001",
    time_budget_s: float | None = None,
    coverage_floor: float = DEFAULT_COVERAGE_FLOOR,
    client: Any | None = None,
    journalctl_impl: Any | None = None,
    postflight_retry_wait_s: float = POSTFLIGHT_RETRY_WAIT_S,
) -> Path:
    """Main entry point; returns the path of the JSONL report.

    ``time_budget_s`` caps the total wall-clock spent scoring service chunks so
    the oneshot always reaches the write step before its systemd
    ``TimeoutStartSec`` (a SIGTERM there would produce zero output). ``None``
    means no budget. ``coverage_floor`` sets the reviewed share at or above
    which a partial run is ``partial`` rather than ``failed``; the verdict is
    written to the run_summary row's ``status``, which the CLI turns into the
    exit code. ``postflight_retry_wait_s`` is the wait before the one retry of
    a timed-out post-flight probe. ``client`` and ``journalctl_impl`` are
    injected by tests.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    date_tag = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    out_path = output_dir / f"log_review_{date_tag}.jsonl"

    fetch = journalctl_impl or _run_journalctl
    raw = fetch(since, units)
    if not raw.strip():
        # No data today: write the placeholder, plus a failed run_summary. Zero
        # units reviewed is not a review (#2578); on gmk an empty journal means
        # journalctl itself failed or timed out.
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
            fh.write(
                json.dumps(
                    _empty_run_summary(date_tag, coverage_floor, "no_journal_output"),
                    sort_keys=True,
                )
                + "\n"
            )
        logger.error("OVERNIGHT_REVIEW_INCOMPLETE reviewed=0 aborted=0 reasons=no_journal_output")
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
            fh.write(
                json.dumps(
                    _empty_run_summary(date_tag, coverage_floor, "no_sibyl_units"),
                    sort_keys=True,
                )
                + "\n"
            )
        logger.error("OVERNIGHT_REVIEW_INCOMPLETE reviewed=0 aborted=0 reasons=no_sibyl_units")
        return out_path

    if client is None:
        # Resolved here, not inside run_batch, so the post-flight below probes
        # the same client the batch used.
        from sibyl.llm.factory import get_llm_client

        client = get_llm_client()
    results = _review_chunks(chunks, model=model, client=client, time_budget_s=time_budget_s)

    # Run-level completeness signal (panel review of #1776, 5/7 legs): a partial
    # scan must be observable at RUN level, not only per-row — a score-only
    # aggregator over the rows would read a mostly-aborted night as all-clear.
    aborted_rows = [r for r in results if r.get("aborted")]
    units_reviewed = len(results) - len(aborted_rows)
    aborted_reasons = sorted({str(r.get("aborted_reason")) for r in aborted_rows})
    # A backend that dies in the last <5 units never trips run_batch's breaker,
    # so those units stay llm_error (or parse_error, or time_budget). Ask the
    # backend itself whenever a unit was not reviewed and no backend reason is
    # recorded yet (#2578 fold; #2592 panel row 2). The probe is GET /api/tags:
    # it catches a server that refuses or hangs, not a model runner that hangs
    # while /api/tags still answers (a known limit, fold-1 verify F1).
    postflight_reason: str | None = None
    postflight_outcome = "not_run"
    if aborted_rows and not BACKEND_DOWN_REASONS.intersection(aborted_reasons):
        postflight_reason, postflight_outcome = _postflight(
            client, model, retry_wait_s=postflight_retry_wait_s
        )
    status = _coverage_status(
        units_total=len(results),
        units_reviewed=units_reviewed,
        aborted_reasons=aborted_reasons,
        coverage_floor=coverage_floor,
        postflight_reason=postflight_reason,
    )
    with out_path.open("w", encoding="utf-8") as fh:
        for row in results:
            fh.write(json.dumps(row, sort_keys=True) + "\n")
        fh.write(
            json.dumps(
                {
                    "type": "run_summary",
                    "date": date_tag,
                    "units_total": len(results),
                    "units_reviewed": units_reviewed,
                    "units_aborted": len(aborted_rows),
                    "aborted_reasons": aborted_reasons,
                    "coverage_floor": coverage_floor,
                    "postflight_reason": postflight_reason,
                    "postflight_outcome": postflight_outcome,
                    "status": status,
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
        # Greppable one-liner for journald consumers. A ``partial`` run logs it
        # at WARNING and exits 0; a ``failed`` one logs it at ERROR and the CLI
        # exits 2, so systemd (and the incident pipeline) sees the unit failed.
        logger.log(
            logging.WARNING if status == "partial" else logging.ERROR,
            "OVERNIGHT_REVIEW_INCOMPLETE reviewed=%d aborted=%d reasons=%s status=%s%s",
            units_reviewed,
            len(aborted_rows),
            ",".join(aborted_reasons),
            status,
            f" postflight={postflight_outcome}"
            if postflight_outcome not in POSTFLIGHT_QUIET_OUTCOMES
            else "",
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

    The not-reviewed count the CLI prints; the run_summary row never carries
    ``aborted`` so it is never counted.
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


def _summary_field(report_path: Path, key: str) -> str | None:
    """A field of the report's first run_summary row, as text; ``None`` if unset."""
    for line in report_path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("type") == "run_summary":
            value = rec.get(key)
            return str(value) if value else None
    return None


def _failure_reason(report_path: Path) -> str | None:
    """The run_summary's ``failure_reason`` (set by a zero-unit run), if any."""
    return _summary_field(report_path, "failure_reason")


def _postflight_note(report_path: Path) -> str:
    """``", postflight=<outcome>"`` for the stderr line, or ``""`` when quiet (R2-4)."""
    outcome = _summary_field(report_path, "postflight_outcome")
    if outcome is None or outcome in POSTFLIGHT_QUIET_OUTCOMES:
        return ""
    return f", postflight={outcome}"


def _run_status(report_path: Path) -> str:
    """The ``status`` of the report's run_summary row; ``failed`` if absent.

    Fail-closed: a report without exactly one readable run_summary carrying a
    known status was not written by a run that finished its own accounting.
    """
    statuses: list[Any] = []
    for line in report_path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("type") == "run_summary":
            statuses.append(rec.get("status"))
    if len(statuses) == 1 and statuses[0] in ("complete", "partial"):
        return str(statuses[0])
    return "failed"


@app.command()
def main(
    since: str = typer.Option(DEFAULT_SINCE, "--since", help="journalctl --since value"),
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
    coverage_floor: float = typer.Option(
        DEFAULT_COVERAGE_FLOOR,
        "--coverage-floor",
        help=(
            "Reviewed share (0-1) at or above which a partial scan is a warning "
            "(exit 0) rather than a failure (exit 2). Zero units reviewed, or a "
            "backend_down/model_missing abort, fails whatever the share."
        ),
    ),
) -> None:
    """Review yesterday's sibyl-* logs with the local LLM and alert on anomalies."""
    if time_budget_s < 0:
        raise typer.BadParameter("--time-budget-s must be >= 0 (0 disables the budget)")
    if not 0.0 <= coverage_floor <= 1.0:
        raise typer.BadParameter("--coverage-floor must be between 0 and 1")
    out = run_log_review(
        since=since,
        units=units,
        output_dir=output_dir,
        webhook_url=webhook_url or None,
        alert_threshold=alert_threshold,
        max_chars_per_service=max_chars_per_service,
        model=model,
        time_budget_s=time_budget_s if time_budget_s > 0 else None,
        coverage_floor=coverage_floor,
    )
    typer.echo(str(out))
    # Exit-code contract (#2578; house convention 2 = detected, 1 = broken; see
    # the module docstring). The report is always written first. A ``partial``
    # scan exits 0 and its not-reviewed count stays in the WARNING line, the
    # run_summary row and the operator brief. A ``failed`` scan exits 2, so
    # systemd records the oneshot as failed and the unit-liveness incident
    # pipeline pages.
    status = _run_status(out)
    aborted = _count_aborted_rows(out)
    note = _postflight_note(out)
    if status == "failed":
        failure_reason = _failure_reason(out) if aborted == 0 else None
        if failure_reason:
            typer.echo(f"INCOMPLETE: {failure_reason} — run failed, exiting 2", err=True)
        else:
            typer.echo(
                f"INCOMPLETE: {aborted} unit(s) not reviewed{note} — run failed, exiting 2",
                err=True,
            )
        raise typer.Exit(code=2)
    if status == "partial":
        typer.echo(
            f"INCOMPLETE: {aborted} unit(s) not reviewed{note} — partial, exiting 0", err=True
        )


if __name__ == "__main__":
    try:
        app()
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        logger.exception("overnight_log_review failed: %s", exc)
        sys.exit(1)
