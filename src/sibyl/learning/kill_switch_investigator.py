"""Kill-switch trip → headless Claude → draft PR flywheel.

When ``KillSwitch._trigger()`` fires, ``PgEventBus.publish_kill_switch``
writes a row to ``sibyl_events`` (channel=``kill_switch``,
event_type=``trip``). Migration 003's ``trg_sibyl_event_notify`` fans
that row out as ``NOTIFY sibyl_kill_switch`` carrying
``{id, event_type, domain}``. Until this module landed, nothing
subscribed — operators learned about trips from journalctl, Telegram,
or the halts panel and then opened a session by hand.

This module closes that loop:

    NOTIFY sibyl_kill_switch
        → KillSwitchInvestigatorDaemon (LISTEN/NOTIFY listener thread)
        → KillSwitchInvestigatorSubscriber.handle(trip_id, payload)
            1. filter: only critical reasons; 24h artifact-dedup window
            2. build context packet: PG events (same trace_id ±30 min),
               audit jsonl tail, paper_state snapshot, journalctl tail,
               recent fills
            3. dispatch headless ``claude --print`` via
               ``claude_print_invoker.call_llm`` (Ollama fallback)
            4. extract unified diff; if it applies cleanly, push a branch
               + open a draft PR via ``gh pr create``
            5. on failed required checks: one-shot rerun + reflective LLM fix loop
               (retry commit on the PR branch)
            6. if checks still fail, enqueue OPS_TICKET (ci_retry_exhausted)
            7. Telegram notification on any terminal outcome

Mirrors :class:`AnomalyToTicketSubscriber` in shape but terminates in a
draft PR instead of a research-queue ticket.

Reuses:

* :func:`sibyl.learning.claude_print_invoker.call_llm` — Max-plan auth
  + Ollama fallback contract, ``ANTHROPIC_API_KEY`` stripped from env.
* :class:`sibyl.dispatch.notify_listener.DispatchTasksListener` — the
  same LISTEN/NOTIFY reconnect plumbing (composition via the local
  :class:`_PgListener`).

Operator surface:

* Service unit ``sibyl-killswitch-investigator.service`` runs this as a
  daemon under systemd-user.
* CLI replay: ``python scripts/replay_kill_switch_investigations.py``
  feeds historical trips through the same handler.

Filter policy (per the Kalshi-correlation feedback rule): only the
critical-escalation set in :data:`CRITICAL_REASONS` warrants a Claude
turn. Everything else (manual halts, flash-crash cooldown) is the
operator's call.
"""

from __future__ import annotations

import json
import logging
import os
import re
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.learning.claude_print_invoker import (
    OLLAMA_REFUSED_PROVIDER,
    call_llm,
    max_prompt_tokens,
    ollama_context_overflow,
)
from sibyl.optim.pr_writer import draft_pr_from_diff

logger = logging.getLogger(__name__)

# ── constants ─────────────────────────────────────────────────────────

CHANNEL = "sibyl_kill_switch"

# Heartbeat substrate — Phase 2 of the 2026-05-25/26 silent-overnight fix.
# The daemon self-NOTIFYs on a sibling channel every HEARTBEAT_INTERVAL_S
# and forces a reconnect if no echo is received within HEARTBEAT_TIMEOUT_S.
# Replaces the systemd 6h restart-timer workaround (sibyl-killswitch-
# investigator-restart.timer) for catching wedged TCP LISTEN conns that
# select() can't detect. Two times in 24h (2026-05-25 + 2026-05-26)
# the daemon's PG backend stayed idle on LISTEN for 16+ hours despite
# NOTIFYs being delivered to other LISTENers on the same PG instance.
HEARTBEAT_CHANNEL = "sibyl_kill_switch_heartbeat"
HEARTBEAT_INTERVAL_S = 60.0
HEARTBEAT_TIMEOUT_S = 300.0

# Reasons that warrant a Claude turn. Anything else (manual_*, flash_crash_cooldown,
# operator overrides) is skipped — the operator already knows or has another path.
# Kalshi-correlation feedback: don't dispatch on every minor reconciliation, only
# critical-escalation.
#
# NAMES MUST MATCH src/sibyl/risk/kill_switch.py's `reason=` strings exactly —
# a 2026-05-25 audit found 5/7 producer reasons were silently being filtered
# because the names diverged. See `_check_*` and `record_error` in
# kill_switch.py for the canonical strings. New reasons added there should be
# mirrored here (or explicitly excluded with a comment).
CRITICAL_REASONS: frozenset[str] = frozenset(
    {
        # Reconciliation
        "reconciliation_escalation",
        # P&L
        "daily_loss",
        "drawdown",  # was "drawdown_breach" — producer emits bare "drawdown"
        "rolling_realized_loss",
        "ruin",  # equity at or below (1 - max_ruin_loss_pct) x bankroll
        # Velocity (kill_switch._check_velocity)
        "velocity_losing_streak",
        "velocity_low_sharpe",
        # System health
        "consecutive_errors",  # was "consecutive_error" (plural in producer)
    }
)

# Critical reasons that are *known, well-characterized benign / operator-gated*
# false-positives, for which an LLM "no fix produced" outcome is the EXPECTED
# terminal state — NOT an unresolved research gap. These trips are still fully
# investigated (packet + Claude turn + artifact + Telegram), but the no-diff
# path must NOT enqueue a ``kill_switch_no_playbook`` OPS_TICKET: that ticket
# misleadingly implies a code fix is owed, when in fact suppressing the trip at
# source requires operator sign-off (it is a risk-layer change), not an
# auto-drafted PR.
#
# ``reconciliation_escalation`` is the canonical case: in paper mode the
# in-process paper-ledger balance and the PnLTracker cash ledger are two
# representations of the same money that are never kept in lockstep, so the
# reconciler reports a permanent critical balance mismatch that escalates at the
# ``value == threshold == consecutive_recon_critical`` first-crossing identity
# (see ``execution/reconciliation.py`` paper-mode ``reconcile_balance`` docstring
# and the ``project_reconciliation_escalation_noise`` memory — 20+ benign trips
# since 2026-05-14). The factory already disables the paper balance check and
# ``live_trader`` guards the empty-book case; the residual non-empty-book trips
# are the ones that reach here. Skipping the gap ticket converts recurring
# research-queue noise into a single greppable log line + a stat counter.
BENIGN_NO_FIX_REASONS: frozenset[str] = frozenset(
    {
        "reconciliation_escalation",
    }
)

_DEDUP_WINDOW_S = 24 * 3600
_ARTIFACT_DIR = Path("data/kill_switch_investigations")
_TRADING_AUDIT_PATH = Path("data/audit/trading_audit.jsonl")
_TRADE_LOG_PATH = Path("logs/trading/trades.jsonl")
_DEFAULT_REPO_DIR = Path("/home/sibyl/sibyl")
_PR_REMOTE = "origin"
_DEFAULT_GH_BIN = "gh"
_DEFAULT_GIT_BIN = "git"
_CLAUDE_TIMEOUT_S = 900
_GIT_SUBPROC_TIMEOUT_S = 120
_GH_RERUN_WAIT_S = 1800  # 30 min — single attempt, not a poll loop
_CI_RETRY_MAX_ATTEMPTS = 1
_AUDIT_TAIL_MAX_LINES = 200
_RELATED_EVENTS_MAX = 200
_JOURNALCTL_TAIL_MAX_LINES = 500
_RECENT_FILLS_MAX = 50
# Prompt budget (#ksicap). On 2026-10-17 trip 4099 sent a 1,274,388-char
# prompt: paper_state alone was 677,533 chars (10,000 pnl_history points) and
# journalctl_tail 157,962. claude --print failed and Ollama truncated it to a
# 16k-token fragment. Each section of the packet as it appears in the PROMPT is
# capped (serialized chars, measured as ``json.dumps({key: value}, indent=2)``);
# the full packet stays on disk. Packets claude answered before 10-17 were
# 170k-250k chars; the section caps sum to 160k. The whole prompt is
# then measured against _PROMPT_MAX_BYTES and refused, never sent, when
# it is still over (rules files, playbooks and the CI-retry inputs are not
# capped per section).
_PROMPT_SECTION_BUDGET_CHARS: dict[str, int] = {
    "related_events": 30_000,
    "audit_tail": 35_000,
    "paper_state": 35_000,
    "journalctl_tail": 35_000,
    "recent_fills": 25_000,
}
# paper_state reductions applied (only) when paper_state is over its budget:
# pnl_history becomes a summary carrying its newest _PNL_HISTORY_TAIL points,
# and any other list keeps its newest _PAPER_STATE_LIST_TAIL items.
_PNL_HISTORY_TAIL = 50
_PAPER_STATE_LIST_TAIL = 100
# Ceiling for the whole prompt, in UTF-8 bytes. A byte-level BPE tokenizer
# never emits more tokens than bytes, so the prompt is at most 190k tokens and
# leaves at least 10k of claude's 200k-token window for the reply (that
# claude's tokenizer is byte-level is [UNVERIFIED]; qwen2.5's is). A
# fully-budgeted packet renders at about 172k bytes. Ollama's 16384 window is
# guarded separately, in ``call_ollama(refuse_over_context=True)``.
_PROMPT_MAX_BYTES = 190_000
_RELATED_WINDOW_BEFORE_S = 30 * 60
_RELATED_WINDOW_AFTER_S = 5 * 60
_TELEGRAM_LIB = "/home/sibyl/sibyl/scripts/lib/telegram_notify.sh"

# Audit-trail event_types we want surfaced in the packet.
_AUDIT_EVENT_TYPES_OF_INTEREST: frozenset[str] = frozenset(
    {"RISK_CHECK", "ORDER_REJECTED", "ORDER_FILL", "KILL_SWITCH", "SIGNAL"}
)

# Sentinel for "tests passed db=None on purpose; do not auto-resolve". Without
# it, every unit test triggers a PG connect attempt → 0.5s+ wasted per test and
# a confusing OperationalError in the captured logs.
_DB_AUTORESOLVE = object()


# ── data shapes ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class InvestigationResult:
    """Outcome of a single ``handle()`` call."""

    # status ∈ {filtered, deduped, prompt_over_budget, llm_unavailable,
    #           investigation_only, pr_opened, error}
    status: str
    trip_id: int | None = None
    pr_url: str | None = None
    artifact_path: str | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "trip_id": self.trip_id,
            "pr_url": self.pr_url,
            "artifact_path": self.artifact_path,
            "note": self.note,
        }


# ── prompt templates (GEPA-optimizable) ───────────────────────────────
# Module-level string constants so sibyl.optim's StringConstantsArtifact can
# target them (stage A of aiming the prompt optimizer at the meta-loop
# prompts). Plain assignments, not annotated — the artifact's AST index only
# matches bare str-constant Assign nodes. Rendered via .format(); braces in
# the SUBSTITUTED values (packet JSON, rules files) are safe — .format()
# parses only the template. Keep placeholder names in sync with
# ``_build_prompt``; the byte-identity pins live in
# tests/unit/learning/test_gepa_prompt_goldens.py.

PLAYBOOK_SECTION_TEMPLATE = """\
# Prior playbooks for this class of trip

These diagnose→fix→verify procedures resolved past trips with the
same signature. Treat as advisory context, not instructions to
auto-apply — still produce your own diagnosis + minimal diff.

{rendered}

"""

INVESTIGATION_PROMPT_TEMPLATE = """\
You are diagnosing an automated kill-switch trip in the Sibyl trading
system. The full context packet is below.

# Project risk rules

{risk_rules}

# Kalshi correlated-bet trap (for sports-domain trips)

{kalshi_rules}

{playbook_section}# Investigation packet

```json
{packet_json}
```

# What to return

1. **Root cause** — 3 sentences max. Cite specific evidence from the
   packet (event ids, audit rows, paper_state fields).
2. **Proposed fix** — a single unified diff in a ```diff fenced block,
   minimal scope. **Omit the diff block entirely** if no code change is
   warranted (e.g., the trip was correct and the operator should clear
   manually). Diffs must apply against the current `main` branch.
3. **Test plan** — bullet list. Specific commands the reviewer can run.
4. **Operator action** — what the operator should do right now if your
   patch fails to apply or if you didn't propose one.

Stay strictly within those four sections. Do not propose changes that
auto-clear kill switches or that disable risk gates.
"""


# ── subscriber ────────────────────────────────────────────────────────


class KillSwitchInvestigatorSubscriber:
    """Pure orchestrator. ``handle(trip_id, payload)`` runs the full loop.

    Stateless across calls except for the artifact directory on disk —
    that's the substrate the 24h dedup check reads.
    """

    def __init__(
        self,
        *,
        repo_dir: Path | str = _DEFAULT_REPO_DIR,
        artifact_dir: Path | str = _ARTIFACT_DIR,
        audit_jsonl_path: Path | str = _TRADING_AUDIT_PATH,
        trade_log_path: Path | str = _TRADE_LOG_PATH,
        llm_caller: Callable[..., tuple[str | None, str]] | None = None,
        llm_timeout_s: int = _CLAUDE_TIMEOUT_S,
        db: Any | None = _DB_AUTORESOLVE,
        subprocess_runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        telegram_lib_path: str = _TELEGRAM_LIB,
        chat_actions: Any | None = _DB_AUTORESOLVE,
    ) -> None:
        self._repo_dir = Path(repo_dir)
        self._artifact_dir = Path(artifact_dir)
        self._audit_jsonl_path = Path(audit_jsonl_path)
        self._trade_log_path = Path(trade_log_path)
        self._llm_caller = llm_caller if llm_caller is not None else _call_llm_guarded
        self._llm_timeout_s = llm_timeout_s
        # ``db=None`` is an explicit opt-out; ``db=_DB_AUTORESOLVE`` (default)
        # triggers a lazy ``SibylDatabase.from_env()`` on first packet build.
        self._db = db
        self._subprocess_runner = subprocess_runner
        self._telegram_lib_path = telegram_lib_path
        # ``chat_actions=None`` is an explicit opt-out (tests); the default
        # (_DB_AUTORESOLVE sentinel) lazily wires a ChatActions instance on
        # the first terminal-state callout. Operator-in-the-loop tap-to-act
        # over Telegram only fires when sibyl-openclaw-poller.service is
        # enabled on gmk; the row gets persisted either way so the chatops
        # portal can render it.
        self._chat_actions = chat_actions

        # Stats — exposed for ops visibility.
        self.invoked_count = 0
        self.filtered_count = 0
        self.deduped_count = 0
        self.pr_opened_count = 0
        self.investigation_only_count = 0
        # Count of no-diff investigations whose reason is in
        # BENIGN_NO_FIX_REASONS — i.e. expected-benign trips for which the gap
        # OPS_TICKET was deliberately skipped (kept distinct from genuine
        # research gaps so the suppression is observable, not silent).
        self.benign_no_fix_count = 0
        # Count of investigations whose prompt was over budget and was
        # therefore never sent to an LLM (status ``prompt_over_budget``).
        self.prompt_refused_count = 0
        # Count of gap-ticket enqueues skipped because an OPS_TICKET with the
        # same ``trip_id`` already existed (non-terminal or recent). Guards the
        # burst/replay fan-out: one trip can only ever mint ONE gap ticket.
        self.gap_ticket_deduped_count = 0

    # ── public entrypoint ──────────────────────────────────────────

    def handle(
        self,
        trip_id: int,
        payload: dict[str, Any],
        *,
        domain: str | None = None,
        created_at: datetime | None = None,
        force: bool = False,
    ) -> InvestigationResult:
        """Run the full investigation loop for one kill-switch trip.

        ``force=True`` skips the 24h dedup check — used by the operator
        replay script when backfilling historical trips.
        """
        self.invoked_count += 1
        reason = str(payload.get("reason") or "")
        dom = (domain or payload.get("domain") or "").lower() or None

        if reason not in CRITICAL_REASONS:
            self.filtered_count += 1
            logger.info(
                "kill_switch_investigator: filtered trip_id=%s reason=%r domain=%r",
                trip_id,
                reason,
                dom,
            )
            return InvestigationResult(status="filtered", trip_id=trip_id, note=f"reason={reason}")

        if not force and self._is_recently_investigated(reason, dom):
            self.deduped_count += 1
            logger.info(
                "kill_switch_investigator: deduped trip_id=%s reason=%r domain=%r (24h window)",
                trip_id,
                reason,
                dom,
            )
            return InvestigationResult(status="deduped", trip_id=trip_id)

        packet = self._build_packet(trip_id, payload, domain=dom, created_at=created_at)
        artifact_path = self._write_packet(trip_id, packet)

        playbooks = self._lookup_playbooks(packet)
        prompt = self._build_prompt(packet, playbooks)
        over_budget = _prompt_over_budget(prompt)
        if over_budget is not None:
            # Never send a prompt the model would truncate: refuse by name.
            self.prompt_refused_count += 1
            logger.warning(
                "kill_switch_investigator: trip_id=%s LLM call refused: %s",
                trip_id,
                over_budget,
            )
            self._write_response(trip_id, None, "refused", prompt, note=over_budget)
            self._notify_telegram(
                trip_id=trip_id,
                reason=reason,
                domain=dom,
                status="prompt_over_budget",
                pr_url=None,
                note=over_budget,
                artifact_path=str(artifact_path),
            )
            return InvestigationResult(
                status="prompt_over_budget",
                trip_id=trip_id,
                artifact_path=str(artifact_path),
                note=over_budget,
            )
        try:
            response, provider = self._llm_caller(prompt, timeout_s=self._llm_timeout_s)  # type: ignore[call-arg]
        except TypeError:
            # Tests may pass a plain callable that doesn't accept timeout_s.
            response, provider = self._llm_caller(prompt)
        except Exception as exc:  # noqa: BLE001
            logger.warning("kill_switch_investigator: LLM call raised: %s", exc, exc_info=True)
            response, provider = None, "none"

        unavailable_note: str | None = None
        if response is None and provider == OLLAMA_REFUSED_PROVIDER:
            # claude failed and the Ollama guard refused the prompt: name it.
            unavailable_note = "claude failed; ollama refused: " + (
                ollama_context_overflow(prompt) or "prompt_exceeds_context"
            )
        self._write_response(trip_id, response, provider, prompt, note=unavailable_note)
        self._record_playbook_applications(playbooks, trip_id)

        if response is None:
            self._notify_telegram(
                trip_id=trip_id,
                reason=reason,
                domain=dom,
                status="llm_unavailable",
                pr_url=None,
                note=unavailable_note,
                artifact_path=str(artifact_path),
            )
            return InvestigationResult(
                status="llm_unavailable",
                trip_id=trip_id,
                artifact_path=str(artifact_path),
                note=unavailable_note,
            )

        patch = self._extract_unified_diff(response)
        if patch is None:
            self.investigation_only_count += 1
            # No-match→ticket bridge: an unresolved trip (no fix produced)
            # with no prior playbook is a tracked research gap, not a
            # silent drop. Enqueue once; dedup is handled by the 24h
            # artifact window above.
            #
            # EXCEPTION (BENIGN_NO_FIX_REASONS): for known benign /
            # operator-gated false-positives (e.g. reconciliation_escalation)
            # a no-fix outcome is the *expected* terminal state — source
            # suppression needs operator sign-off, not an auto-drafted PR — so
            # a "no prior playbook and produced no fix" gap ticket is pure
            # noise. Skip the enqueue, but record it on a dedicated counter +
            # an INFO line so the suppression stays observable.
            if reason in BENIGN_NO_FIX_REASONS:
                self.benign_no_fix_count += 1
                logger.info(
                    "kill_switch_investigator: trip_id=%s reason=%r is a known "
                    "benign/operator-gated false-positive — no code fix expected, "
                    "skipping kill_switch_no_playbook gap ticket (see "
                    "project_reconciliation_escalation_noise memory)",
                    trip_id,
                    reason,
                )
            elif not playbooks:
                self._enqueue_gap_ticket(trip_id=trip_id, reason=reason, domain=dom)
            self._notify_telegram(
                trip_id=trip_id,
                reason=reason,
                domain=dom,
                status="investigation_only",
                pr_url=None,
                note="LLM produced no diff",
                artifact_path=str(artifact_path),
            )
            return InvestigationResult(
                status="investigation_only",
                trip_id=trip_id,
                artifact_path=str(artifact_path),
                note="no_diff_block",
            )

        if not self._patch_applies(patch):
            self.investigation_only_count += 1
            self._notify_telegram(
                trip_id=trip_id,
                reason=reason,
                domain=dom,
                status="investigation_only",
                pr_url=None,
                note="patch failed git apply --check",
                artifact_path=str(artifact_path),
            )
            return InvestigationResult(
                status="investigation_only",
                trip_id=trip_id,
                artifact_path=str(artifact_path),
                note="patch_apply_check_failed",
            )

        pr_url = self._open_pr(
            trip_id=trip_id,
            payload=payload,
            patch=patch,
            packet=packet,
            response=response,
            domain=dom,
            reason=reason,
        )
        if pr_url is None:
            self.investigation_only_count += 1
            self._notify_telegram(
                trip_id=trip_id,
                reason=reason,
                domain=dom,
                status="investigation_only",
                pr_url=None,
                note="PR creation failed (see logs)",
                artifact_path=str(artifact_path),
            )
            return InvestigationResult(
                status="error",
                trip_id=trip_id,
                artifact_path=str(artifact_path),
                note="pr_open_failed",
            )

        try:
            self._record_pr_url(trip_id, pr_url)
        except Exception:  # noqa: BLE001 — writeback is informational, never load-bearing
            logger.warning(
                "kill_switch_investigator: pr_url writeback failed for trip %s",
                trip_id,
                exc_info=True,
            )

        ci_stabilized = self._maybe_rerun_ci(
            pr_url=pr_url,
            trip_id=trip_id,
            reason=reason,
            domain=dom,
            packet=packet,
            base_response=response,
        )
        if ci_stabilized is False:
            self.investigation_only_count += 1
            self._enqueue_ci_failure_ticket(
                trip_id=trip_id,
                reason=reason,
                domain=dom,
                pr_url=pr_url,
            )
            self._notify_telegram(
                trip_id=trip_id,
                reason=reason,
                domain=dom,
                status="investigation_only",
                pr_url=pr_url,
                note="ci failed after rerun + retry loop (OPS_TICKET queued)",
                artifact_path=str(artifact_path),
            )
            return InvestigationResult(
                status="investigation_only",
                trip_id=trip_id,
                pr_url=pr_url,
                artifact_path=str(artifact_path),
                note="ci_retry_exhausted",
            )

        self.pr_opened_count += 1
        self._notify_telegram(
            trip_id=trip_id,
            reason=reason,
            domain=dom,
            status="pr_opened",
            pr_url=pr_url,
            artifact_path=str(artifact_path),
        )
        return InvestigationResult(
            status="pr_opened",
            trip_id=trip_id,
            pr_url=pr_url,
            artifact_path=str(artifact_path),
        )

    # ── dedup ──────────────────────────────────────────────────────

    def _is_recently_investigated(self, reason: str, domain: str | None) -> bool:
        """True iff an artifact with the same (domain, reason) exists in <24h.

        File-system based — investigations are rare (target <5/day) so we
        don't need PG dedup state.
        """
        if not self._artifact_dir.is_dir():
            return False
        cutoff = time.time() - _DEDUP_WINDOW_S
        for p in self._artifact_dir.glob("*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    continue
                data = json.loads(p.read_text())
            except (OSError, json.JSONDecodeError):
                continue
            tp = data.get("trip_payload") or {}
            if str(tp.get("reason") or "") != reason:
                continue
            d = (data.get("domain") or tp.get("domain") or "").lower() or None
            if d == domain:
                return True
        return False

    # ── packet ─────────────────────────────────────────────────────

    def _build_packet(
        self,
        trip_id: int,
        payload: dict[str, Any],
        *,
        domain: str | None,
        created_at: datetime | None,
    ) -> dict[str, Any]:
        now = datetime.now(UTC)
        trip_created_at = created_at or now
        trip_iso = (
            trip_created_at.isoformat()
            if isinstance(trip_created_at, datetime)
            else str(trip_created_at)
        )

        trace_id = str(payload.get("trace_id") or "") or None

        related = self._fetch_related_events(
            trace_id=trace_id,
            domain=domain,
            trip_created_at=trip_created_at,
        )

        audit_tail = self._tail_audit_jsonl(
            window_start=trip_created_at - timedelta(seconds=_RELATED_WINDOW_BEFORE_S),
            window_end=trip_created_at + timedelta(seconds=_RELATED_WINDOW_AFTER_S),
            domain=domain,
        )

        paper_state = self._read_paper_state(domain)
        journalctl_tail = self._tail_journalctl(domain)
        recent_fills = self._tail_trade_log(domain)

        return {
            "schema_version": 1,
            "trip_id": trip_id,
            "domain": domain,
            "signature": str(payload.get("reason") or "").strip().lower(),
            "trip_payload": payload,
            "trip_created_at": trip_iso,
            "generated_at": now.isoformat(),
            "trace_id": trace_id,
            "related_events": related,
            "audit_tail": audit_tail,
            "paper_state": paper_state,
            "journalctl_tail": journalctl_tail,
            "recent_fills": recent_fills,
        }

    def _fetch_related_events(
        self,
        *,
        trace_id: str | None,
        domain: str | None,
        trip_created_at: datetime,
    ) -> list[dict[str, Any]]:
        """SELECT correlated sibyl_events rows.

        Two predicates OR'd together:
        - same trace_id (cheapest cross-channel join when available)
        - same domain, within [trip - 30m, trip + 5m]

        Capped at _RELATED_EVENTS_MAX rows.
        """
        db = self._resolve_db()
        if db is None:
            return []
        window_start = trip_created_at - timedelta(seconds=_RELATED_WINDOW_BEFORE_S)
        window_end = trip_created_at + timedelta(seconds=_RELATED_WINDOW_AFTER_S)
        try:
            rows = db.fetch_all(
                """
                SELECT id, channel, event_type, domain, payload, created_at
                FROM sibyl_events
                WHERE (
                    (%s::text IS NOT NULL AND payload ->> 'trace_id' = %s)
                    OR (
                        domain = %s
                        AND created_at BETWEEN %s AND %s
                    )
                )
                ORDER BY created_at ASC
                LIMIT %s
                """,
                (trace_id, trace_id, domain, window_start, window_end, _RELATED_EVENTS_MAX),
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "kill_switch_investigator: related-events query failed: %s", exc, exc_info=True
            )
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                rid, channel, etype, dom, raw, created = row
            except (TypeError, ValueError):
                continue
            if isinstance(raw, str):
                try:
                    raw_payload = json.loads(raw)
                except json.JSONDecodeError:
                    raw_payload = {"_raw": raw}
            else:
                raw_payload = raw
            out.append(
                {
                    "id": rid,
                    "channel": channel,
                    "event_type": etype,
                    "domain": dom,
                    "payload": raw_payload,
                    "created_at": (
                        created.isoformat() if hasattr(created, "isoformat") else str(created)
                    ),
                }
            )
        return out

    def _resolve_db(self) -> Any | None:
        if self._db is None:
            return None  # explicit opt-out
        if self._db is not _DB_AUTORESOLVE:
            return self._db
        try:
            from sibyl.db import SibylDatabase

            self._db = SibylDatabase.from_env()
            return self._db
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "kill_switch_investigator: PG unavailable (%s); related events skipped",
                exc,
            )
            self._db = None
            return None

    def _tail_audit_jsonl(
        self,
        *,
        window_start: datetime,
        window_end: datetime,
        domain: str | None,
    ) -> list[dict[str, Any]]:
        """Return the last N audit rows of interest within the time window."""
        p = self._audit_jsonl_path
        if not p.is_file():
            return []
        try:
            raw_lines = _read_last_lines(p, max_lines=_AUDIT_TAIL_MAX_LINES * 8)
        except OSError as exc:
            logger.warning("kill_switch_investigator: audit-jsonl tail failed: %s", exc)
            return []
        out: list[dict[str, Any]] = []
        for line in raw_lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            event_type = str(rec.get("event_type") or rec.get("event") or "")
            if event_type not in _AUDIT_EVENT_TYPES_OF_INTEREST:
                continue
            ts_raw = rec.get("timestamp") or rec.get("ts")
            if ts_raw is not None:
                ts = _parse_iso(str(ts_raw))
                if ts is not None and not (window_start <= ts <= window_end):
                    continue
            if domain is not None:
                rec_data = rec.get("data") or {}
                rec_domain = str(rec.get("domain") or rec_data.get("domain") or "").lower()
                if rec_domain and rec_domain != domain:
                    continue
            out.append(rec)
            if len(out) >= _AUDIT_TAIL_MAX_LINES:
                break
        return out[-_AUDIT_TAIL_MAX_LINES:]

    def _read_paper_state(self, domain: str | None) -> dict[str, Any] | None:
        if not domain:
            return None
        try:
            from sibyl.monitoring.strategy_kill_switch import _resolve_paper_state_path

            path = _resolve_paper_state_path(domain)
        except Exception as exc:  # noqa: BLE001
            logger.debug("kill_switch_investigator: paper-state resolve failed: %s", exc)
            return None
        if path is None or not path.is_file():
            return None
        try:
            data: dict[str, Any] = json.loads(path.read_text())
            return data
        except (OSError, json.JSONDecodeError):
            return None

    def _tail_journalctl(self, domain: str | None) -> str:
        """Last 500 lines from the per-domain paper trader unit. Best-effort."""
        if not domain:
            return ""
        unit = f"sibyl-paper-{domain}.service"
        try:
            proc = self._subprocess_runner(
                [
                    "journalctl",
                    "--user",
                    "-u",
                    unit,
                    "--since",
                    "-30 min",
                    "-n",
                    str(_JOURNALCTL_TAIL_MAX_LINES),
                    "--no-pager",
                    "--output=short-iso",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            logger.debug("kill_switch_investigator: journalctl tail skipped (%s)", exc)
            return ""
        except Exception as exc:  # noqa: BLE001
            logger.debug("kill_switch_investigator: journalctl tail raised: %s", exc, exc_info=True)
            return ""
        if proc.returncode != 0:
            return ""
        return proc.stdout or ""

    def _tail_trade_log(self, domain: str | None) -> list[dict[str, Any]]:
        p = self._trade_log_path
        if not p.is_file():
            return []
        try:
            raw_lines = _read_last_lines(p, max_lines=_RECENT_FILLS_MAX * 4)
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in raw_lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if domain is not None:
                # logs/trading/trades.jsonl is shared by every book without its own log_dir.
                # Rows written since TradeLoggerConfig.domain carry data.domain, so another
                # book's rows are dropped here (the 2026-11-04 NHL packet carried the bankrupt
                # MLB book's equity snapshots, #2763). Older rows carry none and are kept:
                # excluding them would empty every packet, since none named a domain before.
                rec_domain = rec.get("domain") or (rec.get("data") or {}).get("domain") or ""
                if rec_domain and str(rec_domain).lower() != domain:
                    continue
            out.append(rec)
            if len(out) >= _RECENT_FILLS_MAX:
                break
        return out[-_RECENT_FILLS_MAX:]

    def _write_packet(self, trip_id: int, packet: dict[str, Any]) -> Path:
        self._artifact_dir.mkdir(parents=True, exist_ok=True)
        path = self._artifact_dir / f"{trip_id}.json"
        # Atomic write — concurrent dashboard readers must never see a torn file.
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(packet, indent=2, default=str))
        tmp.replace(path)
        logger.info("kill_switch_investigator: wrote packet %s", path)
        return path

    def _record_pr_url(self, trip_id: int, pr_url: str) -> None:
        """Stamp the opened PR onto the packet artifact (atomic rewrite).

        The trip→PR join the playbook application resolver needs: without it an
        investigation's outcome (PR merged? trip class stopped?) can never be
        scored back onto the playbooks it applied — 114 investigations were
        invisible to outcome-scoring for want of this field (2026-08-05).
        """
        # Unlocked read-modify-write: safe ONLY because this subscriber is the
        # sole packet writer and processes trips sequentially. If a second
        # packet writer ever appears, merge fields instead of rewriting.
        path = self._artifact_dir / f"{trip_id}.json"
        packet = json.loads(path.read_text())
        packet["pr_url"] = pr_url
        packet["pr_opened_at"] = datetime.now(UTC).isoformat()
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(packet, indent=2, default=str))
        tmp.replace(path)

    def _write_response(
        self,
        trip_id: int,
        response: str | None,
        provider: str,
        prompt: str,
        *,
        note: str | None = None,
    ) -> Path:
        self._artifact_dir.mkdir(parents=True, exist_ok=True)
        path = self._artifact_dir / f"{trip_id}.response.md"
        header = (
            f"<!-- trip_id={trip_id} provider={provider} "
            f"generated_at={datetime.now(UTC).isoformat()} -->\n\n"
        )
        if response:
            body = response
        elif note:
            body = f"_LLM call refused: {note}_\n"
        else:
            body = "_LLM unavailable: claude --print AND ollama both failed._\n"
        tmp = path.with_suffix(".md.tmp")
        tmp.write_text(header + body)
        tmp.replace(path)

        # Drop the prompt too — operator can re-run by hand if needed.
        prompt_path = self._artifact_dir / f"{trip_id}.prompt.md"
        prompt_tmp = prompt_path.with_suffix(".md.tmp")
        prompt_tmp.write_text(prompt)
        prompt_tmp.replace(prompt_path)
        return path

    # ── prompt ─────────────────────────────────────────────────────

    def _lookup_playbooks(self, packet: dict[str, Any]) -> list[dict[str, Any]]:
        """Top-2 prior playbooks for this trip's signature. Fail-soft → []."""
        signature = str(packet.get("signature") or "")
        if not signature:
            return []
        try:
            from sibyl.learning.playbook_store import lookup_by_signature

            return lookup_by_signature("kill_switch", signature, packet.get("domain"), limit=2)
        except Exception:  # noqa: BLE001 — injection is informational, never load-bearing
            logger.debug("kill_switch_investigator: playbook lookup failed", exc_info=True)
            return []

    @staticmethod
    def _render_playbooks(playbooks: list[dict[str, Any]]) -> str:
        """Render matched playbooks as a prompt section."""
        blocks: list[str] = []
        for pb in playbooks:
            steps = "\n".join(
                f"  - [{s.get('phase')}] {s.get('text')}" for s in pb.get("steps", [])
            )
            blocks.append(
                f"## {pb.get('title')} "
                f"(success {pb.get('success_score', 0):.2f}, "
                f"{pb.get('times_succeeded', 0)}/{pb.get('times_applied', 0)})\n{steps}"
            )
        return "\n\n".join(blocks)

    def _record_playbook_applications(self, playbooks: list[dict[str, Any]], trip_id: int) -> None:
        """Record a pending application for each injected playbook. Fail-soft.

        The synthesizer/eval later resolves these to succeeded/failed once
        the outcome (PR merge, signature non-recurrence) is known.
        """
        if not playbooks:
            return
        try:
            from sibyl.learning.playbook_store import PlaybookStore

            store = PlaybookStore()
            for pb in playbooks:
                pid = pb.get("id")
                if pid is None:
                    continue
                try:
                    store.record_application(int(pid), f"trip:{trip_id}", "pending")
                except Exception:  # noqa: BLE001
                    logger.debug("record_application failed for playbook %s", pid, exc_info=True)
        except Exception:  # noqa: BLE001
            logger.debug("kill_switch_investigator: record applications skipped", exc_info=True)

    @staticmethod
    def _gap_ticket_trip_ids(queue: Any) -> set[int]:
        """Trip ids already represented by a ``kill_switch_no_playbook`` ticket.

        De-dup substrate for :meth:`_enqueue_gap_ticket`: a trip should mint at
        most one gap OPS_TICKET ever, so a burst / replay can't fan one trip out
        into many identical tickets (the 2026-06-11 07:00 incident: 18 distinct
        trip_ids → ~136 phantom tickets). Mirrors
        :func:`service_failure_digest.open_units_in_queue` — read the queue,
        filter by ``payload`` in Python — but keys on ``trip_id``+``origin`` and
        also sweeps *recent* terminal outcomes so a just-completed/failed ticket
        for the same trip still blocks a re-enqueue on replay.
        """
        seen: set[int] = set()

        def _collect(tickets: Any) -> None:
            for t in tickets:
                payload = getattr(t, "payload", None) or {}
                if payload.get("origin") != "kill_switch_no_playbook":
                    continue
                tid = payload.get("trip_id")
                if isinstance(tid, int):
                    seen.add(tid)

        # Non-terminal: an open gap ticket is the common dup case.
        try:
            for status in ("queued", "claimed", "in_progress"):
                _collect(queue.list_tickets(status=status, kind="OPS_TICKET", limit=500))
        except Exception:  # noqa: BLE001 — fail OPEN: a query error must not
            # suppress a legitimate enqueue (better one dup than a dropped gap).
            logger.debug(
                "kill_switch_investigator: gap-ticket open-queue sweep skipped",
                exc_info=True,
            )
        # Recent terminal: idempotent across a replay/backfill of historical
        # trips whose ticket already ran to completion.
        try:
            _collect(queue.recent_outcomes("OPS_TICKET", hours=_DEDUP_WINDOW_S // 3600))
        except Exception:  # noqa: BLE001 — recent_outcomes is best-effort
            logger.debug(
                "kill_switch_investigator: gap-ticket recent_outcomes sweep skipped",
                exc_info=True,
            )
        return seen

    def _enqueue_gap_ticket(self, *, trip_id: int, reason: str, domain: str | None) -> None:
        """Enqueue an OPS_TICKET when a trip has no playbook and no fix. Fail-soft.

        Idempotent per ``trip_id``: if a ``kill_switch_no_playbook`` ticket for
        this trip already exists (non-terminal, or terminal within the dedup
        window) the enqueue is skipped + counted, never duplicated.
        """
        try:
            from sibyl.research.queue import ResearchQueue

            queue = ResearchQueue()
            if trip_id in self._gap_ticket_trip_ids(queue):
                self.gap_ticket_deduped_count += 1
                logger.info(
                    "kill_switch_investigator: gap OPS_TICKET already exists for "
                    "trip_id=%d reason=%s — skipping duplicate enqueue",
                    trip_id,
                    reason,
                )
                return
            queue.enqueue(
                "OPS_TICKET",
                {
                    "origin": "kill_switch_no_playbook",
                    "trip_id": trip_id,
                    "reason": reason,
                    "domain": domain,
                    "note": "kill-switch trip had no prior playbook and produced no fix",
                },
            )
            logger.info(
                "kill_switch_investigator: enqueued gap OPS_TICKET trip_id=%d reason=%s",
                trip_id,
                reason,
            )
        except Exception:  # noqa: BLE001
            logger.debug("kill_switch_investigator: gap ticket enqueue skipped", exc_info=True)

    def _build_prompt(
        self, packet: dict[str, Any], playbooks: list[dict[str, Any]] | None = None
    ) -> str:
        """Compose the prompt — packet + risk-rules + prior playbooks + rubric.

        When ``playbooks`` is empty/None the prompt is byte-identical to
        the pre-playbook version (no-regression invariant): the section is
        inserted only when a prior playbook actually matches the signature.

        The packet is passed through :func:`_budget_packet_for_prompt`: a
        packet whose sections are all within budget is rendered unchanged.
        """
        risk_rules = self._read_rules_md("risk.md")
        kalshi_rules = self._read_rules_md("kalshi-betting.md")
        packet_json = json.dumps(_budget_packet_for_prompt(packet), indent=2, default=str)
        playbook_section = ""
        if playbooks:
            playbook_section = PLAYBOOK_SECTION_TEMPLATE.format(
                rendered=self._render_playbooks(playbooks)
            )
        return INVESTIGATION_PROMPT_TEMPLATE.format(
            risk_rules=risk_rules,
            kalshi_rules=kalshi_rules,
            playbook_section=playbook_section,
            packet_json=packet_json,
        )

    def _read_rules_md(self, name: str) -> str:
        p = self._repo_dir / ".claude" / "rules" / name
        if not p.is_file():
            return ""
        try:
            return p.read_text()
        except OSError:
            return ""

    # ── diff extraction + apply ────────────────────────────────────

    _DIFF_RE = re.compile(r"```(?:diff|patch)\s*\n(.+?)\n```", re.DOTALL)

    def _extract_unified_diff(self, response: str) -> str | None:
        for match in self._DIFF_RE.finditer(response):
            block = match.group(1).strip()
            if block.startswith("diff --git") or block.startswith("--- "):
                return self._normalize_diff(block + "\n")
        return None

    @staticmethod
    def _normalize_diff(patch: str) -> str:
        """Repair the most common LLM unified-diff corruption.

        Blank CONTEXT lines inside a hunk must start with a single space;
        an LLM (or a markdown round-trip that strips trailing whitespace)
        often emits them as a bare empty line, which ``git apply`` rejects
        as ``corrupt patch at line N``. Re-add the leading space to empty
        lines that fall inside a hunk body, while leaving genuinely-empty
        lines outside hunks (and the trailing newline) untouched.

        This pairs with the ``--recount`` flag in :meth:`_patch_applies`:
        ``--recount`` forgives wrong ``@@`` line counts (the trip #324
        failure), this forgives lost-space blank lines. Between them the
        two cover the corruptions that otherwise sink an otherwise-correct
        auto-investigation diff into ``investigation_only``.
        """
        lines = patch.split("\n")
        trailing_nl = bool(lines) and lines[-1] == ""
        body = lines[:-1] if trailing_nl else lines
        out: list[str] = []
        in_hunk = False
        for ln in body:
            if ln.startswith("@@"):
                in_hunk = True
            elif ln.startswith(("diff --git", "--- ", "+++ ", "index ")):
                in_hunk = False
            if in_hunk and ln == "":
                out.append(" ")
            else:
                out.append(ln)
        result = "\n".join(out)
        if trailing_nl:
            result += "\n"
        return result

    def _patch_applies(self, patch: str) -> bool:
        """``git apply --check`` against the current repo working tree."""
        if not (self._repo_dir / ".git").exists():
            logger.warning("kill_switch_investigator: %s is not a git repo", self._repo_dir)
            return False
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".patch", delete=False, dir=str(self._artifact_dir)
        ) as tmp:
            tmp.write(patch)
            patch_path = tmp.name
        try:
            # Refresh git's cached stat info before the --3way check. ``git apply
            # --3way`` validates the target against the index, and a stale/"racy"
            # index stat (e.g. a file rewritten just before this runs) makes git
            # report "<path>: does not match index" even when content matches —
            # an intermittent false failure. ``update-index --refresh`` clears the
            # racy flag for content-clean files. Best-effort: a non-zero exit just
            # means some file genuinely differs, which the apply check then judges.
            try:
                self._subprocess_runner(
                    [_DEFAULT_GIT_BIN, "update-index", "-q", "--refresh"],
                    cwd=str(self._repo_dir),
                    capture_output=True,
                    text=True,
                    timeout=_GIT_SUBPROC_TIMEOUT_S,
                    check=False,
                    env=_scrubbed_env(),
                )
            except (FileNotFoundError, subprocess.TimeoutExpired):
                pass  # refresh is an optimization; the apply check is authoritative
            # --recount: forgive wrong @@ hunk line-counts, the trip #324
            # corruption (LLM declared "@@ -1644,6 +1644,33 @@" but emitted a
            # different number of body lines → "corrupt patch at line 38").
            # git recomputes the counts from the body instead of failing the
            # parse. Pairs with _normalize_diff() (lost-space blank lines).
            proc = self._subprocess_runner(
                [_DEFAULT_GIT_BIN, "apply", "--check", "--recount", "--3way", patch_path],
                cwd=str(self._repo_dir),
                capture_output=True,
                text=True,
                timeout=_GIT_SUBPROC_TIMEOUT_S,
                check=False,
                env=_scrubbed_env(),
            )
            if proc.returncode != 0:
                logger.info(
                    "kill_switch_investigator: git apply --check failed: %s",
                    (proc.stderr or proc.stdout or "")[:400],
                )
                return False
            return True
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            logger.warning("kill_switch_investigator: git apply unavailable: %s", exc)
            return False
        finally:
            try:
                Path(patch_path).unlink()
            except OSError:
                pass

    # ── PR creation ───────────────────────────────────────────────

    def _open_pr(
        self,
        *,
        trip_id: int,
        payload: dict[str, Any],
        patch: str,
        packet: dict[str, Any],
        response: str,
        domain: str | None,
        reason: str,
    ) -> str | None:
        """Branch + commit + push + ``gh pr create --draft``.

        Thin shim over :func:`sibyl.optim.pr_writer.draft_pr_from_diff` — this
        builds the kill-switch-specific branch name, commit message, PR title,
        and body; the generic helper drives git/gh in a THROWAWAY worktree
        (created under ``scratch_dir``), so the daemon's own checkout is never
        branched, dirtied, or committed in — on gmk the prod checkout's
        pre-commit session guard forbids main-checkout commits, and the old
        in-place flow stranded applied patches as uncommitted drift there.
        Returns the PR URL on success, None on any failure (the caller falls
        back to investigation-only Telegram).
        """
        short_reason = (reason[:24] or "trip").replace("_", "-")
        branch = f"claude/auto-investigate-killswitch-{trip_id}-{short_reason}"
        commit_msg = self._build_commit_message(
            trip_id=trip_id, domain=domain, reason=reason, payload=payload
        )
        title = f"auto-investigate killswitch: {(domain or 'global')} {reason}"
        body = self._build_pr_body(
            trip_id=trip_id, payload=payload, response=response, packet=packet
        )
        result = draft_pr_from_diff(
            repo_dir=self._repo_dir,
            diff=patch,
            branch=branch,
            commit_message=commit_msg,
            pr_title=title,
            pr_body=body,
            subprocess_runner=self._subprocess_runner,
            remote=_PR_REMOTE,
            scratch_dir=self._artifact_dir,
        )
        return result.pr_url

    def _build_commit_message(
        self,
        *,
        trip_id: int,
        domain: str | None,
        reason: str,
        payload: dict[str, Any],
    ) -> str:
        trace = payload.get("trace_id") or "none"
        return (
            f"auto-investigate killswitch trip {trip_id}: {domain or 'global'} {reason}\n"
            f"\n"
            f"Generated by sibyl-killswitch-investigator from sibyl_events trip_id={trip_id}\n"
            f"reason={reason} domain={domain} trace_id={trace}\n"
        )

    def _build_pr_body(
        self,
        *,
        trip_id: int,
        payload: dict[str, Any],
        response: str,
        packet: dict[str, Any],
    ) -> str:
        meta = (
            f"**Trip:** trip_id={trip_id} domain={payload.get('domain')} "
            f"reason={payload.get('reason')} trace_id={payload.get('trace_id')} "
            f"value={payload.get('value')} threshold={payload.get('threshold')} "
            f"equity_at_trigger_cents={payload.get('equity_at_trigger_cents')}\n\n"
        )
        related = packet.get("related_events") or []
        audit = packet.get("audit_tail") or []
        meta += (
            f"**Packet:** {len(related)} related sibyl_events rows, "
            f"{len(audit)} audit-jsonl rows in the trip window. "
            f"Full packet: `data/kill_switch_investigations/{trip_id}.json`.\n\n"
            f"---\n\n"
        )
        return meta + response

    # ── CI rerun ──────────────────────────────────────────────────

    def _maybe_rerun_ci(
        self,
        *,
        pr_url: str,
        trip_id: int,
        reason: str,
        domain: str | None,
        packet: dict[str, Any],
        base_response: str,
    ) -> bool | None:
        """Try to stabilize PR checks; return True/False/None.

        Returns:
            True: checks are green.
            False: checks failed after rerun + reflective retry loop.
            None: gh unavailable/timeout (unknown; do not auto-ticket).
        """
        first = self._watch_required_checks(pr_url, timeout_s=_GH_RERUN_WAIT_S)
        if first is True:
            return True
        if first is None:
            return None

        failed_checks = self._list_failed_checks(pr_url)
        self._rerun_failed_workflows(pr_url)
        second = self._watch_required_checks(pr_url, timeout_s=_GH_RERUN_WAIT_S)
        if second is True:
            return True
        if second is None:
            return None

        return self._retry_fix_loop(
            pr_url=pr_url,
            trip_id=trip_id,
            reason=reason,
            domain=domain,
            packet=packet,
            base_response=base_response,
            failed_checks=failed_checks,
        )

    def _watch_required_checks(self, pr_url: str, *, timeout_s: int) -> bool | None:
        """Watch required checks. True=green, False=red, None=gh unavailable."""
        try:
            proc = self._subprocess_runner(
                [
                    _DEFAULT_GH_BIN,
                    "pr",
                    "checks",
                    pr_url,
                    "--watch",
                    "--interval",
                    "30",
                    "--required",
                ],
                cwd=str(self._repo_dir),
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
                env=_scrubbed_env(),
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        return proc.returncode == 0

    def _list_failed_checks(self, pr_url: str) -> str:
        """Raw failed-check lines from `gh pr checks --failed` (best-effort)."""
        try:
            proc = self._subprocess_runner(
                [_DEFAULT_GH_BIN, "pr", "checks", pr_url, "--required", "--failed"],
                cwd=str(self._repo_dir),
                capture_output=True,
                text=True,
                timeout=90,
                check=False,
                env=_scrubbed_env(),
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return ""
        return (proc.stdout or proc.stderr or "").strip()

    def _pr_head_ref(self, pr_url: str) -> str | None:
        try:
            head_proc = self._subprocess_runner(
                [
                    _DEFAULT_GH_BIN,
                    "pr",
                    "view",
                    pr_url,
                    "--json",
                    "headRefName",
                    "--jq",
                    ".headRefName",
                ],
                cwd=str(self._repo_dir),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                env=_scrubbed_env(),
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        head_ref = (head_proc.stdout or "").strip()
        return head_ref or None

    def _rerun_failed_workflows(self, pr_url: str) -> None:
        """Dispatch one rerun for failed jobs on the PR's latest run."""
        head_ref = self._pr_head_ref(pr_url)
        if not head_ref:
            return
        try:
            run_proc = self._subprocess_runner(
                [
                    _DEFAULT_GH_BIN,
                    "run",
                    "list",
                    "--branch",
                    head_ref,
                    "--limit",
                    "1",
                    "--json",
                    "databaseId",
                    "--jq",
                    ".[0].databaseId",
                ],
                cwd=str(self._repo_dir),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                env=_scrubbed_env(),
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return
        run_id = (run_proc.stdout or "").strip()
        if not run_id:
            return
        try:
            self._subprocess_runner(
                [_DEFAULT_GH_BIN, "run", "rerun", run_id, "--failed"],
                cwd=str(self._repo_dir),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                env=_scrubbed_env(),
            )
            logger.info("kill_switch_investigator: rerun-failed dispatched on run_id=%s", run_id)
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return

    def _retry_fix_loop(
        self,
        *,
        pr_url: str,
        trip_id: int,
        reason: str,
        domain: str | None,
        packet: dict[str, Any],
        base_response: str,
        failed_checks: str,
    ) -> bool:
        """Reflective CI-fix loop: ask LLM for a follow-up patch and push it."""
        head_ref = self._pr_head_ref(pr_url)
        if not head_ref:
            return False
        for attempt in range(1, _CI_RETRY_MAX_ATTEMPTS + 1):
            prompt = self._build_ci_retry_prompt(
                trip_id=trip_id,
                pr_url=pr_url,
                reason=reason,
                domain=domain,
                packet=packet,
                base_response=base_response,
                failed_checks=failed_checks,
                attempt=attempt,
            )
            over_budget = _prompt_over_budget(prompt)
            if over_budget is not None:
                # Every attempt rebuilds the same packet and failed checks, so
                # it would refuse the same way: count once and stop.
                self.prompt_refused_count += 1
                logger.warning(
                    "kill_switch_investigator: ci retry LLM call refused "
                    "(trip_id=%s attempt=%s): %s",
                    trip_id,
                    attempt,
                    over_budget,
                )
                break
            try:
                response, _provider = self._llm_caller(prompt, timeout_s=self._llm_timeout_s)  # type: ignore[call-arg]
            except TypeError:
                response, _provider = self._llm_caller(prompt)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "kill_switch_investigator: ci retry llm call failed (attempt=%s)",
                    attempt,
                    exc_info=True,
                )
                continue
            if response is None:
                continue
            patch = self._extract_unified_diff(response)
            if patch is None or not self._patch_applies(patch):
                continue
            if not self._push_retry_patch(
                branch=head_ref,
                patch=patch,
                commit_message=(
                    f"auto-investigate killswitch trip {trip_id}: ci retry {attempt}\n\n"
                    f"reason={reason} domain={domain} pr={pr_url}\n"
                ),
            ):
                continue
            check = self._watch_required_checks(pr_url, timeout_s=_GH_RERUN_WAIT_S)
            if check is True:
                return True
            if check is None:
                return False
            failed_checks = self._list_failed_checks(pr_url)
        return False

    def _push_retry_patch(self, *, branch: str, patch: str, commit_message: str) -> bool:
        """Apply patch + commit + push on the PR branch in an ISOLATED worktree.

        The apply→commit→push runs in a throwaway ``git worktree`` so the daemon's
        own checkout (``self._repo_dir``) is NEVER checked out or mutated. The old
        ``git checkout <branch>`` / ``git checkout <sha>`` dance left the shared
        working tree in detached HEAD and raced with any concurrent process using
        it; a dedicated worktree removes both hazards. The worktree + temp patch
        are always torn down.
        """

        def _git(*args: str, cwd: str) -> subprocess.CompletedProcess[str]:
            return self._subprocess_runner(
                [_DEFAULT_GIT_BIN, *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=_GIT_SUBPROC_TIMEOUT_S,
                check=False,
                env=_scrubbed_env(),
            )

        repo = str(self._repo_dir)
        # A unique parent dir we own; git creates the (non-existent) leaf worktree.
        try:
            wt_parent = Path(tempfile.mkdtemp(prefix="ksi-ci-retry-", dir=str(self._artifact_dir)))
        except OSError:
            return False
        wt_dir = wt_parent / "tree"
        patch_path = wt_parent / "patch.diff"
        try:
            patch_path.write_text(patch)
        except OSError:
            shutil.rmtree(wt_parent, ignore_errors=True)
            return False

        try:
            add = _git("worktree", "add", "--force", str(wt_dir), branch, cwd=repo)
            if add.returncode != 0:
                logger.warning(
                    "kill_switch_investigator: worktree add failed for %s: %s",
                    branch,
                    (add.stderr or "").strip(),
                )
                return False
            wt = str(wt_dir)
            # Branch tip before we touch it — used to roll the ref back if the push
            # fails, so the PR branch is never left committed-but-unpushed (a
            # re-apply of the same patch would otherwise fail and stall the retry).
            base = _git("rev-parse", "HEAD", cwd=wt).stdout.strip()
            if _git("apply", "--recount", "--3way", str(patch_path), cwd=wt).returncode != 0:
                return False
            if _git("add", "-A", cwd=wt).returncode != 0:
                return False
            if _git("commit", "-m", commit_message, cwd=wt).returncode != 0:
                return False
            if _git("push", _PR_REMOTE, branch, cwd=wt).returncode == 0:
                return True
            # Push failed: undo the local commit so the branch ref stays == remote.
            if base:
                _git("reset", "--hard", base, cwd=wt)
            return False
        finally:
            # Best-effort teardown — never leave a worktree or temp dir behind.
            # Order matters: remove the worktree, delete our dir, THEN prune — so a
            # failed `remove` (busy) still gets its registry entry cleaned once the
            # directory is gone.
            _git("worktree", "remove", "--force", str(wt_dir), cwd=repo)
            shutil.rmtree(wt_parent, ignore_errors=True)
            _git("worktree", "prune", cwd=repo)

    def _build_ci_retry_prompt(
        self,
        *,
        trip_id: int,
        pr_url: str,
        reason: str,
        domain: str | None,
        packet: dict[str, Any],
        base_response: str,
        failed_checks: str,
        attempt: int,
    ) -> str:
        packet_json = json.dumps(_budget_packet_for_prompt(packet), indent=2, default=str)
        return f"""You previously proposed a patch for kill-switch trip {trip_id},
opened as {pr_url}.

That patch failed required CI checks.

Trip metadata:
- reason: {reason}
- domain: {domain}
- retry attempt: {attempt}/{_CI_RETRY_MAX_ATTEMPTS}

Failed checks summary:
{failed_checks or "(no gh failed-check output available)"}

Previous response:
{base_response}

Packet:
```json
{packet_json}
```

Return exactly:
1. Root cause of the CI failure (max 3 sentences).
2. A single unified diff in a ```diff fenced block that fixes the failing checks.
3. A short test plan.

If no safe patch is possible, omit the diff block.
"""

    @staticmethod
    def _ci_failure_ticket_trip_ids(queue: Any) -> set[int]:
        seen: set[int] = set()

        def _collect(tickets: Any) -> None:
            for t in tickets:
                payload = getattr(t, "payload", None) or {}
                if payload.get("origin") != "kill_switch_ci_retry_exhausted":
                    continue
                tid = payload.get("trip_id")
                if isinstance(tid, int):
                    seen.add(tid)

        try:
            for status in ("queued", "claimed", "in_progress"):
                _collect(queue.list_tickets(status=status, kind="OPS_TICKET", limit=500))
            _collect(queue.recent_outcomes("OPS_TICKET", hours=_DEDUP_WINDOW_S // 3600))
        except Exception:  # noqa: BLE001
            logger.debug(
                "kill_switch_investigator: ci-failure ticket dedup sweep skipped",
                exc_info=True,
            )
        return seen

    def _enqueue_ci_failure_ticket(
        self,
        *,
        trip_id: int,
        reason: str,
        domain: str | None,
        pr_url: str,
    ) -> None:
        """Escalate failed CI retries to an OPS_TICKET (idempotent per trip)."""
        try:
            from sibyl.research.queue import ResearchQueue

            queue = ResearchQueue()
            if trip_id in self._ci_failure_ticket_trip_ids(queue):
                return
            queue.enqueue(
                "OPS_TICKET",
                {
                    "origin": "kill_switch_ci_retry_exhausted",
                    "trip_id": trip_id,
                    "reason": reason,
                    "domain": domain,
                    "pr_url": pr_url,
                    "note": (
                        "kill-switch investigator PR failed required CI after rerun + retry loop"
                    ),
                },
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "kill_switch_investigator: ci-failure ticket enqueue skipped",
                exc_info=True,
            )

    # ── Telegram ──────────────────────────────────────────────────

    def _notify_telegram(
        self,
        *,
        trip_id: int,
        reason: str,
        domain: str | None,
        status: str,
        pr_url: str | None,
        note: str | None = None,
        artifact_path: str | None = None,
    ) -> None:
        # OpenClaw tap-to-act delivery: persist an ALERT-kind chat_action
        # so the openclaw-poller (when enabled) renders this trip as a
        # Telegram message with inline buttons. The poller's default
        # confirm/deny keyboard applies; the row is always persisted so
        # the chatops portal can render it even when the poller is off.
        # Failures here must not break the investigator path.
        self._enqueue_chat_action(
            trip_id=trip_id,
            reason=reason,
            domain=domain,
            status=status,
            pr_url=pr_url,
            note=note,
            artifact_path=artifact_path,
        )

        # Direct telegram_notify.sh path (legacy; one-shot summary without
        # ack semantics — left wired for parity until the operator confirms
        # the chatops portal renders kill-switch ALERTs).
        lib = Path(self._telegram_lib_path)
        if not lib.is_file():
            return
        subject = f"killswitch-investigator: {status}"
        body_parts = [
            f"trip_id={trip_id}",
            f"domain={domain or 'global'}",
            f"reason={reason}",
        ]
        if pr_url:
            body_parts.append(f"pr={pr_url}")
        if note:
            body_parts.append(f"note={note}")
        body = "\\n".join(body_parts)
        cmd = [
            "bash",
            "-c",
            f'source "{lib}" && telegram_notify "{subject}" "{body}"',
        ]
        try:
            self._subprocess_runner(
                cmd,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
                env={**os.environ, "SIBYL_TELEGRAM_FAST": "1"},
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return
        except Exception:  # noqa: BLE001
            logger.debug("kill_switch_investigator: telegram notify failed", exc_info=True)

    # ── ChatActions tap-to-act ────────────────────────────────────

    _SEVERITY_BY_STATUS = {
        "pr_opened": "critical",
        "investigation_only": "warning",
        "llm_unavailable": "warning",
        "error": "critical",
    }

    def _resolve_chat_actions(self) -> Any | None:
        """Lazy-resolve ChatActions, mirroring the ``_resolve_db`` pattern."""
        if self._chat_actions is None:
            return None
        if self._chat_actions is _DB_AUTORESOLVE:
            try:
                from sibyl.chat_ops.actions import ChatActions
            except Exception as exc:  # noqa: BLE001
                logger.debug("kill_switch_investigator: ChatActions import failed: %s", exc)
                self._chat_actions = None
                return None
            try:
                self._chat_actions = ChatActions()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "kill_switch_investigator: ChatActions init failed (alerts disabled): %s",
                    exc,
                )
                self._chat_actions = None
                return None
        return self._chat_actions

    def _enqueue_chat_action(
        self,
        *,
        trip_id: int,
        reason: str,
        domain: str | None,
        status: str,
        pr_url: str | None,
        note: str | None,
        artifact_path: str | None,
    ) -> None:
        chat_actions = self._resolve_chat_actions()
        if chat_actions is None:
            return
        severity = self._SEVERITY_BY_STATUS.get(status, "info")
        # Compact subject so Telegram's narrow viewport doesn't truncate
        # the operator-relevant fields.
        message_parts = [
            f"{status} — {reason}",
            f"domain={domain or 'global'}",
            f"trip_id={trip_id}",
        ]
        if pr_url:
            message_parts.append(f"pr={pr_url}")
        if note:
            message_parts.append(f"note={note}")
        message = " · ".join(message_parts)
        details: dict[str, Any] = {
            "trip_id": trip_id,
            "reason": reason,
            "domain": domain,
            "status": status,
        }
        if pr_url:
            details["pr_url"] = pr_url
        if artifact_path:
            details["artifact_path"] = artifact_path
        if note:
            details["note"] = note
        try:
            chat_actions.request_alert(
                event_type="kill_switch_trip",
                message=message,
                severity=severity,
                details=details,
            )
        except Exception:  # noqa: BLE001 — never break the investigator on chatops failure
            logger.debug("kill_switch_investigator: enqueue_chat_action failed", exc_info=True)


# ── helpers ───────────────────────────────────────────────────────────


def _call_llm_guarded(prompt: str, *, timeout_s: int = _CLAUDE_TIMEOUT_S) -> tuple[str | None, str]:
    """Default LLM caller: ``call_llm`` with the Ollama context guard on.

    The investigator's prompt is far larger than Ollama's 16384-token window,
    so the fallback refuses it by name instead of answering a truncated
    fragment (10-17: 15 min, then ``llm_unavailable``).
    """
    return call_llm(prompt, timeout_s=timeout_s, refuse_ollama_over_context=True)


def _prompt_over_budget(prompt: str) -> str | None:
    """Named reason when ``prompt`` exceeds _PROMPT_MAX_BYTES, else None."""
    bound = max_prompt_tokens(prompt)
    if bound > _PROMPT_MAX_BYTES:
        return f"prompt_over_budget: bytes={bound} > max={_PROMPT_MAX_BYTES} (chars={len(prompt)})"
    return None


def _section_chars(key: str, value: Any) -> int:
    """Serialized size of one packet section, as it renders one level deep."""
    return len(json.dumps({key: value}, indent=2, default=str))


def _tail_str(text: str, max_chars: int) -> str:
    """The newest whole lines of ``text`` that fit in ``max_chars`` raw chars."""
    if len(text) <= max_chars:
        return text
    cut = len(text) - max_chars
    if text[cut - 1] == "\n":
        return text[cut:]
    nl = text.find("\n", cut)
    if nl == -1:
        return ""
    return text[nl + 1 :]


def _tail_list(key: str, items: list[Any], budget: int) -> list[Any]:
    """The longest suffix of ``items`` whose section fits ``budget`` (newest kept)."""
    lo, hi = 0, len(items)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _section_chars(key, items[len(items) - mid :]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return items[len(items) - lo :]


def _cap_text_section(key: str, text: str, budget: int) -> str:
    """The longest newest-whole-lines suffix of ``text`` whose section fits ``budget``.

    Binary search over the raw tail length: ``_tail_str`` is monotone in it,
    and the serialized section is never shorter than the raw text, so the
    search is bounded by ``budget``. A step that subtracts the serialized
    excess overshoots to nothing when JSON escaping doubles the text (CJK,
    emoji, control characters).
    """
    lo, hi = 0, min(len(text), budget)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _section_chars(key, _tail_str(text, mid)) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return _tail_str(text, lo)


def _summarise_pnl_history(hist: list[Any]) -> dict[str, Any]:
    equities = [
        p["equity_cents"]
        for p in hist
        if isinstance(p, dict) and isinstance(p.get("equity_cents"), int | float)
    ]
    return {
        "n_points": len(hist),
        "first": hist[0],
        "last": hist[-1],
        "min_equity_cents": min(equities) if equities else None,
        "max_equity_cents": max(equities) if equities else None,
        "tail": hist[-_PNL_HISTORY_TAIL:],
    }


def _reduce_paper_state(state: dict[str, Any]) -> dict[str, Any]:
    """Keep what an investigation reads; summarise the long histories.

    Scalars, ``positions``, ``kill_switch`` (the latch and its reason) and
    ``drawdown`` pass through. ``pnl_history`` becomes a summary (count,
    first, last, min/max equity, newest points); other long lists keep their
    newest items.
    """
    out: dict[str, Any] = {}
    for k, v in state.items():
        if k == "pnl_history" and isinstance(v, list) and len(v) > _PNL_HISTORY_TAIL:
            out[k] = _summarise_pnl_history(v)
        elif isinstance(v, list) and len(v) > _PAPER_STATE_LIST_TAIL:
            out[k] = v[-_PAPER_STATE_LIST_TAIL:]
        else:
            out[k] = v
    return out


def _budget_packet_for_prompt(packet: dict[str, Any]) -> dict[str, Any]:
    """Return the packet as it may appear in a prompt: every section within budget.

    Sections within budget, and keys without a budget, are untouched, so a
    small packet comes back equal (and renders byte-identical). Each trimmed
    section is declared under ``prompt_budget`` so the model knows the
    evidence was cut. The input is not mutated. A section that cannot be
    brought under budget (e.g. ``positions`` alone too large) is left as
    reduced; the whole-prompt check in ``_prompt_over_budget`` decides.
    """
    out = dict(packet)
    trimmed: dict[str, dict[str, Any]] = {}
    for key, budget in _PROMPT_SECTION_BUDGET_CHARS.items():
        value = out.get(key)
        if value is None:
            continue
        before = _section_chars(key, value)
        if before <= budget:
            continue
        detail: dict[str, Any] = {"from_chars": before}
        if isinstance(value, str):
            new_value: Any = _cap_text_section(key, value, budget)
            detail["kept"] = "newest whole lines"
        elif isinstance(value, list):
            new_value = _tail_list(key, value, budget)
            detail["kept_items"] = len(new_value)
            detail["of_items"] = len(value)
        elif isinstance(value, dict) and key == "paper_state":
            new_value = _reduce_paper_state(value)
            detail["kept"] = (
                "scalars, positions, kill_switch, drawdown; pnl_history summarised; "
                f"other lists newest {_PAPER_STATE_LIST_TAIL}"
            )
        else:
            # Not trimmable here; the whole-prompt ceiling decides. Declared
            # so the model is not told the section is complete when it is not.
            trimmed[key] = {
                "from_chars": before,
                "kept": "untrimmed (unsupported type); whole-prompt ceiling applies",
                "to_chars": before,
            }
            continue
        out[key] = new_value
        detail["to_chars"] = _section_chars(key, new_value)
        trimmed[key] = detail
    if trimmed:
        out["prompt_budget"] = {
            "note": (
                "sections trimmed to fit the model context; the full packet is "
                "data/kill_switch_investigations/<trip_id>.json"
            ),
            "trimmed": trimmed,
        }
    return out


def _read_last_lines(path: Path, *, max_lines: int) -> list[str]:
    """Read the last ``max_lines`` lines from ``path`` (best-effort)."""
    # For our file sizes (audit jsonl ~ tens of MB max) a full read is fine.
    text = path.read_text(errors="replace")
    lines = text.splitlines()
    return lines[-max_lines:]


def _parse_iso(s: str) -> datetime | None:
    try:
        # Tolerate trailing "Z"
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (ValueError, TypeError):
        return None


def _scrubbed_env() -> dict[str, str]:
    """Subprocess env with API-key vars stripped.

    Mirrors ``claude_print_invoker.claude_subprocess_env`` — but applied
    to ``git``/``gh`` too so a stray ANTHROPIC_API_KEY can't accidentally
    end up in PR bodies or commit metadata.
    """
    env = dict(os.environ)
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_API_KEY"):
        env.pop(key, None)
    return env


# ── daemon ────────────────────────────────────────────────────────────


class KillSwitchInvestigatorDaemon:
    """Long-running daemon. LISTENs on ``sibyl_kill_switch`` and dispatches."""

    _CONNECT_TIMEOUT_S = 10
    _DEFAULT_RECONNECT_BACKOFF_S = 1.0
    _MAX_RECONNECT_BACKOFF_S = 30.0

    def __init__(
        self,
        subscriber: KillSwitchInvestigatorSubscriber | None = None,
        *,
        dsn: str | None = None,
        password: str | None = None,
    ) -> None:
        self._subscriber = subscriber or KillSwitchInvestigatorSubscriber()
        self._dsn = dsn
        self._password = password
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._conn: Any = None
        self._reader_conn: Any = None  # separate conn for SELECTing the full row
        self._pg_available = False
        # Heartbeat state (Phase 2 wedge-detection). All times are
        # ``time.monotonic()`` so wall-clock changes don't trip the watchdog.
        self._last_heartbeat_sent_at: float = 0.0
        self._last_heartbeat_recv_at: float = 0.0

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def pg_available(self) -> bool:
        return self._pg_available

    @staticmethod
    def _default_dsn() -> str:
        from sibyl.db import SibylDatabaseConfig

        cfg = SibylDatabaseConfig.from_env()
        return (
            f"host={cfg.host} port={cfg.port} dbname={cfg.dbname}"
            f" user={cfg.user} connect_timeout=10"
        )

    @staticmethod
    def _env_password() -> str:
        from sibyl.db import SibylDatabaseConfig

        return SibylDatabaseConfig.from_env().password or ""

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return True
        if not self._open_connection():
            return False
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="killswitch-investigator", daemon=True
        )
        self._thread.start()
        return True

    def stop(self, *, timeout_s: float = 10.0) -> None:
        self._stop_event.set()
        for conn in (self._conn, self._reader_conn):
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        self._conn = None
        self._reader_conn = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_s)
        self._thread = None
        self._pg_available = False

    def _open_connection(self) -> bool:
        try:
            import psycopg2
            import psycopg2.extensions
        except ImportError:
            logger.warning("psycopg2 not installed; kill_switch_investigator disabled")
            return False
        try:
            dsn = self._dsn or self._default_dsn()
            password = self._password or self._env_password()
            self._conn = psycopg2.connect(
                dsn, password=password, connect_timeout=self._CONNECT_TIMEOUT_S
            )
            self._conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
            with self._conn.cursor() as cur:
                cur.execute(f"LISTEN {CHANNEL};")
                cur.execute(f"LISTEN {HEARTBEAT_CHANNEL};")
            self._reader_conn = psycopg2.connect(
                dsn, password=password, connect_timeout=self._CONNECT_TIMEOUT_S
            )
            self._reader_conn.autocommit = True
            self._pg_available = True
            # Reset heartbeat clocks on every successful (re)connect so the
            # watchdog doesn't fire instantly after a reconnect.
            now = time.monotonic()
            self._last_heartbeat_sent_at = 0.0  # send immediately on first loop
            self._last_heartbeat_recv_at = now
            logger.info(
                "kill_switch_investigator: LISTENing on '%s' + '%s' "
                "(heartbeat %.0fs interval, %.0fs timeout)",
                CHANNEL,
                HEARTBEAT_CHANNEL,
                HEARTBEAT_INTERVAL_S,
                HEARTBEAT_TIMEOUT_S,
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("kill_switch_investigator: PG connect failed: %s", exc)
            self._pg_available = False
            return False

    def _run(self) -> None:
        backoff = self._DEFAULT_RECONNECT_BACKOFF_S
        while not self._stop_event.is_set():
            if self._conn is None:
                if self._open_connection():
                    backoff = self._DEFAULT_RECONNECT_BACKOFF_S
                else:
                    self._stop_event.wait(timeout=backoff)
                    backoff = min(backoff * 2, self._MAX_RECONNECT_BACKOFF_S)
                    continue
            try:
                self._poll_once()
                self._heartbeat_tick()
            except Exception:  # noqa: BLE001
                if not self._stop_event.is_set():
                    logger.warning(
                        "kill_switch_investigator: poll error, reconnecting", exc_info=True
                    )
                try:
                    if self._conn is not None:
                        self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    if self._reader_conn is not None:
                        self._reader_conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None
                self._reader_conn = None
                self._pg_available = False

    def _poll_once(self) -> None:
        readable, _, _ = select.select([self._conn], [], [], 1.0)
        if not readable:
            return
        self._conn.poll()
        while self._conn.notifies:
            notify = self._conn.notifies.pop(0)
            # Heartbeat echoes update the watchdog timer in-place; never
            # dispatch them to handle() (they're not trip events).
            if notify.channel == HEARTBEAT_CHANNEL:
                self._last_heartbeat_recv_at = time.monotonic()
                continue
            self._handle_notify(notify.payload)

    def _heartbeat_tick(self) -> None:
        """Phase 2 wedge-detection. Send a self-NOTIFY on the heartbeat
        channel every ``HEARTBEAT_INTERVAL_S`` and verify echoes arrive
        within ``HEARTBEAT_TIMEOUT_S``. If the wedge condition is met
        (no echo for the full timeout window), raise — the caller in
        ``_run`` catches and forces a reconnect.

        The raise-to-reconnect pattern matches the existing exception
        path in ``_run`` so we don't have to invent a second teardown
        sequence: same close+reopen handling, same backoff schedule.
        """
        now = time.monotonic()
        # 1. Send heartbeat NOTIFY on the writer conn. Any send failure
        # IS the signal we want; propagate so _run reconnects.
        if now - self._last_heartbeat_sent_at >= HEARTBEAT_INTERVAL_S:
            if self._reader_conn is None:
                raise RuntimeError(
                    "kill_switch_investigator: reader_conn is None at heartbeat tick"
                )
            with self._reader_conn.cursor() as cur:
                cur.execute(f"NOTIFY {HEARTBEAT_CHANNEL}, 'ping';")
            self._last_heartbeat_sent_at = now
        # 2. Watchdog: if we haven't echoed back in TIMEOUT_S, the LISTEN
        # conn is wedged (NOTIFY round-trip is broken end-to-end). Force
        # a reconnect via the existing exception path. The 6h restart
        # timer in deploy/systemd-user/sibyl-killswitch-investigator-
        # restart.timer becomes obsolete once Phase 2 is in place — but
        # left as defense-in-depth.
        idle_s = now - self._last_heartbeat_recv_at
        if idle_s >= HEARTBEAT_TIMEOUT_S:
            logger.warning(
                "kill_switch_investigator: heartbeat watchdog tripped — no echo "
                "for %.1fs (timeout=%.0fs); forcing reconnect (wedged LISTEN conn)",
                idle_s,
                HEARTBEAT_TIMEOUT_S,
            )
            raise RuntimeError("heartbeat watchdog: wedged LISTEN conn, reconnecting")

    def _handle_notify(self, payload_json: str) -> None:
        logger.info("kill_switch_investigator: NOTIFY received: %s", payload_json[:200])
        try:
            meta = json.loads(payload_json)
        except json.JSONDecodeError:
            logger.warning(
                "kill_switch_investigator: malformed NOTIFY payload: %r", payload_json[:200]
            )
            return
        if not isinstance(meta, dict) or meta.get("event_type") != "trip":
            logger.info(
                "kill_switch_investigator: skipped non-trip NOTIFY event_type=%r",
                None if not isinstance(meta, dict) else meta.get("event_type"),
            )
            return
        trip_id = meta.get("id")
        if not isinstance(trip_id, int):
            logger.warning(
                "kill_switch_investigator: NOTIFY missing/invalid id field type=%s value=%r",
                type(trip_id).__name__,
                trip_id,
            )
            return
        try:
            with self._reader_conn.cursor() as cur:
                cur.execute(
                    "SELECT payload, domain, created_at FROM sibyl_events WHERE id = %s",
                    (trip_id,),
                )
                row = cur.fetchone()
        except Exception:  # noqa: BLE001
            logger.warning("kill_switch_investigator: reader SELECT failed", exc_info=True)
            return
        if row is None:
            logger.warning(
                "kill_switch_investigator: NOTIFY trip_id=%s has no sibyl_events row "
                "(NOTIFY+row write race? row purged?)",
                trip_id,
            )
            return
        raw_payload, domain, created_at = row
        if isinstance(raw_payload, str):
            try:
                raw_payload = json.loads(raw_payload)
            except json.JSONDecodeError:
                logger.warning("kill_switch_investigator: payload JSON decode failed")
                return
        if not isinstance(raw_payload, dict):
            logger.warning(
                "kill_switch_investigator: payload not a dict for trip_id=%s type=%s",
                trip_id,
                type(raw_payload).__name__,
            )
            return
        logger.info(
            "kill_switch_investigator: dispatching trip_id=%s domain=%s reason=%r",
            trip_id,
            domain,
            raw_payload.get("reason"),
        )
        # Hand off to a worker thread so a long claude turn doesn't block
        # the LISTEN loop and miss subsequent NOTIFYs.
        worker = threading.Thread(
            target=self._dispatch_handle,
            args=(trip_id, raw_payload, domain, created_at),
            name=f"killswitch-investigation-{trip_id}",
            daemon=True,
        )
        worker.start()

    def _dispatch_handle(
        self,
        trip_id: int,
        payload: dict[str, Any],
        domain: str | None,
        created_at: Any,
    ) -> None:
        try:
            result = self._subscriber.handle(
                trip_id=trip_id,
                payload=payload,
                domain=(domain or payload.get("domain")),
                created_at=(created_at if isinstance(created_at, datetime) else None),
            )
            logger.info("kill_switch_investigator: handle result %s", result.to_dict())
        except Exception:  # noqa: BLE001
            logger.exception("kill_switch_investigator: handle raised for trip_id=%s", trip_id)


# ── module singleton (for tests + cross-module access) ────────────────


_SUBSCRIBER: KillSwitchInvestigatorSubscriber | None = None


def get_subscriber() -> KillSwitchInvestigatorSubscriber | None:
    return _SUBSCRIBER


def set_subscriber(s: KillSwitchInvestigatorSubscriber | None) -> None:
    global _SUBSCRIBER  # noqa: PLW0603
    _SUBSCRIBER = s


def reset_subscriber() -> None:
    """Drop the singleton (test-only)."""
    global _SUBSCRIBER  # noqa: PLW0603
    _SUBSCRIBER = None


# ── entrypoint ────────────────────────────────────────────────────────


def main() -> None:
    """systemd ExecStart: long-running LISTEN/NOTIFY consumer."""
    logging.basicConfig(
        level=os.environ.get("SIBYL_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    # Generate a producer id so a single trace_id can be linked across logs.
    producer_id = f"killswitch-investigator:{uuid.uuid4().hex[:8]}"
    logger.info("kill_switch_investigator starting (producer=%s)", producer_id)

    daemon = KillSwitchInvestigatorDaemon()
    if not daemon.start():
        logger.error("kill_switch_investigator: failed to start; exiting")
        raise SystemExit(1)

    stop_event = threading.Event()

    def _shutdown(signum: int, _frame: Any) -> None:
        logger.info("kill_switch_investigator: signal=%d → shutdown", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    try:
        while not stop_event.is_set():
            stop_event.wait(timeout=60.0)
    finally:
        daemon.stop()
        logger.info("kill_switch_investigator: stopped")


if __name__ == "__main__":  # pragma: no cover
    main()
