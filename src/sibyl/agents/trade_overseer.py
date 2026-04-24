"""Pre-trade decision overseer using Claude.

Evaluates the full signal package before trade execution:
signal sanity check, event awareness, risk context, and position sizing.

Opt-in via [claude_overseer] config section. Can run fully automated
(log-only) or require Claude approval per trade.

The ``anthropic`` package is an optional dependency.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field

from sibyl.llm_budget import LLMBudgetTracker, estimate_cost
from sibyl.trading.signal import Signal

logger = logging.getLogger(__name__)

try:
    from sibyl import claude_cli as anthropic

    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False


_OVERSEER_PROMPT = (
    "You are a risk-aware trading overseer for a prediction market system.\n"
    "Review this proposed trade and decide whether to approve it.\n\n"
    "Signal details:\n"
    "- Contract: {contract_id}\n"
    "- Domain: {domain}\n"
    "- Side: {side}\n"
    "- Model probability: {model_prob:.1%}\n"
    "- Market price: {market_price_cents}¢\n"
    "- Edge: {edge_cents}¢\n"
    "- Proposed quantity: {quantity}\n"
    "- Strategy: {strategy}\n"
    "{context_block}"
    "\nRespond with ONLY valid JSON (no markdown):\n"
    '{{"decision": "<approve|reject|reduce>",'
    ' "adjusted_quantity": <int, same or lower than proposed>,'
    ' "reasoning": "<1-2 sentences>",'
    ' "risk_flags": [<0-3 specific concerns>],'
    ' "confidence": <float 0-1>}}'
)


@dataclass(frozen=True)
class OverseerDecision:
    """Result of the overseer's evaluation."""

    contract_id: str
    decision: str = "approve"  # approve, reject, reduce
    adjusted_quantity: int = 0
    reasoning: str = ""
    risk_flags: list[str] = field(default_factory=list)
    confidence: float = 0.5
    used_llm: bool = False


@dataclass
class OverseerConfig:
    """Configuration for the trading overseer."""

    api_key: str = ""
    model: str = "claude-haiku-4-5-20251001"
    max_tokens: int = 300
    temperature: float = 0.0
    enabled: bool = False  # Opt-in
    mode: str = "advisory"  # "advisory" (log only) or "blocking" (can reject)
    max_daily_cost_usd: float = 0.25
    min_edge_cents_to_review: int = 3  # Only review trades with meaningful edge


class ClaudeTradingOverseer:
    """Pre-trade decision overseer.

    Evaluates signals before execution. In advisory mode, logs decisions
    but never blocks trades. In blocking mode, rejected trades are skipped.

    Parameters
    ----------
    config : OverseerConfig | None
        API key, model, mode, and limits.
    portfolio_context_fn : callable | None
        Returns portfolio context string for risk assessment.
        Signature: () -> str (current positions, exposure, recent P&L)
    """

    def __init__(
        self,
        config: OverseerConfig | None = None,
        portfolio_context_fn: object = None,
        budget: LLMBudgetTracker | None = None,
    ) -> None:
        self._config = config or OverseerConfig()
        self._portfolio_context_fn = portfolio_context_fn
        self._budget = budget
        api_key = self._config.api_key or os.environ.get("ANTHROPIC_API_KEY", "")
        self._use_llm = self._config.enabled and _HAS_ANTHROPIC and bool(api_key)
        self._client = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=api_key)
        self._daily_cost_usd = 0.0
        self._decisions: list[OverseerDecision] = []

    def evaluate(
        self,
        signal: Signal,
        *,
        domain: str = "",
        market_context: str = "",
    ) -> OverseerDecision:
        """Evaluate a trading signal before execution.

        Parameters
        ----------
        signal : Signal
            The trading signal to evaluate.
        domain : str
            Domain name (nfl, crypto, equities, etc.)
        market_context : str
            Additional context about market conditions.

        Returns
        -------
        OverseerDecision
            approve / reject / reduce with reasoning.
        """
        if not self._config.enabled:
            return OverseerDecision(
                contract_id=signal.contract_id,
                decision="approve",
                adjusted_quantity=signal.quantity,
                reasoning="Overseer disabled",
                confidence=1.0,
            )

        if abs(signal.edge_cents) < self._config.min_edge_cents_to_review:
            return OverseerDecision(
                contract_id=signal.contract_id,
                decision="approve",
                adjusted_quantity=signal.quantity,
                reasoning="Edge below review threshold",
                confidence=0.8,
            )

        if self._budget and not self._budget.can_spend(0.004):
            decision = self._evaluate_heuristic(signal, domain)
            self._decisions.append(decision)
            return decision

        if self._use_llm and self._daily_cost_usd < self._config.max_daily_cost_usd:
            try:
                decision = self._evaluate_llm(signal, domain, market_context)
                self._decisions.append(decision)
                return decision
            except Exception:
                logger.warning(
                    "Claude overseer failed for %s, auto-approving",
                    signal.contract_id,
                    exc_info=True,
                )

        decision = self._evaluate_heuristic(signal, domain)
        self._decisions.append(decision)
        return decision

    def should_block(self, decision: OverseerDecision) -> bool:
        """Whether to actually block a trade based on decision and mode.

        In advisory mode, never blocks. In blocking mode, blocks rejects.
        """
        if self._config.mode != "blocking":
            return False
        return decision.decision == "reject"

    @property
    def decision_count(self) -> int:
        return len(self._decisions)

    @property
    def daily_cost_usd(self) -> float:
        return self._daily_cost_usd

    @property
    def rejection_rate(self) -> float:
        """Fraction of decisions that were rejections."""
        if not self._decisions:
            return 0.0
        rejects = sum(1 for d in self._decisions if d.decision == "reject")
        return rejects / len(self._decisions)

    # -- LLM evaluation ---------------------------------------------------

    def _evaluate_llm(
        self,
        signal: Signal,
        domain: str,
        market_context: str,
    ) -> OverseerDecision:
        """Evaluate via Claude."""
        context_block = ""
        if market_context:
            context_block += f"\nMarket context:\n{market_context[:300]}\n"
        if self._portfolio_context_fn is not None:
            try:
                pf_ctx = self._portfolio_context_fn()  # type: ignore[operator]
                if pf_ctx:
                    context_block += f"\nPortfolio context:\n{pf_ctx[:300]}\n"
            except Exception:
                pass

        prompt = _OVERSEER_PROMPT.format(
            contract_id=signal.contract_id,
            domain=domain,
            side=signal.side,
            model_prob=signal.model_prob,
            market_price_cents=signal.price_cents,
            edge_cents=signal.edge_cents,
            quantity=signal.quantity,
            strategy=signal.strategy,
            context_block=context_block,
        )

        response = self._client.messages.create(  # type: ignore[union-attr]
            model=self._config.model,
            max_tokens=self._config.max_tokens,
            temperature=self._config.temperature,
            messages=[{"role": "user", "content": prompt}],
        )

        if self._budget and hasattr(response, "usage"):
            cost = estimate_cost(
                self._config.model,
                response.usage.input_tokens,
                response.usage.output_tokens,
            )
            self._budget.record_spend(
                cost,
                module="trade_overseer",
                model=self._config.model,
                tokens_in=response.usage.input_tokens,
                tokens_out=response.usage.output_tokens,
            )
        self._daily_cost_usd += 0.004

        text = getattr(response.content[0], "text", "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()

        data = json.loads(text)

        return OverseerDecision(
            contract_id=signal.contract_id,
            decision=data.get("decision", "approve"),
            adjusted_quantity=min(
                signal.quantity,
                max(0, int(data.get("adjusted_quantity", signal.quantity))),
            ),
            reasoning=str(data.get("reasoning", "")),
            risk_flags=list(data.get("risk_flags", []))[:3],
            confidence=max(0.0, min(1.0, float(data.get("confidence", 0.5)))),
            used_llm=True,
        )

    # -- Heuristic evaluation -----------------------------------------------

    def _evaluate_heuristic(
        self,
        signal: Signal,
        domain: str,
    ) -> OverseerDecision:
        """Rule-based evaluation when Claude is unavailable."""
        flags: list[str] = []
        decision = "approve"
        adjusted_qty = signal.quantity

        # Flag extreme edges (possible data error)
        if abs(signal.edge_cents) > 25:
            flags.append(f"Extreme edge: {signal.edge_cents}¢ — possible data error")

        # Flag extreme probabilities
        if signal.model_prob > 0.95 or signal.model_prob < 0.05:
            flags.append(f"Extreme probability: {signal.model_prob:.0%}")

        # Flag large quantity
        if signal.quantity > 100:
            flags.append(f"Large quantity: {signal.quantity} contracts")
            adjusted_qty = min(signal.quantity, 100)
            decision = "reduce"

        # Too many flags => reduce
        if len(flags) >= 2:
            decision = "reduce"
            adjusted_qty = max(1, signal.quantity // 2)

        return OverseerDecision(
            contract_id=signal.contract_id,
            decision=decision,
            adjusted_quantity=adjusted_qty,
            reasoning="; ".join(flags) if flags else "Passed heuristic checks",
            risk_flags=flags,
            confidence=0.4,
            used_llm=False,
        )
