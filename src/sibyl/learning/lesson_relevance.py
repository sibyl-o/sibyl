"""Pick top-K lessons relevant to a (domain, regime) decision context.

The Phase 3 conditioning loop calls this at trade-decision time to
choose which lessons get pulled into the predictor's prompt or feature
set. The loop runs hot (once per scored candidate), so this module is
deliberately a *fast filter*, not a semantic search — embedding lookups
add latency we don't want on the trade path.

Scoring formula:

    score = confidence × recency_decay × regime_boost
          where recency_decay = exp(-age_days / 14)
                regime_boost  = 2.0 if regime matches, else 1.0

Lessons rarely carry an explicit ``regime_tag`` today, so the current
behavior is: score by recency × confidence with a 2× bump if the
operator (or a future synthesizer) tags a lesson with a matching
``detail.regime_tag``. Once Phase 3.6 starts emitting regime-tagged
synthesis lessons, the boost starts mattering.

Returns at most K lessons. Caller is expected to call this with K small
(default 5) to keep the prompt budget under control.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime

from sibyl.learning.lessons import Lesson, LessonsStore

logger = logging.getLogger(__name__)


# Lessons older than this don't make it into the prompt regardless of
# score — we want the model conditioned on currently-relevant context,
# not lessons from a previous regime.
DEFAULT_LOOKBACK_DAYS = 60

# How fast recency decay halves the score. 14 days = 1 half-life.
RECENCY_HALFLIFE_DAYS = 14.0


@dataclass(frozen=True)
class ScoredLesson:
    lesson: Lesson
    score: float

    def to_dict(self) -> dict:
        return {"lesson": self.lesson.to_dict(), "score": self.score}


def _regime_match(lesson: Lesson, regime: str | None) -> bool:
    """True iff the lesson's stored regime_tag matches the requested regime."""
    if regime is None:
        return False
    detail = lesson.detail or {}
    tag = detail.get("regime_tag")
    if tag and tag == regime:
        return True
    links = lesson.links or {}
    if links.get("regime_tag") == regime:
        return True
    return False


def _age_days(lesson: Lesson, now: datetime) -> float:
    if lesson.created_at is None:
        return float(DEFAULT_LOOKBACK_DAYS)  # treat unknown as fully decayed
    return max(0.0, (now - lesson.created_at).total_seconds() / 86400.0)


def _score(lesson: Lesson, *, regime: str | None, now: datetime) -> float:
    age = _age_days(lesson, now)
    # Real half-life: a lesson aged exactly RECENCY_HALFLIFE_DAYS scores
    # half as much as a fresh one. Without the ln(2), the constant
    # would be a 1/e-life — confusing name vs behavior.
    recency = math.exp(-age * math.log(2) / RECENCY_HALFLIFE_DAYS)
    confidence = lesson.confidence if lesson.confidence is not None else 0.5
    boost = 2.0 if _regime_match(lesson, regime) else 1.0
    return float(confidence * recency * boost)


def relevant_to(
    *,
    domain: str | None,
    regime: str | None = None,
    k: int = 5,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    store: LessonsStore | None = None,
    now: datetime | None = None,
) -> list[ScoredLesson]:
    """Return at most ``k`` lessons most relevant to ``(domain, regime)``.

    Filters:
    - Last ``lookback_days`` of lessons.
    - If ``domain`` is set: lessons in that domain OR ``domain="meta"``
      OR ``domain IS NULL`` (cross-domain wisdom shouldn't be hidden
      behind a per-domain wall).
    - Excludes superseded lessons.
    """
    store = store or LessonsStore()
    now = now or datetime.now(UTC)

    # Pull domain-specific lessons + meta-domain lessons in two passes.
    # list_recent's domain filter is exact-match so we can't OR them in
    # a single SQL hit; merge in Python.
    rows: list[Lesson] = []
    seen_ids: set[int] = set()

    if domain is not None:
        for lesson in store.list_recent(domain=domain, days=lookback_days, limit=200):
            if lesson.id not in seen_ids:
                rows.append(lesson)
                seen_ids.add(lesson.id)

    # Meta lessons are universally applicable.
    for lesson in store.list_recent(domain="meta", days=lookback_days, limit=200):
        if lesson.id not in seen_ids:
            rows.append(lesson)
            seen_ids.add(lesson.id)

    # Plus untagged lessons (domain IS NULL); list_recent passes domain
    # exactly so we can't filter for NULL through it. Pull a wider net
    # and filter ourselves.
    for lesson in store.list_recent(days=lookback_days, limit=500):
        if lesson.id in seen_ids:
            continue
        if lesson.domain is None:
            rows.append(lesson)
            seen_ids.add(lesson.id)

    if not rows:
        return []

    scored = [ScoredLesson(lesson=ll, score=_score(ll, regime=regime, now=now)) for ll in rows]
    scored.sort(key=lambda s: s.score, reverse=True)
    return scored[:k]
