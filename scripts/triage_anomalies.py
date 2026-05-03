"""Anomaly triage with Claude CLI — propose verdict + write GATE chat-action.

For each fresh anomaly lesson, this script:
  1. Pulls the anomaly's full detail from the LessonsStore (PG)
  2. Searches the LanceDB sidecar for the 5 most-similar prior lessons
  3. Asks Claude (via the local `claude` CLI, NOT the Anthropic API) for a
     one-line verdict + reasoning
     - DISMISS  → write a 'manual' lesson noting the dismissal, no action
     - WATCH    → write a manual lesson + 'watch' note, no action
     - OPEN_TICKET → enqueue a research_queue ticket
     - HALT     → request a HALT chat-action (operator confirms via Telegram)
  4. For DISMISS/WATCH: writes a lesson row with confidence + verdict.
  5. For OPEN_TICKET / HALT: enqueues a chat-action of kind GATE so the
     operator approves before any side-effect.

Best-effort: if Claude CLI is unavailable, falls back to logging the
anomaly to stdout so the existing bash wrapper still emits a Telegram alert.

Usage:
    triage_anomalies.py --ids 12,34,56     # explicit anomaly IDs
    triage_anomalies.py --window-min 15    # auto-discover from last N min

Exit codes:
    0  ok (triaged at least one or none new)
    1  hard error (DB / dashboard unreachable)
    2  rate-limited / no fresh anomalies (no-op)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

LOG_LEVEL = os.environ.get("SIBYL_LOG_LEVEL", "INFO").upper()
logging.basicConfig(level=LOG_LEVEL, format="[%(levelname)s] %(message)s")
logger = logging.getLogger("triage")

VERDICTS = {"DISMISS", "WATCH", "OPEN_TICKET", "HALT"}
# Claude CLI invocation. Model alias "haiku" resolves to the latest Haiku.
CLAUDE_MODEL = os.environ.get("SIBYL_TRIAGE_MODEL", "haiku")
CLAUDE_TIMEOUT_S = int(os.environ.get("SIBYL_TRIAGE_TIMEOUT_S", "60"))

PROMPT_TEMPLATE = """You are triaging an anomaly in Sibyl, a quantitative trading system.

ANOMALY:
{anomaly}

SIMILAR PRIOR LESSONS (lower distance = more similar):
{prior}

Pick exactly one verdict for this anomaly and respond ONLY with valid JSON
(no preamble, no markdown):

{{
  "verdict": "DISMISS" | "WATCH" | "OPEN_TICKET" | "HALT",
  "reason": "one sentence, plain English, why",
  "confidence": float 0..1
}}

Verdict semantics:
- DISMISS: benign / known false-positive / matches a prior dismissed lesson
- WATCH: monitor; no action required, but remember and re-check if it recurs
- OPEN_TICKET: warrants a research_queue ticket (audit / hypothesis)
- HALT: active loss risk; halt the affected strategy. Use sparingly — this
  triggers a Telegram approval flow.

Bias toward DISMISS or WATCH when uncertain. HALT only on clear evidence
of mounting loss or kill-switch precondition."""


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("--ids", type=str, default="", help="comma-separated anomaly lesson IDs")
    p.add_argument(
        "--window-min",
        type=int,
        default=15,
        help="auto-discover anomalies in last N minutes (when --ids empty)",
    )
    p.add_argument(
        "--max-anomalies",
        type=int,
        default=5,
        help="cap how many to triage in one run (default 5)",
    )
    p.add_argument("--dry-run", action="store_true", help="print verdicts; don't write")
    return p.parse_args()


def _claude_cli_available() -> str | None:
    """Return the path to the `claude` CLI, or None if not on PATH."""
    path = shutil.which("claude")
    if path is None:
        logger.warning("claude CLI not on PATH; falling back to stdout")
    return path


def _fetch_anomaly(lesson_id: int) -> dict[str, Any] | None:
    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()
    lesson = store.get(lesson_id)
    if lesson is None:
        return None
    return lesson.to_dict()


def _discover_fresh_anomalies(window_min: int, limit: int) -> list[int]:
    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()
    rows = store.list_recent(kinds=["anomaly"], limit=limit * 5)
    cutoff = datetime.now(UTC) - timedelta(minutes=window_min)
    out: list[int] = []
    for r in rows:
        d = r.to_dict()
        ts_raw = d.get("created_at")
        if not ts_raw:
            continue
        try:
            ts = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if ts < cutoff:
            continue
        out.append(int(d["id"]))
        if len(out) >= limit:
            break
    return out


def _similar_lessons(query: str, k: int = 5) -> list[dict[str, Any]]:
    try:
        from sibyl.learning.lessons_vector import search

        return search(query, k=k)
    except Exception as exc:  # noqa: BLE001
        logger.warning("vector search failed: %s", exc)
        return []


def _ask_claude(
    claude_bin: str | None, anomaly: dict[str, Any], prior: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Call `claude -p` (CLI, not API) for the verdict. None on any failure."""
    if claude_bin is None:
        return None
    anomaly_str = json.dumps(anomaly, default=str, indent=2)[:2000]
    prior_str = (
        "\n".join(
            f"  [{h['id']}] d={h['distance']:.2f} kind={h['kind']} {h['summary'][:120]}"
            for h in prior
        )
        or "  (no similar prior lessons)"
    )
    prompt = PROMPT_TEMPLATE.format(anomaly=anomaly_str, prior=prior_str)
    # Run from /tmp with --system-prompt to override Claude Code's default
    # developer-assistant persona (which would refuse to "reply ONLY with JSON")
    # and to skip CLAUDE.md auto-load (~19k tokens of cache creation per
    # call → blows past Claude Code budget caps within a few anomalies).
    system_prompt = (
        "You are a strict anomaly-triage agent for the Sibyl trading system. "
        "Read the user message carefully and reply ONLY with valid minified JSON "
        "matching the schema in the user message. No preamble, no markdown fences, "
        "no commentary. Your single response is the entire output."
    )
    # Strip ANTHROPIC_API_KEY from the inherited env: /etc/sibyl/env carries
    # a key with $0 credits, but Claude CLI prefers env-var auth over the
    # operator's Max-plan OAuth credential when both are present, so we'd
    # get "api_error_status:400 Credit balance is too low" on every call.
    # See memory/feedback_no_anthropic_api.md.
    child_env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    try:
        proc = subprocess.run(
            [
                claude_bin,
                "-p",
                "--output-format",
                "json",
                "--model",
                CLAUDE_MODEL,
                "--system-prompt",
                system_prompt,
                prompt,
            ],
            capture_output=True,
            text=True,
            timeout=CLAUDE_TIMEOUT_S,
            check=False,
            cwd="/tmp",
            env=child_env,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("claude CLI invocation failed: %s", exc)
        return None
    if proc.returncode != 0:
        logger.warning(
            "claude CLI exit=%d stderr=%r stdout=%r",
            proc.returncode,
            (proc.stderr or "")[:300],
            (proc.stdout or "")[:300],
        )
        return None
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        logger.warning("claude CLI produced non-JSON output: %s", exc)
        return None
    if envelope.get("is_error"):
        logger.warning("claude CLI is_error=true result=%s", str(envelope.get("result"))[:200])
        return None
    text = (envelope.get("result") or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    try:
        verdict = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("claude reply not JSON-parseable: %s", text[:200])
        return None
    if verdict.get("verdict") not in VERDICTS:
        logger.warning("invalid verdict from claude: %s", text[:200])
        return None
    return verdict


def _act_on_verdict(
    *,
    anomaly_id: int,
    anomaly: dict[str, Any],
    verdict: dict[str, Any],
    prior: list[dict[str, Any]],
    dry_run: bool,
) -> str:
    """Apply the verdict. Returns a one-line summary for the caller."""
    v = verdict["verdict"]
    reason = verdict.get("reason", "")
    conf = float(verdict.get("confidence", 0.5))
    summary_line = f"anomaly {anomaly_id} → {v} (conf={conf:.2f}): {reason}"

    if dry_run:
        return f"[dry-run] {summary_line}"

    from sibyl.learning.lessons import LessonsStore

    store = LessonsStore()
    if v in {"DISMISS", "WATCH"}:
        store.write(
            source="gmk:anomaly-triage",
            kind="manual",
            domain=anomaly.get("domain"),
            summary=f"triage {v}: anomaly {anomaly_id} — {reason[:160]}",
            detail={
                "verdict": v,
                "reason": reason,
                "confidence": conf,
                "anomaly_id": anomaly_id,
                "anomaly_summary": anomaly.get("summary"),
                "similar_prior": [{"id": h["id"], "distance": h["distance"]} for h in prior[:3]],
            },
            confidence=conf,
        )
        return summary_line

    if v == "OPEN_TICKET":
        try:
            from sibyl.chat_ops.actions import ChatActions

            ChatActions().request(
                kind="GATE",
                payload={
                    "gate_type": "anomaly_open_ticket",
                    "anomaly_id": anomaly_id,
                    "verdict": v,
                    "reason": reason,
                    "confidence": conf,
                    "anomaly_summary": anomaly.get("summary"),
                },
                expires_in_seconds=3600,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("OPEN_TICKET chat-action failed: %s", exc)
        return summary_line

    # HALT: severe — request HALT chat-action for operator approval
    try:
        from sibyl.chat_ops.actions import ChatActions

        strategy = (anomaly.get("detail") or {}).get("strategy") or "unknown"
        ChatActions().request(
            kind="HALT",
            payload={
                "reason": f"anomaly-triage proposed HALT: {reason}",
                "strategy": strategy,
                "anomaly_id": anomaly_id,
                "confidence": conf,
            },
            expires_in_seconds=600,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("HALT chat-action failed: %s", exc)
    return summary_line


def main() -> int:
    args = _parse_args()
    if args.ids.strip():
        ids = [int(x) for x in args.ids.split(",") if x.strip().isdigit()]
    else:
        ids = _discover_fresh_anomalies(args.window_min, args.max_anomalies)
    if not ids:
        logger.info("no fresh anomalies in last %d min", args.window_min)
        return 2

    claude_bin = _claude_cli_available()
    triaged = 0
    for aid in ids[: args.max_anomalies]:
        anomaly = _fetch_anomaly(aid)
        if anomaly is None:
            logger.warning("anomaly id=%d not found in lessons store", aid)
            continue
        query = (anomaly.get("summary") or "") + " " + json.dumps(anomaly.get("detail") or {})[:500]
        prior = _similar_lessons(query, k=5)
        verdict = _ask_claude(claude_bin, anomaly, prior)
        if verdict is None:
            # Fallback: emit anomaly summary to stdout for bash-level Telegram path
            line = (anomaly.get("summary") or "")[:160]
            print(f"[fallback] anomaly {aid}: {line}")
            continue
        line = _act_on_verdict(
            anomaly_id=aid,
            anomaly=anomaly,
            verdict=verdict,
            prior=prior,
            dry_run=args.dry_run,
        )
        print(line)
        triaged += 1

    return 0 if triaged > 0 else 2


if __name__ == "__main__":
    # Make `import sibyl.*` work when run directly (without uv run).
    sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
    sys.exit(main())
