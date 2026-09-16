"""LLM reasoning engine — multi-step Haiku/Sonnet chains with budget routing.

Follows the SupervisorAnalyst pattern:
  - Optional anthropic dependency
  - Budget-gated via LLMBudgetTracker
  - Heuristic fallback when LLM unavailable or budget exhausted
  - Structured JSON responses
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from sibyl.architect.config import ArchitectLLMConfig

logger = logging.getLogger(__name__)

try:
    from sibyl import claude_cli as anthropic

    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False

# -- Prompt templates -------------------------------------------------------

_TIER1_PROMPT = (
    "You are Sibyl's autonomous trading architect. Analyze this system state "
    "and recommend actions.\n\n"
    "System snapshot:\n{snapshot_summary}\n\n"
    "Cross-domain report:\n{cross_domain}\n\n"
    "Recent decisions:\n{recent_decisions}\n\n"
    "Respond with ONLY valid JSON (no markdown):\n"
    '{{"actions": [{{"type": "<retrain|pause|resume|adjust_params|rebalance|escalate>", '
    '"domain": "<domain>", "reasoning": "<why>", '
    '"confidence": <0-1>}}], '
    '"summary": "<1-2 sentence overview>"}}'
)

_TIER3_PROMPT = (
    "You are Sibyl's autonomous trading architect performing deep analysis.\n\n"
    "System snapshot:\n{snapshot_summary}\n\n"
    "Cross-domain report:\n{cross_domain}\n\n"
    "Intervention track record:\n{track_record}\n\n"
    "Knowledge graph trends:\n{trends}\n\n"
    "Relevant playbooks (advisory — prior procedures for similar concerns):\n{playbooks}\n\n"
    "Analyze the following concern:\n{concern}\n\n"
    "Consider confounders, regime effects, and cross-domain interactions.\n"
    "Respond with ONLY valid JSON (no markdown):\n"
    '{{"diagnosis": "<root cause analysis>", '
    '"actions": [{{"type": "<retrain|pause|resume|adjust_params|rebalance|escalate>", '
    '"domain": "<domain>", "action": "<specific_action>", '
    '"reasoning": "<causal chain>", "confidence": <0-1>}}], '
    '"summary": "<2-3 sentence assessment>", '
    '"confounders": ["<possible confounder>"], '
    '"follow_up_in_hours": <suggested re-check interval>}}'
)


def _lookup_playbooks_for_concern(concern: str, *, limit: int = 2) -> str:
    """Render the top playbooks semantically matching a free-text concern.

    Fail-soft: returns ``"(none)"`` when the playbook store / vector index
    is unavailable or has no match, so the architect prompt degrades to
    its prior behavior with no extra context.
    """
    if not concern:
        return "(none)"
    try:
        from sibyl.learning import playbook_vector

        hits = playbook_vector.search(concern, k=limit)
    except Exception:  # noqa: BLE001
        return "(none)"
    if not hits:
        return "(none)"
    return "\n".join(
        f"- {h.get('title')} [{h.get('trigger_kind')}/{h.get('signature')}] "
        f"(success {h.get('success_score', 0):.2f})"
        for h in hits
    )


def _build_snapshot_summary(snapshot: Any) -> str:
    """Build compact summary for LLM context window."""
    lines = []
    for domain, ds in snapshot.domains.items():
        if ds.trade_count > 0 and ds.winning_trades == 0 and ds.n_positions > 0:
            wr = "N/A (unsettled)"
        elif ds.trade_count > 0:
            wr = f"{ds.win_rate:.1%}"
        else:
            wr = "N/A"
        equity_usd = ds.equity_cents / 100
        unrealized = getattr(ds, "unrealized_pnl_cents", 0) / 100
        realized = getattr(ds, "realized_pnl_cents", 0) / 100
        lines.append(
            f"{domain}: equity=${equity_usd:.0f} "
            f"drawdown={ds.drawdown_pct:.1%} "
            f"trades={ds.trade_count} wr={wr} "
            f"positions={ds.n_positions} "
            f"realized_pnl=${realized:+.0f} unrealized_pnl=${unrealized:+.0f} "
            f"kill_switch={'ON' if ds.kill_switch else 'off'}"
        )

    # Model registry
    if snapshot.model_registry:
        lines.append("\nModels:")
        # Registry order is domain/version, so historical crypto experiments
        # otherwise exhaust the prompt before later domains' serving models.
        status_priority = {"production": 0, "paper_active": 1, "shadow_production": 2}
        models = sorted(
            snapshot.model_registry,
            key=lambda m: (
                status_priority.get(m.get("status"), 3),
                m.get("domain", ""),
                m.get("model_id", ""),
            ),
        )
        for m in models:
            status = m.get("status", "unknown")
            mid = m.get("model_id", "?")
            domain = m.get("domain", "?")
            registered_metrics = m.get("metrics") or {}
            acc = registered_metrics.get("accuracy", m.get("accuracy"))
            auc = registered_metrics.get("auc", m.get("auc"))
            metrics = []
            if acc is not None:
                metrics.append(f"acc={acc}")
            if auc is not None:
                metrics.append(f"auc={auc}")
            lines.append(f"  {mid} ({domain}, {status}) {' '.join(metrics)}")

    # LLM budget
    budget = snapshot.llm_budget
    if budget:
        total = budget.get("total_spend", 0)
        lines.append(f"\nLLM spend: ${total:.2f}")

    return "\n".join(lines)[:3000]


class ReasoningEngine:
    """Multi-step LLM reasoning with budget tier routing.

    Tier 1 (Haiku): routine analysis — ~$0.0006/call
    Tier 2 (Haiku extended): multi-step chains — ~$0.002/call
    Tier 3 (Sonnet): complex reasoning with full context — ~$0.02/call

    All paths have heuristic fallback.
    """

    def __init__(
        self,
        config: ArchitectLLMConfig | None = None,
        budget: Any = None,  # LLMBudgetTracker
    ) -> None:
        self._config = config or ArchitectLLMConfig()
        self._budget = budget
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        self._use_llm = _HAS_ANTHROPIC and bool(api_key)
        self._client = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=api_key)

    def reason(
        self,
        snapshot: Any,
        cross_domain: dict[str, Any],
        knowledge_graph: Any,
        *,
        tier: int = 1,
        concern: str = "",
    ) -> dict[str, Any]:
        """Run LLM reasoning at the specified tier.

        Returns dict with 'actions' list and 'summary' string.
        """
        if tier >= 3 or concern:
            return self._reason_tier3(snapshot, cross_domain, knowledge_graph, concern)
        return self._reason_tier1(snapshot, cross_domain, knowledge_graph)

    def reason_manual(
        self,
        query: str,
        snapshot: Any,
        knowledge_graph: Any,
    ) -> dict[str, Any]:
        """Handle manual reasoning request (``sibyl architect reason "..."``)."""
        return self._reason_tier3(
            snapshot,
            {},
            knowledge_graph,
            concern=query,
            max_tokens=4096,
        )

    # -- Tier 1: Routine analysis --------------------------------------------

    def _reason_tier1(
        self,
        snapshot: Any,
        cross_domain: dict[str, Any],
        knowledge_graph: Any,
    ) -> dict[str, Any]:
        """Quick Haiku analysis of current state."""
        if not self._use_llm or self._client is None:
            return self._heuristic_analysis(snapshot, cross_domain)

        estimated_cost = 0.001
        if self._budget is not None and not self._budget.can_spend(estimated_cost):
            logger.info("LLM budget exhausted — using heuristic")
            return self._heuristic_analysis(snapshot, cross_domain)

        prompt = _TIER1_PROMPT.format(
            snapshot_summary=_build_snapshot_summary(snapshot),
            cross_domain=json.dumps(cross_domain, indent=2, default=str)[:800],
            recent_decisions=json.dumps(
                knowledge_graph.recent_decisions(limit=5), indent=2, default=str
            )[:500],
        )

        try:
            return self._call_llm(
                prompt,
                model=self._config.tier1_model,
                max_tokens=400,
                module="architect_tier1",
            )
        except Exception:
            logger.warning("Tier 1 reasoning failed, using heuristic", exc_info=True)
            return self._heuristic_analysis(snapshot, cross_domain)

    # -- Tier 3: Complex reasoning -------------------------------------------

    def _reason_tier3(
        self,
        snapshot: Any,
        cross_domain: dict[str, Any],
        knowledge_graph: Any,
        concern: str = "",
        max_tokens: int = 800,
    ) -> dict[str, Any]:
        """Deep Sonnet analysis with full context."""
        if not self._use_llm or self._client is None:
            return self._heuristic_analysis(snapshot, cross_domain)

        estimated_cost = 0.025
        if self._budget is not None and not self._budget.can_spend(estimated_cost):
            logger.info("LLM budget exhausted for tier 3 — using heuristic")
            return self._heuristic_analysis(snapshot, cross_domain)

        # Build trend data for active domains
        trends = {}
        for domain in snapshot.active_domains:
            trends[domain] = knowledge_graph.domain_trend(domain, days=7)

        prompt = _TIER3_PROMPT.format(
            snapshot_summary=_build_snapshot_summary(snapshot),
            cross_domain=json.dumps(cross_domain, indent=2, default=str)[:800],
            track_record=json.dumps(knowledge_graph.intervention_track_record(), indent=2)[:500],
            trends=json.dumps(trends, indent=2, default=str)[:800],
            playbooks=_lookup_playbooks_for_concern(concern),
            concern=concern or "General portfolio health assessment",
        )

        try:
            return self._call_llm(
                prompt,
                model=self._config.tier3_model,
                max_tokens=max_tokens,
                module="architect_tier3",
            )
        except Exception:
            logger.warning("Tier 3 reasoning failed, using heuristic", exc_info=True)
            return self._heuristic_analysis(snapshot, cross_domain)

    # -- LLM call helper -----------------------------------------------------

    def _call_llm(
        self,
        prompt: str,
        model: str,
        max_tokens: int,
        module: str,
    ) -> dict[str, Any]:
        """Make an LLM API call and parse structured JSON response."""
        from sibyl.llm_budget import estimate_cost

        response = self._client.messages.create(  # type: ignore[union-attr]
            model=model,
            max_tokens=max_tokens,
            temperature=0.0,
            messages=[{"role": "user", "content": prompt}],
        )

        # Record budget
        if self._budget and hasattr(response, "usage"):
            cost = estimate_cost(
                model,
                response.usage.input_tokens,
                response.usage.output_tokens,
            )
            self._budget.record_spend(
                cost,
                module=module,
                model=model,
                tokens_in=response.usage.input_tokens,
                tokens_out=response.usage.output_tokens,
            )

        text = getattr(response.content[0], "text", "").strip()
        # Strip markdown code fences if present
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        try:
            result: dict[str, Any] = json.loads(text)
        except json.JSONDecodeError:
            # Truncated response — try to recover by closing open strings/arrays
            repaired = text.rstrip()
            # Close any unterminated string
            if repaired.count('"') % 2 == 1:
                repaired += '"'
            # Close open arrays/objects
            open_brackets = repaired.count("[") - repaired.count("]")
            open_braces = repaired.count("{") - repaired.count("}")
            repaired += "]" * max(0, open_brackets)
            repaired += "}" * max(0, open_braces)
            try:
                result = json.loads(repaired)
            except json.JSONDecodeError:
                # Last resort: return the raw text as summary
                result = {
                    "summary": text[:2000],
                    "actions": [],
                    "parse_error": True,
                }
        result["llm_used"] = True
        result["llm_model"] = model
        return result

    # -- Heuristic fallback --------------------------------------------------

    @staticmethod
    def _heuristic_analysis(
        snapshot: Any,
        cross_domain: dict[str, Any],
    ) -> dict[str, Any]:
        """Rule-based analysis when LLM unavailable or budget exhausted."""
        actions: list[dict[str, Any]] = []

        # Check for high drawdowns
        for domain, ds in snapshot.domains.items():
            if ds.drawdown_pct > 0.10:
                actions.append(
                    {
                        "type": "escalate",
                        "domain": domain,
                        "reasoning": f"Drawdown {ds.drawdown_pct:.1%} exceeds 10%",
                        "confidence": 0.7,
                    }
                )
            if ds.kill_switch:
                actions.append(
                    {
                        "type": "escalate",
                        "domain": domain,
                        "reasoning": "Kill switch active",
                        "confidence": 0.9,
                    }
                )

        # Check for correlated drawdowns
        correlated = cross_domain.get("correlated_pairs", [])
        for pair in correlated:
            if len(pair) >= 3:
                a, b, corr = pair[0], pair[1], pair[2]
                actions.append(
                    {
                        "type": "rebalance",
                        "domain": f"{a}+{b}",
                        "reasoning": f"PnL correlation {corr:.2f} — shared driver suspected",
                        "confidence": 0.5,
                    }
                )

        risk_flags = cross_domain.get("risk_flags", [])
        summary_parts = []
        if risk_flags:
            summary_parts.append(f"{len(risk_flags)} risk flags detected")
        if actions:
            summary_parts.append(f"{len(actions)} actions recommended")
        if not summary_parts:
            summary_parts.append("System operating normally")

        return {
            "actions": actions,
            "summary": ". ".join(summary_parts) + " (heuristic mode).",
            "llm_used": False,
        }
