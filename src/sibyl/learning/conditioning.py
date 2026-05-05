"""Conditioning surface — turn lessons into a prompt + decide who sees them.

Two responsibilities, both intentionally cheap (called per scored
candidate):

* :func:`format_lessons_for_prompt` — serializes ``ScoredLesson``s into
  a bounded text block suitable for a Claude prompt or feature payload.
* :class:`ConditioningPartitioner` — sticky deterministic 50/50 split:
  given ``(symbol, account)`` it returns ``True`` if this candidate
  should see the lesson context, ``False`` otherwise. The same key
  always lands in the same bucket, so the conditioned vs unconditioned
  cohorts are stable across runs and the eval (Phase 3.4) compares
  apples to apples.

The partitioner is keyed on contract-id-like inputs because lesson
conditioning effectiveness is per-contract-cohort: if AAPL is in the
conditioned bucket and MSFT is in the unconditioned bucket, all AAPL
trades are eligible for "what difference did the lessons make on AAPL?"
analysis. A coin flip per *trade* would shuffle this and ruin the
attribution.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable
from dataclasses import dataclass

from sibyl.learning.lesson_relevance import ScoredLesson

logger = logging.getLogger(__name__)


# Hard cap on total characters returned by format_lessons_for_prompt.
# Anything more risks blowing the predictor's token budget.
DEFAULT_PROMPT_CHAR_BUDGET = 2000


def format_lessons_for_prompt(
    lessons: Iterable[ScoredLesson],
    *,
    char_budget: int = DEFAULT_PROMPT_CHAR_BUDGET,
) -> str:
    """Render lessons as a numbered bullet list for the predictor's prompt.

    Includes the ID + summary; skips ``detail`` body to stay tight.
    Truncates at ``char_budget`` (always respects whole-lesson
    boundaries — never cuts mid-sentence).

    Returns an empty string if no lessons are passed; callers should
    treat that as "no conditioning available, proceed unconditioned".
    """
    items = list(lessons)
    if not items:
        return ""

    header = "Recent institutional lessons (most-relevant first):"
    out_parts = [header]
    used = len(header) + 1  # +1 for the trailing newline
    for idx, sc in enumerate(items, start=1):
        line = f"{idx}. [#{sc.lesson.id}] {sc.lesson.summary}"
        # +1 newline
        if used + len(line) + 1 > char_budget:
            break
        out_parts.append(line)
        used += len(line) + 1
    return "\n".join(out_parts)


# ── A/B partitioner ────────────────────────────────────────────────────


@dataclass(frozen=True)
class PartitionDecision:
    """Output of :meth:`ConditioningPartitioner.decide`."""

    bucket: str  # "conditioned" or "unconditioned"
    key: str  # the input key (for logging)
    hash_hex: str  # first 8 hex of the BLAKE2b(key) — for debugging

    @property
    def is_conditioned(self) -> bool:
        return self.bucket == "conditioned"


class ConditioningPartitioner:
    """Sticky deterministic 50/50 split keyed on a stable input.

    Parameters
    ----------
    salt:
        Optional string mixed into the hash. Pass a different salt to
        rebalance the experiment (e.g. start a new "conditioning v2"
        cohort) without affecting the v1 attribution data.
    pct_conditioned:
        Fraction (0.0–1.0) of keys assigned to the conditioned bucket.
        Default 0.5 (the textbook A/B). Set lower to ramp slowly.
    """

    def __init__(self, *, salt: str = "v1", pct_conditioned: float = 0.5) -> None:
        if not 0.0 <= pct_conditioned <= 1.0:
            raise ValueError("pct_conditioned must be in [0, 1]")
        self.salt = salt
        self.pct_conditioned = pct_conditioned

    def decide(self, key: str) -> PartitionDecision:
        """Return the partition for ``key`` deterministically."""
        digest = hashlib.blake2b(
            f"{self.salt}::{key}".encode(),
            digest_size=8,
        ).hexdigest()
        # Convert first 8 hex to a [0, 1) fraction.
        fraction = int(digest, 16) / 0xFFFFFFFFFFFFFFFF
        bucket = "conditioned" if fraction < self.pct_conditioned else "unconditioned"
        return PartitionDecision(bucket=bucket, key=key, hash_hex=digest)

    def is_conditioned(self, key: str) -> bool:
        return self.decide(key).is_conditioned


# ── convenience for trade-context use ──────────────────────────────────


def trade_partition_key(*, account: str, contract_id: str) -> str:
    """Canonical key for the A/B partitioner at trade-decision time.

    Per-(account, contract_id) so the same Sibyl-side trade pair lands
    in the same bucket every time. Don't include side or timestamp —
    those vary per fill, and we want all trades on the same contract
    to share a bucket.
    """
    return f"{account}|{contract_id}"
