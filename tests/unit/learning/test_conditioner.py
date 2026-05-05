"""Tests for LessonConditioner — the one-call wiring surface for predictors."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from sibyl.learning.conditioner import (
    ENV_TOGGLE,
    ConditioningContext,
    LessonConditioner,
)
from sibyl.learning.conditioning import ConditioningPartitioner
from sibyl.learning.lesson_relevance import ScoredLesson
from sibyl.learning.lessons import Lesson


def _scored(id: int, summary: str = "x") -> ScoredLesson:
    return ScoredLesson(
        lesson=Lesson(
            id=id,
            created_at=datetime.now(UTC),
            source="auto:test",
            kind="manual",
            summary=summary,
            detail={},
        ),
        score=1.0,
    )


@pytest.fixture
def env_on(monkeypatch):
    monkeypatch.setenv(ENV_TOGGLE, "1")


@pytest.fixture
def env_off(monkeypatch):
    monkeypatch.delenv(ENV_TOGGLE, raising=False)


# ── env gate ──────────────────────────────────────────────────────────


class TestEnvGate:
    def test_off_returns_unconditioned_regardless_of_bucket(self, env_off) -> None:
        cond = LessonConditioner(partitioner=ConditioningPartitioner(pct_conditioned=1.0))
        ctx = cond.context_for(domain="crypto", account="paper:x", contract_id="AAPL")
        assert ctx.is_conditioned is False
        assert ctx.bucket == "unconditioned"
        assert ctx.lessons == []

    def test_on_uses_partitioner_decision(self, env_on) -> None:
        # pct=1.0 forces conditioned.
        with patch("sibyl.learning.conditioner.relevant_to") as rel:
            rel.return_value = [_scored(1)]
            cond = LessonConditioner(partitioner=ConditioningPartitioner(pct_conditioned=1.0))
            ctx = cond.context_for(domain="crypto", account="paper:x", contract_id="AAPL")
        assert ctx.is_conditioned is True
        assert ctx.bucket == "conditioned"
        assert ctx.active_lesson_ids == [1]


# ── conditioned path ──────────────────────────────────────────────────


class TestConditionedPath:
    def test_lessons_text_includes_summaries(self, env_on) -> None:
        with patch("sibyl.learning.conditioner.relevant_to") as rel:
            rel.return_value = [_scored(11, "first lesson"), _scored(22, "second lesson")]
            cond = LessonConditioner(partitioner=ConditioningPartitioner(pct_conditioned=1.0))
            ctx = cond.context_for(domain="crypto", account="paper:x", contract_id="AAPL")
        assert "first lesson" in ctx.lessons_text
        assert "[#11]" in ctx.lessons_text
        assert "[#22]" in ctx.lessons_text

    def test_active_lesson_ids_match_scored_ids(self, env_on) -> None:
        with patch("sibyl.learning.conditioner.relevant_to") as rel:
            rel.return_value = [_scored(7), _scored(8), _scored(9)]
            cond = LessonConditioner(partitioner=ConditioningPartitioner(pct_conditioned=1.0))
            ctx = cond.context_for(domain="x", account="a", contract_id="c")
        assert ctx.active_lesson_ids == [7, 8, 9]

    def test_passes_regime_to_relevant_to(self, env_on) -> None:
        with patch("sibyl.learning.conditioner.relevant_to") as rel:
            rel.return_value = []
            cond = LessonConditioner(partitioner=ConditioningPartitioner(pct_conditioned=1.0))
            cond.context_for(
                domain="crypto",
                account="paper:x",
                contract_id="AAPL",
                regime="asia:weekday",
            )
        kwargs = rel.call_args.kwargs
        assert kwargs["regime"] == "asia:weekday"
        assert kwargs["k"] == 5  # default

    def test_custom_k_propagates(self, env_on) -> None:
        with patch("sibyl.learning.conditioner.relevant_to") as rel:
            rel.return_value = []
            cond = LessonConditioner(
                partitioner=ConditioningPartitioner(pct_conditioned=1.0),
                k=10,
            )
            cond.context_for(domain="x", account="a", contract_id="c")
        assert rel.call_args.kwargs["k"] == 10


# ── unconditioned path ────────────────────────────────────────────────


class TestUnconditionedPath:
    def test_skips_relevance_lookup(self, env_on) -> None:
        # pct=0.0 forces unconditioned.
        with patch("sibyl.learning.conditioner.relevant_to") as rel:
            cond = LessonConditioner(partitioner=ConditioningPartitioner(pct_conditioned=0.0))
            ctx = cond.context_for(domain="x", account="a", contract_id="c")
        assert ctx.is_conditioned is False
        rel.assert_not_called()  # hot-path optimization

    def test_partition_key_always_set(self, env_on) -> None:
        cond = LessonConditioner(partitioner=ConditioningPartitioner(pct_conditioned=0.0))
        ctx = cond.context_for(domain="x", account="paper:x", contract_id="AAPL")
        assert ctx.partition_key == "paper:x|AAPL"


# ── error fallback ────────────────────────────────────────────────────


class TestErrorFallback:
    def test_relevance_failure_falls_back_to_unconditioned(self, env_on) -> None:
        with patch("sibyl.learning.conditioner.relevant_to") as rel:
            rel.side_effect = RuntimeError("db down")
            cond = LessonConditioner(partitioner=ConditioningPartitioner(pct_conditioned=1.0))
            ctx = cond.context_for(domain="x", account="a", contract_id="c")
        # Predictor still gets a sane answer even if the lesson lookup blew up.
        assert ctx.is_conditioned is False
        assert ctx.bucket == "unconditioned"


# ── ConditioningContext serialization ─────────────────────────────────


class TestContextSerialization:
    def test_to_dict_shape(self) -> None:
        ctx = ConditioningContext(
            is_conditioned=True,
            lessons=[_scored(42)],
            lessons_text="text",
            bucket="conditioned",
            partition_key="paper:x|AAPL",
        )
        d = ctx.to_dict()
        assert d["is_conditioned"] is True
        assert d["bucket"] == "conditioned"
        assert d["active_lesson_ids"] == [42]
        assert d["lessons_text_chars"] == 4
        assert d["partition_key"] == "paper:x|AAPL"

    def test_active_lesson_ids_empty_when_no_lessons(self) -> None:
        ctx = ConditioningContext(is_conditioned=False)
        assert ctx.active_lesson_ids == []
