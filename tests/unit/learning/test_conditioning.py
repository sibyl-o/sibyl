"""Tests for the conditioning surface — prompt formatter + A/B partitioner."""

from __future__ import annotations

from datetime import UTC, datetime

from sibyl.learning.conditioning import (
    DEFAULT_PROMPT_CHAR_BUDGET,
    ConditioningPartitioner,
    format_lessons_for_prompt,
    trade_partition_key,
)
from sibyl.learning.lesson_relevance import ScoredLesson
from sibyl.learning.lessons import Lesson


def _scored(id: int, summary: str, score: float = 1.0) -> ScoredLesson:
    return ScoredLesson(
        lesson=Lesson(
            id=id,
            created_at=datetime.now(UTC),
            source="auto:test",
            kind="manual",
            summary=summary,
            detail={},
        ),
        score=score,
    )


# ── format_lessons_for_prompt ─────────────────────────────────────────


class TestFormatLessons:
    def test_empty_returns_empty_string(self) -> None:
        assert format_lessons_for_prompt([]) == ""

    def test_renders_numbered_bullets(self) -> None:
        out = format_lessons_for_prompt(
            [
                _scored(1, "first lesson"),
                _scored(2, "second lesson"),
            ]
        )
        assert "Recent institutional lessons" in out
        assert "1. [#1] first lesson" in out
        assert "2. [#2] second lesson" in out

    def test_respects_char_budget_at_lesson_boundary(self) -> None:
        # Each lesson summary is ~70 chars including overhead. Budget
        # of 100 should cut after the first one (header + one bullet
        # already exceeds 100 with the second).
        long = "x" * 50
        out = format_lessons_for_prompt(
            [_scored(1, long), _scored(2, long), _scored(3, long)],
            char_budget=120,
        )
        # Output must include header + at most 1 lesson, never cut mid-line.
        assert "1. [#1]" in out
        assert "2. [#2]" not in out  # would push past budget

    def test_default_budget_is_2k(self) -> None:
        assert DEFAULT_PROMPT_CHAR_BUDGET == 2000


# ── ConditioningPartitioner ───────────────────────────────────────────


class TestPartitioner:
    def test_decisions_are_deterministic(self) -> None:
        p = ConditioningPartitioner()
        d1 = p.decide("paper:equities|AAPL")
        d2 = p.decide("paper:equities|AAPL")
        assert d1 == d2

    def test_different_keys_can_land_in_different_buckets(self) -> None:
        # Spread across many keys — some should be conditioned, some not.
        p = ConditioningPartitioner()
        buckets = {p.decide(f"x|{i}").bucket for i in range(100)}
        assert buckets == {"conditioned", "unconditioned"}

    def test_50_50_split_within_tolerance(self) -> None:
        p = ConditioningPartitioner(pct_conditioned=0.5)
        n = 5000
        n_cond = sum(1 for i in range(n) if p.is_conditioned(f"contract_{i}"))
        ratio = n_cond / n
        # 50% ± 3% on 5000 samples — plenty of headroom for the BLAKE2b draws.
        assert 0.47 < ratio < 0.53

    def test_pct_conditioned_zero_assigns_none(self) -> None:
        p = ConditioningPartitioner(pct_conditioned=0.0)
        assert all(not p.is_conditioned(f"k{i}") for i in range(50))

    def test_pct_conditioned_one_assigns_all(self) -> None:
        p = ConditioningPartitioner(pct_conditioned=1.0)
        assert all(p.is_conditioned(f"k{i}") for i in range(50))

    def test_salt_changes_assignments(self) -> None:
        v1 = ConditioningPartitioner(salt="v1")
        v2 = ConditioningPartitioner(salt="v2")
        # Different salts will reshuffle — at least some keys must
        # land in different buckets.
        diffs = sum(
            1 for i in range(200) if v1.is_conditioned(f"k{i}") != v2.is_conditioned(f"k{i}")
        )
        assert diffs > 0

    def test_invalid_pct_rejected(self) -> None:
        import pytest

        with pytest.raises(ValueError):
            ConditioningPartitioner(pct_conditioned=1.5)
        with pytest.raises(ValueError):
            ConditioningPartitioner(pct_conditioned=-0.1)


# ── trade_partition_key ───────────────────────────────────────────────


class TestTradePartitionKey:
    def test_combines_account_and_contract(self) -> None:
        assert trade_partition_key(account="paper:equities", contract_id="AAPL") == (
            "paper:equities|AAPL"
        )

    def test_different_accounts_isolate(self) -> None:
        # Same contract under paper vs live should be independent buckets.
        k_paper = trade_partition_key(account="paper:equities", contract_id="AAPL")
        k_live = trade_partition_key(account="live:equities-alpaca", contract_id="AAPL")
        assert k_paper != k_live
