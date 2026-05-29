"""LessonConditioner — one-call surface for trade-decision conditioning.

The Phase 3 components (relevant_to, ConditioningPartitioner,
format_lessons_for_prompt) compose into a single decision: "given this
trade context, what (if any) lesson text should the predictor see, and
what bucket did this trade land in?"

This module wraps that composition so a predictor can integrate with
ONE line:

    ctx = LessonConditioner().context_for(
        domain="economics",
        account="paper:economics",
        contract_id="KXCPI-26MAY-T3.0",
        regime=now_tag("economics"),
    )
    if ctx.is_conditioned:
        prompt += "\\n\\n" + ctx.lessons_text

The split + lesson selection are deterministic given the same inputs,
so the predictor can be re-run on historical decisions to get the same
context — useful when the conditioning eval needs to verify the bucket
attribution it computed earlier.

Gated by ``SIBYL_LESSON_CONDITIONING`` env var (default off). Operators
flip it on when they're ready to start the A/B; until then
``context_for`` returns ``ConditioningContext(is_conditioned=False,
lessons=[], lessons_text="")`` regardless of inputs, which the
predictor can branch on cheaply.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from sibyl.learning.conditioning import (
    ConditioningPartitioner,
    format_lessons_for_prompt,
    trade_partition_key,
)
from sibyl.learning.lesson_relevance import ScoredLesson, relevant_to

logger = logging.getLogger(__name__)


ENV_TOGGLE = "SIBYL_LESSON_CONDITIONING"


@dataclass
class ConditioningContext:
    """Outcome of one ``context_for`` call.

    The predictor uses ``is_conditioned`` to branch and
    ``lessons_text`` (already char-budget-truncated) to splice into a
    prompt. ``active_lesson_ids`` is what TradeRecorder.record_fill
    expects for its ``active_lesson_ids`` kwarg, so the trade emit
    path can pass it straight through without re-deriving.
    """

    is_conditioned: bool
    lessons: list[ScoredLesson] = field(default_factory=list)
    lessons_text: str = ""
    bucket: str = "unconditioned"  # "conditioned" | "unconditioned"
    partition_key: str = ""
    playbooks: list[dict] = field(default_factory=list)

    @property
    def active_lesson_ids(self) -> list[int]:
        return [s.lesson.id for s in self.lessons]

    @property
    def active_playbook_ids(self) -> list[int]:
        """Trade-playbook ids spliced into ``lessons_text`` — threaded
        through TradeRecorder.record_fill so ConditioningEval can slice
        lift by playbook."""
        return [int(pb["id"]) for pb in self.playbooks if pb.get("id") is not None]

    def to_dict(self) -> dict:
        return {
            "is_conditioned": self.is_conditioned,
            "bucket": self.bucket,
            "partition_key": self.partition_key,
            "active_lesson_ids": self.active_lesson_ids,
            "active_playbook_ids": self.active_playbook_ids,
            "lessons_text_chars": len(self.lessons_text),
            "lessons": [s.to_dict() for s in self.lessons],
        }


def _enabled() -> bool:
    """Env-gate so callers can deploy the call site before flipping the experiment on."""
    return os.environ.get(ENV_TOGGLE, "").strip() in {"1", "true", "yes", "on"}


class LessonConditioner:
    """Wraps relevant_to + partitioner + formatter into one decision call."""

    def __init__(
        self,
        *,
        partitioner: ConditioningPartitioner | None = None,
        k: int = 5,
        char_budget: int | None = None,
    ) -> None:
        self.partitioner = partitioner or ConditioningPartitioner()
        self.k = k
        self.char_budget = char_budget

    def context_for(
        self,
        *,
        domain: str | None,
        account: str,
        contract_id: str,
        regime: str | None = None,
    ) -> ConditioningContext:
        """Return the conditioning decision for a (domain, account, contract) tuple.

        When the env-gate is off, returns an empty unconditioned context
        regardless of bucket. When on:

        * Compute the bucket via :class:`ConditioningPartitioner` on
          ``trade_partition_key(account, contract_id)``.
        * If unconditioned: return early, no relevance lookup (saves
          a DB round trip on the hot path).
        * If conditioned: pull top-K relevant lessons via
          :func:`relevant_to` and format them for the prompt.

        Errors during lesson lookup are logged + swallowed → fall back
        to unconditioned. Better to ship an unconditioned trade than to
        hold up the decision waiting on a flaky DB.
        """
        key = trade_partition_key(account=account, contract_id=contract_id)

        if not _enabled():
            return ConditioningContext(
                is_conditioned=False,
                bucket="unconditioned",
                partition_key=key,
            )

        decision = self.partitioner.decide(key)
        if not decision.is_conditioned:
            return ConditioningContext(
                is_conditioned=False,
                bucket=decision.bucket,
                partition_key=key,
            )

        try:
            scored = relevant_to(domain=domain, regime=regime, k=self.k)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "lesson conditioning lookup failed for %s/%s: %s — falling back to unconditioned",
                domain,
                contract_id,
                exc,
            )
            return ConditioningContext(
                is_conditioned=False,
                bucket="unconditioned",
                partition_key=key,
            )

        text = (
            format_lessons_for_prompt(scored, char_budget=self.char_budget)
            if self.char_budget is not None
            else format_lessons_for_prompt(scored)
        )

        # Trade playbooks: advisory regime/domain context spliced into the
        # same lessons_text. Fail-soft — a playbook-store hiccup must not
        # change the conditioned/unconditioned decision already made above.
        playbooks = self._trade_playbooks(domain=domain, regime=regime)
        if playbooks:
            text = (
                f"{text}\n\n{self._format_playbooks(playbooks)}"
                if text
                else self._format_playbooks(playbooks)
            )

        return ConditioningContext(
            is_conditioned=True,
            lessons=scored,
            lessons_text=text,
            bucket="conditioned",
            partition_key=key,
            playbooks=playbooks,
        )

    @staticmethod
    def _trade_playbooks(*, domain: str | None, regime: str | None) -> list[dict]:
        """Top trade playbooks for this regime/domain. Fail-soft → []."""
        if not regime:
            return []
        try:
            from sibyl.learning.playbook_store import lookup_by_signature

            return lookup_by_signature("trade", regime, domain, limit=3)
        except Exception:  # noqa: BLE001
            logger.debug("trade playbook lookup failed for %s/%s", domain, regime, exc_info=True)
            return []

    @staticmethod
    def _format_playbooks(playbooks: list[dict]) -> str:
        """Render trade playbooks as advisory prompt context."""
        lines = ["## Trade playbooks (advisory — what worked in this regime):"]
        for pb in playbooks:
            steps = "; ".join(s.get("text", "") for s in pb.get("steps", []))
            lines.append(f"- {pb.get('title')}: {steps}")
        return "\n".join(lines)
