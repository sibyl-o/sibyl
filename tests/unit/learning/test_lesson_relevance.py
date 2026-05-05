"""Tests for relevant_to() — top-K lesson selection at decision time."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from sibyl.learning.lesson_relevance import (
    DEFAULT_LOOKBACK_DAYS,
    RECENCY_HALFLIFE_DAYS,
    ScoredLesson,
    _regime_match,
    _score,
    relevant_to,
)
from sibyl.learning.lessons import Lesson


def _lesson(
    *,
    id: int = 1,
    domain: str | None = "crypto",
    confidence: float | None = 0.8,
    created_at: datetime | None = None,
    detail: dict | None = None,
    links: dict | None = None,
) -> Lesson:
    return Lesson(
        id=id,
        created_at=created_at or datetime.now(UTC),
        source="auto:test",
        kind="manual",
        summary=f"lesson #{id}",
        detail=detail or {},
        domain=domain,
        links=links,
        confidence=confidence,
        superseded_by=None,
    )


# ── _regime_match ─────────────────────────────────────────────────────


class TestRegimeMatch:
    def test_detail_tag_matches(self) -> None:
        lesson = _lesson(detail={"regime_tag": "rth:weekday"})
        assert _regime_match(lesson, "rth:weekday") is True

    def test_links_tag_matches(self) -> None:
        lesson = _lesson(links={"regime_tag": "asia:weekend"})
        assert _regime_match(lesson, "asia:weekend") is True

    def test_no_tag_no_match(self) -> None:
        assert _regime_match(_lesson(), "rth:weekday") is False

    def test_none_regime_never_matches(self) -> None:
        lesson = _lesson(detail={"regime_tag": "rth:weekday"})
        assert _regime_match(lesson, None) is False


# ── _score ────────────────────────────────────────────────────────────


class TestScore:
    def test_recent_high_confidence_dominates(self) -> None:
        now = datetime.now(UTC)
        recent = _lesson(id=1, confidence=0.9, created_at=now)
        old = _lesson(id=2, confidence=0.9, created_at=now - timedelta(days=60))
        assert _score(recent, regime=None, now=now) > _score(old, regime=None, now=now)

    def test_regime_match_doubles(self) -> None:
        now = datetime.now(UTC)
        plain = _lesson(id=1, confidence=0.5, created_at=now)
        tagged = _lesson(id=2, confidence=0.5, created_at=now, detail={"regime_tag": "rth:weekday"})
        plain_score = _score(plain, regime="rth:weekday", now=now)
        tagged_score = _score(tagged, regime="rth:weekday", now=now)
        # Boost is 2.0 → tagged wins by 2x exactly.
        assert tagged_score == pytest.approx(plain_score * 2.0)

    def test_recency_decay_halflife(self) -> None:
        now = datetime.now(UTC)
        fresh = _lesson(id=1, confidence=1.0, created_at=now)
        one_halflife = _lesson(
            id=2,
            confidence=1.0,
            created_at=now - timedelta(days=RECENCY_HALFLIFE_DAYS),
        )
        # Half-life means the older score is ~half of the fresher one.
        assert _score(one_halflife, regime=None, now=now) == pytest.approx(
            _score(fresh, regime=None, now=now) * 0.5,
            rel=0.05,
        )

    def test_missing_confidence_defaults_to_half(self) -> None:
        now = datetime.now(UTC)
        lesson = _lesson(confidence=None, created_at=now)
        s = _score(lesson, regime=None, now=now)
        # confidence=0.5, recency=1.0, boost=1.0 → score=0.5
        assert s == pytest.approx(0.5)


# ── relevant_to ───────────────────────────────────────────────────────


class TestRelevantTo:
    def _make_store(self, lessons_by_domain: dict[str | None, list[Lesson]]) -> MagicMock:
        store = MagicMock()

        def list_recent(*, domain=None, days=7, limit=200, **_):
            if domain == "meta":
                return lessons_by_domain.get("meta", [])
            if domain is not None:
                return lessons_by_domain.get(domain, [])
            # No-domain query: return everything; relevant_to filters NULL.
            out: list[Lesson] = []
            for v in lessons_by_domain.values():
                out.extend(v)
            return out

        store.list_recent.side_effect = list_recent
        return store

    def test_returns_top_k_by_score(self) -> None:
        now = datetime.now(UTC)
        lessons = [
            _lesson(id=1, domain="crypto", confidence=0.9, created_at=now),
            _lesson(id=2, domain="crypto", confidence=0.5, created_at=now),
            _lesson(id=3, domain="crypto", confidence=0.7, created_at=now),
        ]
        store = self._make_store({"crypto": lessons})
        out = relevant_to(domain="crypto", k=2, store=store, now=now)
        assert len(out) == 2
        # Highest confidence wins under equal recency.
        assert out[0].lesson.id == 1
        assert out[1].lesson.id == 3

    def test_pulls_meta_domain_alongside(self) -> None:
        now = datetime.now(UTC)
        crypto = _lesson(id=1, domain="crypto", confidence=0.5, created_at=now)
        meta = _lesson(id=2, domain="meta", confidence=0.9, created_at=now)
        store = self._make_store({"crypto": [crypto], "meta": [meta]})
        out = relevant_to(domain="crypto", k=5, store=store, now=now)
        ids = [s.lesson.id for s in out]
        # Both should appear; meta with higher confidence ranks first.
        assert ids == [2, 1]

    def test_includes_null_domain_lessons(self) -> None:
        now = datetime.now(UTC)
        general = _lesson(id=99, domain=None, confidence=0.6, created_at=now)
        store = self._make_store({None: [general]})
        out = relevant_to(domain="crypto", k=5, store=store, now=now)
        assert any(s.lesson.id == 99 for s in out)

    def test_regime_match_promotes_lesson(self) -> None:
        now = datetime.now(UTC)
        plain = _lesson(id=1, domain="crypto", confidence=0.9, created_at=now)
        tagged = _lesson(
            id=2,
            domain="crypto",
            confidence=0.5,
            created_at=now,
            detail={"regime_tag": "asia:weekday"},
        )
        store = self._make_store({"crypto": [plain, tagged]})
        # Without regime: confidence wins.
        out = relevant_to(domain="crypto", regime=None, k=2, store=store, now=now)
        assert out[0].lesson.id == 1
        # With regime match: 0.5 × 2.0 = 1.0 > 0.9 → tagged wins.
        out = relevant_to(domain="crypto", regime="asia:weekday", k=2, store=store, now=now)
        assert out[0].lesson.id == 2

    def test_empty_store_returns_empty(self) -> None:
        out = relevant_to(domain="crypto", k=5, store=self._make_store({}))
        assert out == []

    def test_dedups_across_domain_and_meta_pulls(self) -> None:
        # Lesson appears in both crypto and meta lists (shouldn't ever
        # happen, but the merger has to be idempotent).
        now = datetime.now(UTC)
        same = _lesson(id=42, domain="crypto", confidence=0.7, created_at=now)
        store = self._make_store({"crypto": [same], "meta": [same]})
        out = relevant_to(domain="crypto", k=5, store=store, now=now)
        assert len([s for s in out if s.lesson.id == 42]) == 1


class TestScoredLesson:
    def test_to_dict_round_trips(self) -> None:
        now = datetime.now(UTC)
        s = ScoredLesson(lesson=_lesson(id=1, created_at=now), score=0.42)
        d = s.to_dict()
        assert d["score"] == 0.42
        assert d["lesson"]["id"] == 1


class TestModuleConstants:
    def test_lookback_default(self) -> None:
        assert DEFAULT_LOOKBACK_DAYS >= 30
