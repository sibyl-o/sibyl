"""Sibyl Slack ops bot — interactive operator console (Phase C).

Runs as a standalone systemd service (``deploy/systemd/sibyl-slack-app.service``).
The bot connects to Slack in **Socket Mode** — an outbound WebSocket — so no
public URL or webhook ingress is needed; it can run on the same single-host
deployment as the rest of Sibyl.

Slash commands handled (see :func:`_register_handlers`):

- ``/sibyl status`` — render NAV / day PnL / gross expo / open recs / kill
  switch summary by querying the dashboard API. The kill switch is each paper
  book's own (B1's HALTED / ARMED / unknown / "no kill switch", from
  ``/api/trading``): "armed" only when every book reports exactly ARMED.
- ``/sibyl halt <strategy>`` — open a confirmation modal; on submit, write the
  strategy's halt file via :mod:`sibyl.monitoring.strategy_kill_switch` and
  broadcast what it really does: no running trader reads that file unless the
  key is one of :data:`STRATEGY_HALT_FILE_READERS` (no effect until PO6).
- ``/sibyl resume <strategy>`` — same flow, clears the halt.
- ``/sibyl approve <rec_id>`` / ``/sibyl reject <rec_id>`` — resolve a
  pending recommendation in :mod:`sibyl.monitoring.recommendations` and
  edit the original Slack message.
- ``/sibyl dashboard <name>`` — return a Grafana deep-link, validated
  against an allowlist.
- ``/sibyl ask <question>`` — Ollama tool-calling NLQ. Acks within 3s
  with a "thinking..." Block Kit message, then a background task fans
  through :func:`sibyl.monitoring.llm_nlq.answer` and edits the Slack
  message with the final answer + cited tool calls + thumbs feedback.

Block Kit button actions ``rec_approve`` / ``rec_reject`` share the same
code path as the slash commands so an operator can resolve a rec by
clicking the button or by typing the slash command.

Every actuating command writes a ``OPERATOR_OVERRIDE``-shaped row to
``data/audit_trail.jsonl`` for compliance.

The module degrades gracefully when ``slack_bolt`` is not installed
(optional ``[ops]`` extra). Importing the module always succeeds; running
``async_main`` raises a clear error if the dependency is missing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from sibyl.monitoring.books import KS_ARMED, KS_HALTED, KS_NONE, KS_UNKNOWN

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# Local ops-dashboard read API. Phase A and B own the routes; we only
# query the read endpoints here.
DASHBOARD_BASE_URL = os.environ.get("SIBYL_DASHBOARD_URL", "http://localhost:8271").rstrip("/")
GRAFANA_BASE_URL = os.environ.get("SIBYL_GRAFANA_URL", "https://grafana.sibyl.local").rstrip("/")

# Allowlist for /sibyl dashboard <name>. Anything not in this set is
# rejected to prevent the LLM (Phase D) or a malicious user from passing
# arbitrary slugs that could be used for SSRF or for path injection in the
# Grafana URL.
DASHBOARD_ALLOWLIST = frozenset({"live", "risk", "domain", "infra"})

# Block Kit action_ids for the rec approve/reject buttons. Match the
# pattern in docs/research/grafana_slack_ops_design.md §4c.
REC_ACTION_RE = re.compile(r"^rec_(approve|reject)$")

# Block Kit action_ids for the incident ack/snooze/resolve/pin buttons (P1c).
INCIDENT_ACTION_RE = re.compile(
    r"^incident_(ack|snooze_4h|snooze_24h|snooze_tomorrow|resolve|pin)$"
)

# ``/sibyl halt <key>`` writes ``data/kill_switches/<key>.halted``. These are
# the ONLY keys whose halt file a process that trades reads (exact match: gmk's
# filesystem is case-sensitive). No book's trader reads any of them: the
# ``sibyl run`` books and the copy trader read only the per-domain data-quality
# halt (via RiskManager), the OCaml DX traders read only the IPC halt.json
# (ChatOps ``/halt``), and econ-MM / VRP / the Alpaca snapshot read no halt.
# PO6 is the planned real wiring. Pinned by
# ``tests/unit/risk/test_halt_answers_honest.py`` (AST tripwire over src/ and
# scripts/): a new reader fails it, and these notes must be revisited.
STRATEGY_HALT_FILE_READERS: dict[str, str] = {
    "festina": "`sibyl festina execute` (it refuses live execution)",
    "basis_harvest": "the basis-harvest orchestrator (it skips its cycle)",
    "funding_harvest": "the funding-harvest orchestrator (it skips its cycle)",
    "put_write": "the put-write orchestrator (it skips its cycle)",
}
HALT_NOTE_NO_READER = (
    "halt file written, but no running trader reads it: no effect on trading until PO6"
)


def halt_effect(strategy: str) -> tuple[str, str]:
    """``(effect, note)`` for a strategy halt file: what writing it really does.

    ``effect`` is machine-readable: ``"none"`` (no process that trades reads
    this key's file) or ``"reader"`` (exactly one reader in
    :data:`STRATEGY_HALT_FILE_READERS` reads it: an orchestrator for the harvest and
    put-write keys, the ``sibyl festina execute`` CLI for ``festina``; still no
    book's trader does).
    """
    reader = STRATEGY_HALT_FILE_READERS.get(strategy)
    if reader is None:
        return "none", HALT_NOTE_NO_READER
    return "reader", (
        f"halt file written; only {reader} reads it. "
        "No book's trader reads it: no effect on any book until PO6"
    )


# Where the audit trail JSONL lives — same convention as recommendations.py.
def _audit_trail_path() -> Path:
    """Resolve ``data/audit_trail.jsonl`` robustly relative to the repo root.

    Mirrors :func:`sibyl.monitoring.recommendations._default_queue_dir` so
    the slack bot writes to the same audit log regardless of cwd.
    """
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env) / "audit_trail.jsonl"
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "audit_trail.jsonl"
        cur = cur.parent
    return Path.cwd() / "data" / "audit_trail.jsonl"


# ---------------------------------------------------------------------------
# Audit logging helper
# ---------------------------------------------------------------------------


def write_audit(
    *,
    actor: str,
    action: str,
    target: str,
    request_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Append an ``operator_override`` row to ``data/audit_trail.jsonl``.

    Schema (per the Phase C plan):
        {event_type, actor, action, target, source, ts, request_id, ...}

    Best-effort; never raises. The slack handler will already have ack'd
    the slash command before this is called.
    """
    path = _audit_trail_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        entry: dict[str, Any] = {
            "event_type": "operator_override",
            "actor": actor,
            "action": action,
            "target": target,
            "source": "slack",
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "request_id": request_id or uuid.uuid4().hex[:16],
        }
        if extra:
            entry.update(extra)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except OSError as exc:
        logger.warning("audit write failed: %s", exc)


# ---------------------------------------------------------------------------
# Block Kit renderers
# ---------------------------------------------------------------------------


#: A status that names a halt other than the kill-switch latch: the copy trader's
#: daily-loss cutout, ``books.DAILY_LOSS_CUTOUT_LABEL`` ("halted: daily-loss cutout
#: (stays until manually reset)", K1+K2 #2550). Shown with its own text, as
#: halted: never armed, and never the latch's TRIPPED.
_OTHER_HALT_PREFIX = "halted:"
_OTHER_HALT = "halted"

#: The Kill switch headline is the least safe status any book reports, so it reads
#: "armed" only when EVERY book's status is exactly :data:`books.KS_ARMED`.
_KS_HEADLINES: tuple[tuple[str, str], ...] = (
    (KS_HALTED, ":rotating_light: TRIPPED"),
    (_OTHER_HALT, ":octagonal_sign: halted"),
    (KS_UNKNOWN, ":grey_question: unknown"),
    (KS_NONE, ":heavy_minus_sign: no kill switch"),
    (KS_ARMED, ":white_check_mark: armed"),
)


def _book_kill_switch(row: Any) -> tuple[str, str, str]:
    """One ``/api/trading`` book row as (name, class, detail), by allow-list.

    The class is B1's status (:func:`books.kill_switch_status`), or ``halted`` for a
    ``halted:`` status. A row without a status falls back as paper_cli and the Paper
    Trading page do: HALTED when latched, else unknown. Anything unrecognised, a future
    status included, is unknown and shown verbatim: never armed.
    """
    if not isinstance(row, dict):
        return "?", KS_UNKNOWN, "unreadable row"
    name = str(row.get("book") or row.get("label") or "?")
    status = row.get("kill_switch_status")
    if not isinstance(status, str) or not status:
        status = KS_HALTED if row.get("kill_switch_active") is True else KS_UNKNOWN
    if status in (KS_HALTED, KS_ARMED, KS_UNKNOWN, KS_NONE):
        return name, status, ""
    if status.startswith(_OTHER_HALT_PREFIX):
        return name, _OTHER_HALT, status
    return name, KS_UNKNOWN, f'status "{status}" not recognised'


def _kill_switch_text(payload: dict[str, Any]) -> str:
    """The Kill switch field: each paper book's own kill switch, from ``/api/trading``.

    ``/api/risk`` is not the source: it has never carried the ``kill_switch`` field this
    read before (so every status read "armed"), and its ``kill_switch_active`` and
    ``kill_switches`` include portal halt files, which no book's trader reads (B1).
    """
    trading = payload.get("trading")
    books = [_book_kill_switch(r) for r in trading] if isinstance(trading, list) else []
    classes = [cls for _, cls, _ in books]
    head = next((h for cls, h in _KS_HEADLINES if cls in classes), dict(_KS_HEADLINES)[KS_UNKNOWN])
    lines = ["*Kill switch*", head]
    if not books:
        errors = payload.get("fetch_errors")
        reason = errors.get("trading") if isinstance(errors, dict) else None
        lines.append(
            "no paper book reported a kill-switch status"
            f" ({reason or 'no book list from /api/trading'})"
        )
        return "\n".join(lines)
    counts = f"{classes.count(KS_ARMED)} of {len(books)} paper books armed"
    for cls in (KS_HALTED, _OTHER_HALT, KS_UNKNOWN, KS_NONE):
        if cls in classes:
            counts += f" · {classes.count(cls)} {cls}"
    lines.append(counts)
    halted = [name for name, cls, _ in books if cls == KS_HALTED]
    if halted:
        lines.append(f"{KS_HALTED}: " + ", ".join(halted))
    lines.extend(f"{name}: {detail}" for name, cls, detail in books if cls == _OTHER_HALT)
    unknown = [f"{n} ({d})" if d else n for n, cls, d in books if cls == KS_UNKNOWN]
    if unknown:
        lines.append(f"{KS_UNKNOWN}: " + ", ".join(unknown))
    return "\n".join(lines)


def render_status_blocks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Render ``/sibyl status`` Block Kit blocks from the dashboard payloads.

    ``payload`` is a merged view: {"status": ..., "trading": ..., "risk": ...}, plus
    ``fetch_errors`` naming any route that failed. Missing fields render as ``n/a``
    rather than raising — operators get a partial answer when one endpoint is down; a
    missing kill-switch status reads unknown, never armed.
    """
    status = payload.get("status") or {}
    trading = payload.get("trading") or []

    nav = status.get("nav_usd") or status.get("nav") or "n/a"
    day_pnl = status.get("day_pnl_usd") or status.get("day_pnl") or "n/a"
    gross_expo = status.get("gross_exposure_usd") or status.get("gross_exposure") or "n/a"

    open_recs = 0
    if isinstance(trading, list):
        open_recs = sum(1 for r in trading if isinstance(r, dict) and r.get("status") == "pending")
    elif isinstance(trading, dict):
        open_recs = int(trading.get("open_recs", 0) or 0)

    grafana_link = f"{GRAFANA_BASE_URL}/d/sibyl-live"

    return [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Sibyl status"},
        },
        {
            "type": "section",
            "fields": [
                {"type": "mrkdwn", "text": f"*NAV*\n{nav}"},
                {"type": "mrkdwn", "text": f"*Day PnL*\n{day_pnl}"},
                {"type": "mrkdwn", "text": f"*Gross exposure*\n{gross_expo}"},
                {"type": "mrkdwn", "text": f"*Open recs*\n{open_recs}"},
                {"type": "mrkdwn", "text": _kill_switch_text(payload)},
            ],
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": "Open Live Ops"},
                    "url": grafana_link,
                    "action_id": "open_live_ops",
                }
            ],
        },
    ]


def render_ask_thinking_blocks(question: str) -> list[dict[str, Any]]:
    """Initial response while ``/sibyl ask`` is computing.

    Slack's three-second slash-command ack contract means we can't block
    on Ollama; we post this immediately and replace it once the LLM
    returns. ``question`` is echoed so the operator sees what they sent
    even if their client truncates the slash command.
    """
    truncated = (question or "").strip()
    if len(truncated) > 250:
        truncated = truncated[:247] + "..."
    return [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": f":hourglass_flowing_sand: thinking about: _{truncated}_",
            },
        }
    ]


def render_ask_answer_blocks(answer: Any) -> list[dict[str, Any]]:
    """Final Block Kit blocks for ``/sibyl ask``.

    ``answer`` is an :class:`sibyl.monitoring.llm_nlq.Answer`. Layout:

    1. Section — the model's text reply.
    2. Section — "Cited tool calls:" + each call as a code-block bullet.
    3. (optional) Actions row with "Open in Grafana" deep-link button.
    4. Actions row with thumbs-up / thumbs-down feedback buttons.
    """
    blocks: list[dict[str, Any]] = []

    text = getattr(answer, "text", "") or "(no response)"
    blocks.append(
        {
            "type": "section",
            "text": {"type": "mrkdwn", "text": text},
        }
    )

    citations = getattr(answer, "citations", []) or []
    if citations:
        lines: list[str] = ["*Cited tool calls:*"]
        for c in citations:
            tool = c.get("tool", "?")
            args = c.get("args") or {}
            arg_str = ", ".join(f"{k}={v!r}" for k, v in args.items())
            summary = c.get("result_summary") or ""
            lines.append(f"`{tool}({arg_str})` — {summary}")
        blocks.append(
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "\n".join(lines)},
            }
        )

    grafana_link = getattr(answer, "grafana_link", None)
    if grafana_link:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "Open in Grafana"},
                        "url": grafana_link,
                        "action_id": "open_grafana_explore",
                    }
                ],
            }
        )

    # Feedback row — recorded to data/llm_nlq/feedback.jsonl by the
    # ask_thumbs_up / ask_thumbs_down handlers below.
    blocks.append(
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": ":thumbsup:"},
                    "action_id": "ask_thumbs_up",
                    "value": "up",
                },
                {
                    "type": "button",
                    "text": {"type": "plain_text", "text": ":thumbsdown:"},
                    "action_id": "ask_thumbs_down",
                    "value": "down",
                },
            ],
        }
    )

    return blocks


def _ask_feedback_path() -> Path:
    """Resolve ``data/llm_nlq/feedback.jsonl`` for thumbs handlers."""
    env = os.environ.get("SIBYL_DATA_DIR", "").strip()
    if env:
        return Path(env) / "llm_nlq" / "feedback.jsonl"
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent / "data" / "llm_nlq" / "feedback.jsonl"
        cur = cur.parent
    return Path.cwd() / "data" / "llm_nlq" / "feedback.jsonl"


def write_ask_feedback(*, actor: str, vote: str, body: dict[str, Any]) -> None:
    """Append a thumbs vote row to ``data/llm_nlq/feedback.jsonl``.

    Captures the message ts + channel from the click payload so we can
    correlate the feedback to the original question on session-replay.
    """
    path = _ask_feedback_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        message = body.get("message") or {}
        container = body.get("container") or {}
        entry = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "actor": actor,
            "vote": vote,
            "message_ts": container.get("message_ts") or message.get("ts"),
            "channel_id": container.get("channel_id") or (body.get("channel") or {}).get("id"),
        }
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except OSError as exc:
        logger.warning("ask feedback write failed: %s", exc)


async def run_ask(
    question: str,
    *,
    response_url: str | None,
    actor: str,
) -> dict[str, Any]:
    """Background task: call llm_nlq.answer and edit the Slack message.

    Slack delivers slash commands with a ``response_url`` good for ~30
    minutes; POSTing to it replaces the original "thinking..." message
    that we sent during the synchronous ``ack``. Returns the merged
    payload (so tests can introspect without mocking httpx).
    """
    from sibyl.monitoring.llm_nlq import answer as nlq_answer

    try:
        result = await nlq_answer(question)
    except Exception as exc:  # noqa: BLE001
        logger.exception("ask: nlq_answer failed: %s", exc)
        text = f":warning: ask failed: {exc}"
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
    else:
        blocks = render_ask_answer_blocks(result)

    payload = {"replace_original": True, "blocks": blocks}

    if response_url:
        try:
            import httpx

            async with httpx.AsyncClient(timeout=10.0) as http:
                await http.post(response_url, json=payload)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ask: response_url POST failed: %s", exc)

    write_audit(
        actor=actor,
        action="ask",
        target=question[:200],
        extra={"tool_call_count": getattr(locals().get("result"), "tool_call_count", 0)},
    )
    return payload


def render_confirm_modal(
    *,
    action: str,
    strategy: str,
    callback_id: str,
) -> dict[str, Any]:
    """Build a Block Kit ``views.open`` payload for halt/resume confirmation.

    Returns a Slack ``view`` dict suitable for ``client.views_open`` —
    private_metadata carries the strategy name through to the
    ``view_submission`` handler. A halt modal states the halt's real effect
    (:func:`halt_effect`) before the operator confirms.
    """
    effect_line = f"*Effect:* {halt_effect(strategy)[1]}\n\n" if action == "halt" else ""
    return {
        "type": "modal",
        "callback_id": callback_id,
        "private_metadata": json.dumps({"strategy": strategy, "action": action}),
        "title": {"type": "plain_text", "text": f"Confirm {action}"},
        "submit": {"type": "plain_text", "text": "Confirm"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        f"*Action:* `{action}`\n"
                        f"*Strategy:* `{strategy}`\n\n"
                        f"{effect_line}"
                        "This will be broadcast to `#sibyl-ops` and recorded in "
                        "`data/audit_trail.jsonl`. Proceed?"
                    ),
                },
            }
        ],
    }


# ---------------------------------------------------------------------------
# Action implementations (factored out so they're testable without slack_bolt)
# ---------------------------------------------------------------------------


async def fetch_status_payload() -> dict[str, Any]:
    """Pull /api/status, /api/trading, /api/risk into a single dict.

    Each request is independently best-effort. A failed sub-request maps
    to an empty dict so :func:`render_status_blocks` can still render, and
    ``fetch_errors`` names the route and the exception's class (never its
    message), so the status can say why it is unknown.
    """
    try:
        import httpx
    except ImportError:
        logger.warning("httpx not installed; /sibyl status returning empty payload")
        return {}

    out: dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=5.0) as client:
        for key, route in (
            ("status", "/api/status"),
            ("trading", "/api/trading"),
            ("risk", "/api/risk"),
        ):
            try:
                resp = await client.get(f"{DASHBOARD_BASE_URL}{route}")
                resp.raise_for_status()
                out[key] = resp.json()
            except Exception as exc:
                logger.warning("dashboard %s fetch failed: %s", route, exc)
                out[key] = {}
                out.setdefault("fetch_errors", {})[key] = f"{route} failed: {type(exc).__name__}"
    return out


def parse_command(raw: str) -> tuple[str, str]:
    """Split ``/sibyl status foo bar`` into ``("status", "foo bar")``.

    Tolerant: empty input → ``("", "")``. Whitespace-stripped on both sides.
    """
    text = (raw or "").strip()
    if not text:
        return "", ""
    sub, _, rest = text.partition(" ")
    return sub.strip(), rest.strip()


def validate_dashboard_name(name: str) -> str | None:
    """Return the validated slug or ``None`` when not in the allowlist."""
    slug = re.sub(r"[^a-z0-9-]", "", (name or "").lower())
    if slug in DASHBOARD_ALLOWLIST:
        return slug
    return None


def dashboard_url(slug: str) -> str:
    """Compose the Grafana deep-link for a dashboard slug."""
    return f"{GRAFANA_BASE_URL}/d/{slug}"


def halt_strategy(strategy: str, *, actor: str) -> dict[str, Any]:
    """Write the per-strategy halt file + audit. Returns a result dict.

    ``halted`` is the halt FILE's state (``strategy_kill_switch.is_halted``),
    not a trading effect: ``effect`` / ``note`` say what the file really does
    (:func:`halt_effect`).
    """
    from sibyl.monitoring import strategy_kill_switch as sks

    reason = f"manual via slack actor={actor}"
    sks.halt_file(strategy, reason)
    write_audit(actor=actor, action="halt", target=strategy, extra={"reason": reason})
    effect, note = halt_effect(strategy)
    return {
        "ok": True,
        "strategy": strategy,
        "halted": True,
        "reason": reason,
        "effect": effect,
        "note": note,
    }


def render_halt_post(result: dict[str, Any], *, actor: str) -> str:
    """The ``#sibyl-ops`` broadcast for a confirmed ``/sibyl halt``: its real effect."""
    emoji = ":warning:" if result.get("effect") == "none" else ":rotating_light:"
    return (
        f"{emoji} <@{actor}> /sibyl halt `{result.get('strategy')}`: "
        f"{result.get('note')} (reason: {result.get('reason')})"
    )


def resume_strategy(strategy: str, *, actor: str) -> dict[str, Any]:
    """Clear the per-strategy halt + write audit.

    A weather book is refused by ``clear_halt`` itself (PR-S), and so is a ``ruin``
    latch (only the CLI's ``--ruin`` acknowledges one): the refusal is audited and
    returned as ``error``, and nothing is cleared."""
    from sibyl.monitoring import strategy_kill_switch as sks

    try:
        cleared = sks.clear_halt(strategy, reason=f"manual via slack actor={actor}")
    except (sks.WeatherClearRefused, sks.RuinClearRefused) as exc:
        write_audit(actor=actor, action="resume", target=strategy, extra={"refused": str(exc)})
        return {"ok": False, "strategy": strategy, "error": str(exc)}
    write_audit(
        actor=actor,
        action="resume",
        target=strategy,
        extra={"cleared": cleared},
    )
    return {"ok": cleared, "strategy": strategy, "halted": False}


def resolve_recommendation(rec_id: str, decision: str, *, actor: str) -> dict[str, Any]:
    """Approve or reject a recommendation by id; write audit; return result."""
    from sibyl.monitoring.recommendations import RecommendationQueue

    if decision not in {"approve", "reject"}:
        return {"ok": False, "error": f"unknown decision: {decision}"}

    queue = RecommendationQueue()
    # Literal narrowing: pick a typed pair so RecStatus matches at the call.
    new_status: Literal["approved", "rejected"] = (
        "approved" if decision == "approve" else "rejected"
    )
    rec = queue.mark(
        rec_id,
        new_status,
        notes=f"slack:{decision} actor={actor}",
    )
    if rec is None:
        return {"ok": False, "error": f"rec {rec_id} not found"}

    write_audit(
        actor=actor,
        action=decision,
        target=rec_id,
        request_id=rec_id,
        extra={"strategy": rec.strategy, "ticker": rec.ticker},
    )
    return {"ok": True, "rec_id": rec_id, "decision": decision, "strategy": rec.strategy}


def resolve_incident_action(action_id: str, incident_id: int, *, actor: str) -> dict[str, Any]:
    """Build IncidentStore + GitHubClient fresh (mirrors resolve_recommendation's
    per-call construction — cheap, no persistent connection held) and
    delegate to incident_slack_actions.handle_incident_action."""
    from sibyl.monitoring.incident_github import GitHubClient
    from sibyl.monitoring.incident_slack_actions import handle_incident_action
    from sibyl.monitoring.incident_store import IncidentStore

    store = IncidentStore()
    gh_client = GitHubClient.from_env()
    result = handle_incident_action(action_id, incident_id, actor, store=store, gh_client=gh_client)
    write_audit(
        actor=actor,
        action=action_id,
        target=str(incident_id),
        request_id=str(incident_id),
        extra={"ok": result.get("ok")},
    )
    return result


# ---------------------------------------------------------------------------
# slack_bolt wiring
# ---------------------------------------------------------------------------


REQUIRED_ENV_VARS = (
    "SLACK_BOT_TOKEN",
    "SLACK_APP_TOKEN",
    "SLACK_SIGNING_SECRET",
)


def _check_env() -> list[str]:
    """Return the list of missing required env vars (empty == OK)."""
    return [v for v in REQUIRED_ENV_VARS if not os.environ.get(v, "").strip()]


def build_app() -> Any:
    """Construct the ``AsyncApp`` and register every handler.

    Raises ``RuntimeError`` if ``slack_bolt`` is missing or required env
    vars are unset. Kept separate from :func:`async_main` so tests can
    construct the app with patched env + mocked slack_bolt.
    """
    missing = _check_env()
    if missing:
        raise RuntimeError(
            "Sibyl Slack app missing required env vars: "
            + ", ".join(missing)
            + ". Set them in /etc/sibyl/env before launching the systemd unit."
        )

    try:
        from slack_bolt.async_app import AsyncApp
    except ImportError as exc:
        raise RuntimeError(
            "slack_bolt is not installed. Install the optional [ops] extra: "
            "pip install 'sibyl[ops]'."
        ) from exc

    bolt = AsyncApp(
        token=os.environ["SLACK_BOT_TOKEN"],
        signing_secret=os.environ["SLACK_SIGNING_SECRET"],
    )
    _register_handlers(bolt)
    return bolt


def _register_handlers(bolt: Any) -> None:
    """Attach every slash command, action, and view-submission handler."""

    @bolt.command("/sibyl")
    async def sibyl_cmd(ack, command, respond, client) -> None:  # noqa: ANN001
        await ack()  # MUST ack within 3s — Slack will time out otherwise.
        sub, rest = parse_command(command.get("text", ""))
        user_id = command.get("user_id", "unknown")
        trigger_id = command.get("trigger_id")

        try:
            if sub == "status":
                payload = await fetch_status_payload()
                await respond(blocks=render_status_blocks(payload))
            elif sub in ("halt", "resume"):
                strategy = rest.strip() or ""
                if not strategy:
                    await respond(text=f"usage: /sibyl {sub} <strategy>")
                    return
                view = render_confirm_modal(
                    action=sub,
                    strategy=strategy,
                    callback_id=f"sibyl_confirm_{sub}",
                )
                # views.open is the canonical "ask the operator to confirm"
                # gesture per the Phase C plan §4. We don't mutate state
                # until the view_submission fires.
                await client.views_open(trigger_id=trigger_id, view=view)
            elif sub == "approve":
                rec_id = rest.strip()
                result = resolve_recommendation(rec_id, "approve", actor=user_id)
                if result.get("ok"):
                    await respond(
                        text=f":white_check_mark: approved `{rec_id}` "
                        f"({result.get('strategy', '?')}) by <@{user_id}>"
                    )
                else:
                    await respond(text=f":x: {result.get('error', 'failed')}")
            elif sub == "reject":
                rec_id = rest.strip()
                result = resolve_recommendation(rec_id, "reject", actor=user_id)
                if result.get("ok"):
                    await respond(
                        text=f":no_entry: rejected `{rec_id}` "
                        f"({result.get('strategy', '?')}) by <@{user_id}>"
                    )
                else:
                    await respond(text=f":x: {result.get('error', 'failed')}")
            elif sub == "dashboard":
                slug = validate_dashboard_name(rest)
                if slug is None:
                    await respond(
                        text=(
                            f":x: unknown dashboard `{rest}`. "
                            f"Allowed: {sorted(DASHBOARD_ALLOWLIST)}"
                        )
                    )
                else:
                    await respond(text=f"<{dashboard_url(slug)}|Open {slug}>")
            elif sub == "ask":
                question = rest.strip()
                if not question:
                    await respond(text="usage: /sibyl ask <question>")
                    return
                # Initial "thinking..." Block Kit message — must land
                # before the LLM call to satisfy Slack's three-second
                # ack contract (we already ack'd above; this is the
                # body of the initial response).
                await respond(blocks=render_ask_thinking_blocks(question))
                response_url = command.get("response_url")
                # Background task replaces the message via response_url
                # once Ollama returns. Ignored by linters: asyncio.create_task
                # without await is intentional fire-and-forget.
                asyncio.create_task(  # noqa: RUF006
                    run_ask(question, response_url=response_url, actor=user_id)
                )
            else:
                await respond(
                    text=(
                        "usage: status | halt <s> | resume <s> | "
                        "approve <id> | reject <id> | dashboard <name> | ask <q>"
                    )
                )
        except Exception as exc:  # noqa: BLE001 — slash handler must not crash
            logger.exception("slash handler error: %s", exc)
            await respond(text=f":warning: error: {exc}")

    @bolt.view("sibyl_confirm_halt")
    async def confirm_halt(ack, body, client) -> None:  # noqa: ANN001
        await ack()
        meta = json.loads(body["view"]["private_metadata"])
        strategy = meta["strategy"]
        actor = body["user"]["id"]
        result = halt_strategy(strategy, actor=actor)
        channel = os.environ.get("SLACK_CHANNEL_OPS", "").strip()
        if channel:
            try:
                await client.chat_postMessage(
                    channel=channel,
                    text=render_halt_post(result, actor=actor),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("ops channel post failed: %s", exc)

    @bolt.view("sibyl_confirm_resume")
    async def confirm_resume(ack, body, client) -> None:  # noqa: ANN001
        await ack()
        meta = json.loads(body["view"]["private_metadata"])
        strategy = meta["strategy"]
        actor = body["user"]["id"]
        result = resume_strategy(strategy, actor=actor)
        if "error" in result:
            text = f":no_entry: <@{actor}> resume of `{strategy}` refused: {result['error']}"
        else:
            text = f":white_check_mark: <@{actor}> resumed strategy `{strategy}`"
        channel = os.environ.get("SLACK_CHANNEL_OPS", "").strip()
        if channel:
            try:
                await client.chat_postMessage(channel=channel, text=text)
            except Exception as exc:  # noqa: BLE001
                logger.warning("ops channel post failed: %s", exc)

    @bolt.action("ask_thumbs_up")
    async def thumbs_up(ack, action, body, respond) -> None:  # noqa: ANN001
        await ack()
        actor = body.get("user", {}).get("id", "unknown")
        write_ask_feedback(actor=actor, vote="up", body=body)

    @bolt.action("ask_thumbs_down")
    async def thumbs_down(ack, action, body, respond) -> None:  # noqa: ANN001
        await ack()
        actor = body.get("user", {}).get("id", "unknown")
        write_ask_feedback(actor=actor, vote="down", body=body)

    @bolt.action(INCIDENT_ACTION_RE)
    async def incident_action(ack, body, action, respond) -> None:  # noqa: ANN001
        await ack()
        incident_id_str = action.get("value", "")
        actor = body["user"]["id"]
        try:
            incident_id = int(incident_id_str)
        except ValueError:
            await respond(text=":x: malformed incident id", replace_original=True)
            return
        result = resolve_incident_action(action.get("action_id", ""), incident_id, actor=actor)
        if result.get("ok"):
            await respond(text=result.get("text", "done"), replace_original=True)
        else:
            await respond(text=f":x: {result.get('error', 'failed')}", replace_original=True)

    @bolt.action(REC_ACTION_RE)
    async def rec_decision(ack, body, action, respond) -> None:  # noqa: ANN001
        await ack()
        rec_id = action.get("value", "")
        decision_match = REC_ACTION_RE.match(action.get("action_id", ""))
        if not decision_match:
            await respond(text=":x: malformed action_id")
            return
        decision = decision_match.group(1)
        actor = body["user"]["id"]
        result = resolve_recommendation(rec_id, decision, actor=actor)
        if result.get("ok"):
            emoji = ":white_check_mark:" if decision == "approve" else ":no_entry:"
            await respond(
                text=f"{emoji} {decision} on `{rec_id}` by <@{actor}>",
                replace_original=True,
            )
        else:
            await respond(text=f":x: {result.get('error', 'failed')}")


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


async def async_main() -> None:
    """Launch the Socket Mode handler. Blocks until the process is killed."""
    try:
        from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
    except ImportError as exc:
        raise RuntimeError("slack_bolt is not installed. pip install 'sibyl[ops]'.") from exc

    bolt = build_app()
    handler = AsyncSocketModeHandler(bolt, os.environ["SLACK_APP_TOKEN"])
    logger.info(
        "sibyl-slack-app starting; dashboard=%s grafana=%s",
        DASHBOARD_BASE_URL,
        GRAFANA_BASE_URL,
    )
    await handler.start_async()


def main() -> None:
    """Synchronous entrypoint for ``python -m sibyl.monitoring.slack_app``."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(async_main())


if __name__ == "__main__":
    main()
