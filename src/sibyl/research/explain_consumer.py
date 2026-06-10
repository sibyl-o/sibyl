"""EXPLAIN ticket consumer — root-cause settlement losses + regime changes.

Closes the gap from the 2026-05-03 flywheel audit: ``EXPLAIN`` tickets
were enqueued by ``AnomalyToTicketSubscriber`` (settlement loss > $10
or regime change with confidence > 0.7) but had no consumer. Tickets
sat in the queue forever.

Per ticket the consumer:

1. Pulls payload (contract_id, loss_cents, predicted_prob, outcome,
   side, domain, settled_at).
2. Searches the lessons LanceDB sidecar
   (:mod:`sibyl.learning.lessons_vector`) for the 5 most-similar prior
   anomaly lessons — gives Claude historical context.
3. Asks Claude (via the local ``claude`` CLI; never the API per the
   `feedback_no_anthropic_api.md` policy) for a structured root-cause
   JSON: ``{root_cause, contributing_factors[], proposed_features[],
   confidence}``.
4. Writes a ``kind="manual" source="auto:explain-consumer"`` lesson
   recording the analysis (so the next synthesizer pass can fold it
   into HYPOTHESIS tickets).
5. Marks the ticket ``complete`` with the outcome JSON.

Best-effort: any failure (Claude unavailable, DB hiccup, etc.) marks
the ticket ``failed`` with retry=True so we don't lose tickets to
transient issues — the next consumer run picks them back up.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from typing import Any

from sibyl.learning.lessons import LessonsStore
from sibyl.research.queue import ResearchQueue

logger = logging.getLogger(__name__)

CLAUDE_MODEL = os.environ.get("SIBYL_EXPLAIN_MODEL", "haiku")
CLAUDE_TIMEOUT_S = int(os.environ.get("SIBYL_EXPLAIN_TIMEOUT_S", "90"))
LESSON_SOURCE = "auto:explain-consumer"

PROMPT_TEMPLATE = """You are diagnosing a settlement event in Sibyl, a quantitative trading system.

EVENT (ticket {ticket_id}):
{payload}

SIMILAR PRIOR ANOMALY LESSONS (lower distance = more similar; use these to spot recurring patterns):
{prior}

Produce ONE root-cause analysis as valid minified JSON, nothing else:

{{
  "root_cause": "one sentence — the single most likely reason this loss happened",
  "contributing_factors": ["short phrase", "short phrase", ...],
  "proposed_features": [{{"name": "...", "formula": "...", "rationale": "..."}}, ...],
  "confidence": float in [0, 1],
  "is_recurring": true | false
}}

Rules:
- contributing_factors: 1-4 items, plain English, each ≤ 80 chars
- proposed_features: 0-3 items, ONLY if a concrete, computable feature would have
  flagged this loss in advance. Prefer a DSL "formula" over existing feature columns
  so the feature can be auto-validated and backtested downstream:
    * functions: ratio(a,b), sign(a), log(a), abs(a), clip(a,lo,hi),
      rolling_mean(col,window), rolling_std(col,window), pct_change(col,n),
      z_score(col,window); plus + - * / and comparisons.
    * identifiers MUST be existing numeric feature columns; numeric literals allowed.
    * example: {{"name": "vol_regime_z", "formula": "z_score(realized_vol_30d, 90)",
      "rationale": "sizing ignored a vol-regime shift"}}
  Set "formula" to "" when you cannot express a valid one (name + rationale are
  still useful); invalid or unparseable formulas are dropped during validation
- confidence: 0.0 if you cannot determine root cause from the data; 0.5+ if there is
  a clear hypothesis; 0.8+ only if a similar prior lesson confirms the same pattern
- is_recurring: true if at least 2 of the SIMILAR PRIOR LESSONS look like the same
  root cause as this one
- Do NOT speculate about market manipulation or external causes you cannot verify
  from the payload"""


def _claude_cli_available() -> str | None:
    path = shutil.which("claude")
    if path is None:
        logger.warning("claude CLI not on PATH; explain-consumer cannot run")
    return path


def _similar_lessons(query: str, k: int = 5) -> list[dict[str, Any]]:
    try:
        from sibyl.learning.lessons_vector import search

        return search(query, k=k, kind="anomaly")
    except Exception as exc:  # noqa: BLE001
        logger.warning("lessons_vector search failed: %s", exc)
        return []


def _ask_claude(
    claude_bin: str, ticket_id: int, payload: dict[str, Any], prior: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Run claude CLI for the diagnosis. Returns None on any failure."""
    payload_str = json.dumps(payload, default=str, indent=2)[:2000]
    prior_str = (
        "\n".join(
            f"  [{h['id']}] d={h['distance']:.2f} src={h['source']} {h['summary'][:120]}"
            for h in prior
        )
        or "  (no similar prior lessons in last 90d)"
    )
    prompt = PROMPT_TEMPLATE.format(ticket_id=ticket_id, payload=payload_str, prior=prior_str)
    system_prompt = (
        "You are a strict root-cause-analysis agent for the Sibyl trading system. "
        "Read the user message and reply ONLY with valid minified JSON matching the "
        "schema. No preamble, no markdown fences, no commentary."
    )
    # Strip ANTHROPIC_API_KEY (defense-in-depth — already purged from
    # /etc/sibyl/env on 2026-05-03 but we belt-and-suspenders this so a
    # future export can't accidentally route through dead API credits).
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
            cwd="/tmp",  # avoid CLAUDE.md auto-load (~19k cache_creation tokens)
            env=child_env,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("claude CLI invocation failed for ticket %d: %s", ticket_id, exc)
        return None
    if proc.returncode != 0:
        logger.warning(
            "claude CLI exit=%d ticket=%d stderr=%r stdout=%r",
            proc.returncode,
            ticket_id,
            (proc.stderr or "")[:300],
            (proc.stdout or "")[:300],
        )
        return None
    try:
        envelope = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        logger.warning("claude CLI produced non-JSON for ticket %d: %s", ticket_id, exc)
        return None
    if envelope.get("is_error"):
        logger.warning(
            "claude CLI is_error=true ticket=%d result=%s",
            ticket_id,
            str(envelope.get("result"))[:200],
        )
        return None
    text = (envelope.get("result") or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    try:
        verdict = json.loads(text)
    except json.JSONDecodeError:
        logger.warning("claude reply not JSON-parseable for ticket %d: %s", ticket_id, text[:200])
        return None
    # Validate required keys; default missing optional ones.
    if "root_cause" not in verdict or not isinstance(verdict["root_cause"], str):
        logger.warning("claude verdict missing root_cause for ticket %d", ticket_id)
        return None
    verdict.setdefault("contributing_factors", [])
    verdict.setdefault("proposed_features", [])
    verdict.setdefault("is_recurring", False)
    try:
        confidence = float(verdict.get("confidence", 0.5))
    except (TypeError, ValueError):
        confidence = 0.5
    verdict["confidence"] = max(0.0, min(1.0, confidence))
    out: dict[str, Any] = verdict
    return out


def _query_for_payload(payload: dict[str, Any]) -> str:
    """Compose a vector-search query string from the EXPLAIN payload."""
    bits: list[str] = []
    contract = payload.get("contract_id")
    if contract:
        bits.append(f"contract {contract}")
    domain = payload.get("domain")
    if domain:
        bits.append(f"{domain} domain")
    side = payload.get("side")
    if side:
        bits.append(f"{side} side")
    loss = payload.get("loss_cents") or payload.get("realized_pnl_cents")
    if loss is not None:
        bits.append(f"settlement loss {loss} cents")
    pred = payload.get("predicted_prob")
    if pred is not None:
        try:
            bits.append(f"predicted_prob {float(pred):.2f}")
        except (TypeError, ValueError):
            pass
    return " ".join(bits) or "settlement loss anomaly"


def _act_on_verdict(
    *,
    ticket_id: int,
    payload: dict[str, Any],
    verdict: dict[str, Any],
    prior: list[dict[str, Any]],
    queue: ResearchQueue,
    store: LessonsStore,
    dry_run: bool,
) -> str:
    """Persist verdict as a lesson + complete the ticket. Returns summary line."""
    contract = payload.get("contract_id") or "(unknown)"
    domain = payload.get("domain") or None
    summary = f"explain ticket {ticket_id} → {verdict['root_cause'][:140]}"

    if dry_run:
        return f"[dry-run] {summary} (conf={verdict['confidence']:.2f})"

    detail = {
        "ticket_id": int(ticket_id),
        "contract_id": contract,
        "loss_cents": payload.get("loss_cents") or payload.get("realized_pnl_cents"),
        "predicted_prob": payload.get("predicted_prob"),
        "outcome": payload.get("outcome"),
        "side": payload.get("side"),
        "settled_at": payload.get("settled_at"),
        "root_cause": verdict["root_cause"],
        "contributing_factors": verdict["contributing_factors"],
        "proposed_features": verdict["proposed_features"],
        "is_recurring": verdict["is_recurring"],
        "similar_prior": [
            {"id": h["id"], "distance": h["distance"], "summary": h["summary"][:120]}
            for h in prior[:3]
        ],
    }

    lesson_id = store.write(
        source=LESSON_SOURCE,
        kind="manual",
        domain=domain,
        summary=summary,
        detail=detail,
        confidence=verdict["confidence"],
        links={"ticket_id": int(ticket_id), "contract_id": contract},
        # Close the trajectory loop (flywheel audit #7): caused_by_ticket_id
        # is the FK PlaybookStore's diagnose→fix→verify distillation joins on.
        # Without it every completion lesson was an orphan and the playbook
        # table stayed empty forever. (links carries it for display; this is
        # the queryable column.)
        caused_by_ticket_id=int(ticket_id),
    )

    queue.complete(
        ticket_id,
        outcome={
            "consumer": LESSON_SOURCE,
            "lesson_id": int(lesson_id),
            "verdict": "explained",
            "root_cause": verdict["root_cause"],
            "confidence": verdict["confidence"],
            "is_recurring": verdict["is_recurring"],
        },
    )
    return f"{summary} (conf={verdict['confidence']:.2f}, lesson={lesson_id})"


def consume_pending_explains(
    *,
    max_tickets: int = 5,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Claim and process up to ``max_tickets`` pending EXPLAIN tickets.

    Returns a list of per-ticket result dicts. Best-effort: tickets that
    fail at the Claude step are marked queue-failed with retry=True so
    they get another shot on the next run, never lost.
    """
    claude_bin = _claude_cli_available()
    queue = ResearchQueue()
    store = LessonsStore()
    results: list[dict[str, Any]] = []

    for _ in range(max(1, int(max_tickets))):
        ticket = queue.claim_next(kinds=["EXPLAIN"])
        if ticket is None:
            break
        try:
            queue.mark_in_progress(ticket.ticket_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("mark_in_progress failed (continuing): %s", exc)

        payload = ticket.payload if isinstance(ticket.payload, dict) else {}
        prior = _similar_lessons(_query_for_payload(payload), k=5)

        if claude_bin is None:
            logger.warning("ticket %d: no claude CLI, requeuing", ticket.ticket_id)
            queue.fail(ticket.ticket_id, "claude CLI unavailable", retry=True)
            results.append({"ticket_id": ticket.ticket_id, "status": "requeued"})
            continue

        verdict = _ask_claude(claude_bin, ticket.ticket_id, payload, prior)
        if verdict is None:
            logger.warning("ticket %d: claude verdict unavailable, requeuing", ticket.ticket_id)
            queue.fail(ticket.ticket_id, "claude verdict unavailable", retry=True)
            results.append({"ticket_id": ticket.ticket_id, "status": "requeued"})
            continue

        try:
            line = _act_on_verdict(
                ticket_id=ticket.ticket_id,
                payload=payload,
                verdict=verdict,
                prior=prior,
                queue=queue,
                store=store,
                dry_run=dry_run,
            )
            results.append(
                {
                    "ticket_id": ticket.ticket_id,
                    "status": "explained",
                    "summary": line,
                    "confidence": verdict["confidence"],
                    "is_recurring": verdict["is_recurring"],
                }
            )
        except Exception as exc:  # noqa: BLE001 — we own the lifecycle, never crash the loop
            logger.exception("ticket %d: lifecycle write failed", ticket.ticket_id)
            try:
                queue.fail(ticket.ticket_id, f"explain consumer write failed: {exc}", retry=True)
            except Exception:  # noqa: BLE001
                pass
            results.append(
                {"ticket_id": ticket.ticket_id, "status": "write_failed", "error": str(exc)}
            )

    return results
