"""Supervisor analyst — daily Claude Haiku diagnosis + meta-learning.

Runs daily at 6 AM.  One Haiku call (~$0.001).
Produces a structured JSON digest at data/supervisor_digest.json.

Follows the ClaudeBriefingGenerator pattern:
  - Optional anthropic dependency
  - Budget-gated via LLMBudgetTracker
  - Heuristic fallback when LLM unavailable
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sibyl.llm_budget import LLMBudgetTracker, estimate_cost
from sibyl.supervisor.config import SupervisorConfig
from sibyl.supervisor.intervention_tracker import InterventionTracker
from sibyl.supervisor.state import PendingRefit, SupervisorState, locked_state

logger = logging.getLogger(__name__)

# Claude backend: subprocess to `claude` CLI by default
# (subscription-billed), anthropic SDK when SIBYL_CLAUDE_BACKEND=api
# (per-call billed). Claude Code Max covers the CLI path, so automated
# supervisor digests no longer need per-call API credit.
from sibyl.claude_cli import Anthropic as _ClaudeClient  # noqa: E402
from sibyl.claude_cli import ClaudeCliAuthError  # noqa: E402

#: Stable, greppable marker for a digest whose LLM call failed. Logged at ERROR
#: for an auth failure (a credential that will not self-heal — 2026-10-19: the
#: gmk digest wrote a heuristic for 5+ weeks behind a 401 with the unit green).
LLM_FAILED_MARKER = "SUPERVISOR_DIGEST_LLM_FAILED"


def _is_auth_exception(exc: BaseException) -> bool:
    """CLI mode raises :class:`ClaudeCliAuthError`; API mode's SDK errors
    carry an HTTP ``status_code``."""
    return isinstance(exc, ClaudeCliAuthError) or getattr(exc, "status_code", None) in (401, 403)


# _HAS_ANTHROPIC retained for callers that key on it — always true now
# since the CLI-shim client doesn't require the anthropic SDK to exist.
_HAS_ANTHROPIC = True
anthropic = None  # type: ignore[assignment]  # no direct SDK use

_ANALYST_PROMPT = (
    "You are Sibyl's autonomous trading supervisor analyst. "
    "Your job is to diagnose WHY models are underperforming, not just THAT they are.\n\n"
    "Supervisor state:\n{state_summary}\n\n"
    "Intervention track record:\n{track_record}\n\n"
    "Respond with ONLY valid JSON (no markdown):\n"
    '{{"diagnosis": [{{"domain": "<domain>", "issue": "<specific problem>", '
    '"likely_cause": "<root cause hypothesis>", "confidence": <0-1>}}], '
    '"recommendations": [{{"action": "<retrain|pause|increase_min_edge|scale_kelly>", '
    '"domain": "<domain>", "priority": "<high|medium|low>", '
    '"reasoning": "<why this action>"}}], '
    '"daily_summary": "<2-3 sentence overview>", '
    '"meta_observations": "<what the intervention history teaches us>"}}'
)

# Wall-clock bound for the best-effort lessons PG enrichment in
# _build_state_summary. psycopg2 honors a connect_timeout (db.py) but has NO
# statement_timeout, so a SELECT blocked on a table lock — e.g. a 6 AM
# maintenance op (VACUUM FULL / migration) holding ACCESS EXCLUSIVE while this
# timer-driven digest fires at 06:00 — would hang the oneshot until systemd
# SIGTERMs it past TimeoutStartSec (OPS #1354). 20s is generous for three small
# indexed SELECTs; override via env for ops tuning, set <=0 to disable.
_LESSONS_ENRICHMENT_TIMEOUT_S = float(os.environ.get("SIBYL_DIGEST_LESSONS_TIMEOUT", "20"))


def _run_with_timeout(fn: Callable[[], Any], timeout_s: float) -> Any:
    """Run ``fn()`` in a daemon thread, returning its result or raising.

    Bounds a best-effort call on a wall clock. Unlike ``signal.alarm`` this
    works mid-``libpq`` call: psycopg2 query execution is a blocking C call that
    ignores Python signals, so a ``SELECT`` stuck on a table lock can only be
    abandoned by leaving it on a thread we stop waiting for. The daemon thread
    is reaped at interpreter exit; for the digest oneshot that is seconds away,
    so the orphaned pooled connection is harmless.

    A non-positive ``timeout_s`` disables the bound and runs ``fn`` inline.

    Raises:
        TimeoutError: if ``fn`` does not finish within ``timeout_s``.
        BaseException: whatever ``fn`` raised, re-raised in the caller.
    """
    if timeout_s <= 0:
        return fn()

    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["result"] = fn()
        except BaseException as exc:  # noqa: BLE001 — surfaced to caller below
            box["error"] = exc

    worker = threading.Thread(target=_target, daemon=True)
    worker.start()
    worker.join(timeout_s)
    if worker.is_alive():
        raise TimeoutError(f"operation exceeded {timeout_s}s")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _build_state_summary(state: SupervisorState, data_dir: Path) -> str:
    """Build compact context from supervisor state + paper metrics."""
    lines = []

    # Per-domain paper metrics
    for path in sorted(data_dir.glob("paper_*_state.json")):
        try:
            data = json.loads(path.read_text())
            initial = data.get("initial_equity_cents", 100_000)
            cash = data.get("cash_cents", initial)
            unrealized = data.get("unrealized_pnl_cents", 0)
            equity = cash + unrealized
            trades = data.get("trade_count", 0)
            wins = data.get("winning_trades", 0)
            wr = f"{wins / trades:.1%}" if trades > 0 else "N/A"
            ret = f"{(equity - initial) / initial:+.2%}" if initial > 0 else "N/A"
            lines.append(
                f"{path.stem}: equity=${equity / 100:.0f} return={ret} trades={trades} wr={wr}",
            )
        except (json.JSONDecodeError, OSError):
            continue

    # Rec-queue attribution — per-tactical-strategy realized P&L.
    # Added 2026-04-24 so the daily Claude digest sees the hail-mary
    # tracks (funding_harvest, put_write), not just Festina domains.
    try:
        from sibyl.monitoring.recommendations import RecommendationQueue
        from sibyl.monitoring.strategy_attribution import compute_attribution
        from sibyl.monitoring.strategy_kill_switch import is_halted

        attribution = compute_attribution(queue=RecommendationQueue())
        if attribution:
            lines.append("\nTactical strategies (rec queue):")
            for s in attribution.values():
                tag = " [HALTED]" if is_halted(s.strategy) else ""
                lines.append(
                    f"  {s.strategy}{tag}: "
                    f"filled={s.n_filled} pending={s.n_pending} "
                    f"30d=${s.realized_30d_cents / 100:+,.0f} "
                    f"sharpe30d={s.sharpe_30d:+.2f}"
                )
    except Exception:
        # Best-effort — never block digest.
        pass

    # Pending refits
    if state.pending_refits:
        lines.append(f"\nPending refits: {len(state.pending_refits)}")
        for r in state.pending_refits[:5]:
            lines.append(f"  {r.domain}: {r.reason} (conf={r.confidence:.2f})")

    # Recent refit history
    recent = state.refit_history[-5:]
    if recent:
        lines.append(f"\nRecent refits: {len(recent)}")
        for h in recent:
            lines.append(f"  {h.get('domain')}: {h.get('status')}")

    # Recent interventions
    recent_iv = [iv for iv in state.interventions if iv.outcome != "pending"][-5:]
    if recent_iv:
        lines.append("\nRecent interventions:")
        for iv in recent_iv:
            lines.append(f"  {iv.domain}/{iv.trigger} → {iv.action} → {iv.outcome}")

    # P2-1: recent lessons (synthesis + anomaly + auto-promotion).
    # Closes the lessons → analyst feedback gap so prior week's
    # synthesizer output + auto-promotes + anomalies inform the
    # next-cycle diagnostic prompt.
    #
    # These are the ONLY PG reads in the digest path. The bare except below
    # catches a lessons-store *outage* but not a *hang*: psycopg2 has a
    # connect_timeout but no statement_timeout, so a SELECT blocked on a table
    # lock would stall the digest oneshot until systemd SIGTERMs it past
    # TimeoutStartSec (OPS #1354). Bound the fetch on a wall clock so a wedged
    # DB degrades to "digest without lessons" instead of a failed unit.
    def _fetch_lessons() -> tuple[list[Any], list[Any], list[Any]]:
        from sibyl.learning.lessons import LessonsStore

        store = LessonsStore()
        # Window: 7 days. Caps per kind balance prompt-context budget
        # against signal density. Synthesis is once-weekly and
        # high-information; anomalies fire frequently so cap tighter.
        return (
            store.list_recent(days=7, kinds=["synthesis"], limit=1),
            store.list_recent(days=7, kinds=["anomaly"], limit=5),
            store.list_recent(days=7, kinds=["auto_promotion"], limit=3),
        )

    try:
        synth, anomalies, auto_promotes = _run_with_timeout(
            _fetch_lessons, _LESSONS_ENRICHMENT_TIMEOUT_S
        )
        if synth or anomalies or auto_promotes:
            lines.append("\nRecent lessons (7d):")
            for lesson in synth:
                lines.append(f"  synthesis: {lesson.summary[:120]}")
            for lesson in anomalies:
                dom = lesson.domain or "?"
                lines.append(f"  anomaly[{dom}]: {lesson.summary[:120]}")
            for lesson in auto_promotes:
                dom = lesson.domain or "?"
                lines.append(f"  auto-promote[{dom}]: {lesson.summary[:120]}")
    except TimeoutError:
        logger.warning(
            "lessons enrichment exceeded %.0fs (DB likely wedged on a table "
            "lock); digest proceeding without lessons context",
            _LESSONS_ENRICHMENT_TIMEOUT_S,
        )
    except Exception:  # noqa: BLE001 — never block digest on lessons-side outage
        pass

    return "\n".join(lines)[:1500]


class SupervisorAnalyst:
    """Generate daily diagnostic digest via Claude Haiku."""

    def __init__(
        self,
        config: SupervisorConfig | None = None,
        budget: LLMBudgetTracker | None = None,
        data_dir: str | Path = "data",
    ) -> None:
        self._config = config or SupervisorConfig()
        self._budget = budget
        self._data_dir = Path(data_dir)
        # In CLI mode (default) we don't need an API key — the `claude`
        # binary authenticates via ~/.claude. Gate on the binary being
        # available OR an API key being set (API mode). _use_llm stays
        # True whenever either auth path is viable.
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        backend = os.environ.get("SIBYL_CLAUDE_BACKEND", "cli").lower()
        if backend == "api":
            self._use_llm = bool(api_key)
        else:
            # CLI mode — availability is best-effort; the factory will
            # raise at invocation time if the binary is missing. We still
            # build the client so the call path exercises the CLI.
            self._use_llm = True
        self._client = None
        if self._use_llm:
            self._client = _ClaudeClient(api_key=api_key)

    def generate_digest(self) -> dict[str, Any]:
        """Generate a daily diagnostic digest.

        Returns the digest dict and saves it to data/supervisor_digest.json.
        """
        # Read state under lock to get a consistent snapshot
        with locked_state(self._config.state_path) as state:
            state_summary = _build_state_summary(state, self._data_dir)
            track_record = InterventionTracker.summarize_track_record(
                state.interventions,
            )
            # Snapshot pending_refits for heuristic fallback (state may
            # be saved on exit, but we only read here — no mutations yet)
            pending_snapshot = list(state.pending_refits)

        # Try LLM (outside lock — can take seconds)
        digest: dict[str, Any] | None = None
        llm_error: dict[str, str] | None = None
        if self._use_llm and self._client is not None:
            estimated_cost = 0.002  # ~$0.002 per Haiku call
            if self._budget is None or self._budget.can_spend(estimated_cost):
                try:
                    digest = self._generate_llm(state_summary, track_record)
                except Exception as exc:
                    detail = f"{type(exc).__name__}: {exc}"[:500]
                    if _is_auth_exception(exc):
                        # Will not heal on its own: ERROR + marker here, and
                        # `sibyl supervisor digest` exits 1 after writing.
                        llm_error = {"kind": "auth", "detail": detail}
                        logger.error(
                            "%s kind=auth — the claude CLI rejected its credential; "
                            "writing the heuristic digest: %s",
                            LLM_FAILED_MARKER,
                            detail,
                            exc_info=True,
                        )
                    else:
                        # Transient (overload, timeout, unparseable reply):
                        # recorded, but the digest is not failed for it.
                        llm_error = {"kind": "error", "detail": detail}
                        logger.warning(
                            "Claude analyst call failed, using heuristic",
                            exc_info=True,
                        )

        if digest is None:
            digest = self._generate_heuristic_from_snapshot(
                pending_snapshot,
                state_summary,
            )
        if llm_error is not None:
            digest["llm_error"] = llm_error

        # Save digest
        digest["generated_at"] = datetime.now(UTC).isoformat()
        digest_path = self._data_dir / "supervisor_digest.json"
        digest_path.parent.mkdir(parents=True, exist_ok=True)
        digest_path.write_text(json.dumps(digest, indent=2, default=str) + "\n")

        # Update state under lock
        with locked_state(self._config.state_path) as state:
            state.last_analysis = datetime.now(UTC).isoformat()

        # Append to log
        log_path = Path(self._config.log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_row: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "event": "daily_digest",
            "used_llm": digest.get("used_llm", False),
        }
        if llm_error is not None:
            log_row["llm_error"] = llm_error["kind"]
        with log_path.open("a") as f:
            f.write(json.dumps(log_row, default=str) + "\n")

        return digest

    def _generate_llm(
        self,
        state_summary: str,
        track_record: dict[str, dict[str, int]],
    ) -> dict[str, Any]:
        """Generate digest via Claude Haiku."""
        prompt = _ANALYST_PROMPT.format(
            state_summary=state_summary,
            track_record=json.dumps(track_record, indent=2),
        )

        response = self._client.messages.create(  # type: ignore[union-attr]
            model=self._config.analyst_model,
            max_tokens=self._config.analyst_max_tokens,
            temperature=0.0,
            messages=[{"role": "user", "content": prompt}],
        )

        if self._budget and hasattr(response, "usage"):
            cost = estimate_cost(
                self._config.analyst_model,
                response.usage.input_tokens,
                response.usage.output_tokens,
            )
            self._budget.record_spend(
                cost,
                module="supervisor_analyst",
                model=self._config.analyst_model,
                tokens_in=response.usage.input_tokens,
                tokens_out=response.usage.output_tokens,
            )

        text = getattr(response.content[0], "text", "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        digest: dict[str, Any] = json.loads(text)
        # llm_error is OUR failure record (set only when the call failed) and
        # drives the digest unit's exit code; a key of that name in the
        # model's reply is never trusted.
        digest.pop("llm_error", None)
        digest["used_llm"] = True
        return digest

    def _generate_heuristic(
        self,
        state: SupervisorState,
        state_summary: str,
    ) -> dict[str, Any]:
        """Basic digest when Claude unavailable (legacy signature)."""
        return self._generate_heuristic_from_snapshot(
            state.pending_refits,
            state_summary,
        )

    def _generate_heuristic_from_snapshot(
        self,
        pending_refits: list[PendingRefit],
        state_summary: str,
    ) -> dict[str, Any]:
        """Basic digest when Claude unavailable."""
        diagnosis = []
        recommendations = []

        for refit in pending_refits:
            diagnosis.append(
                {
                    "domain": refit.domain,
                    "issue": refit.reason,
                    "likely_cause": "accuracy degradation detected by Bayesian trigger",
                    "confidence": refit.confidence,
                }
            )
            recommendations.append(
                {
                    "action": "retrain",
                    "domain": refit.domain,
                    "priority": "high" if refit.confidence > 0.7 else "medium",
                    "reasoning": f"Accuracy posterior {refit.accuracy_posterior:.3f}",
                }
            )

        return {
            "diagnosis": diagnosis,
            "recommendations": recommendations,
            "daily_summary": (
                f"{len(pending_refits)} pending refits. "
                "Generated without LLM — manual review recommended."
            ),
            "meta_observations": "",
            "used_llm": False,
        }
