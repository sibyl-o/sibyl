"""Focused unit tests for the AlphaFunnel per-domain breakdown (AD-13 / #578).

The broad funnel behaviour (stage counts, drop-offs, serialization) lives in
``test_alpha_funnel.py``. This file zeroes in on the D6 per-domain breakdown:
tournament runs + lessons bucketed by domain, untagged items folding into the
``""`` bucket, and the invariant that each stage's breakdown sums back to its
aggregate count.

Like its sibling, this suite uses local fakes for ResearchQueue + LessonsStore
so it never touches PG, and injects ``now`` for deterministic windowing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sibyl.monitoring.alpha_funnel import AlphaFunnel

NOW = datetime(2026, 4, 30, 12, 0, tzinfo=UTC)

# Stages that carry domain info and therefore appear in the breakdown.
_QUEUE_STAGES = (("hypothesis_tickets", "HYPOTHESIS"), ("tournament_runs", "TOURNAMENT_RUN"))
_LESSON_STAGES = (("auto_promotions", "auto_promotion"), ("auto_deprecations", "auto_deprecation"))


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


@dataclass
class _FakeTicket:
    kind: str
    created_at: datetime
    payload: dict | None = None  # domain lives in payload["domain"]


class _FakeQueue:
    def __init__(self, tickets: list[_FakeTicket] | None = None) -> None:
        self._tickets = tickets or []
        self.fail = False

    def list_tickets(
        self,
        *,
        status: str | None = None,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[_FakeTicket]:
        if self.fail:
            raise RuntimeError("simulated queue outage")
        return [t for t in self._tickets if kind is None or t.kind == kind][:limit]


@dataclass
class _FakeLesson:
    kind: str
    domain: str | None = None


class _FakeLessons:
    def __init__(self, lessons: list[_FakeLesson] | None = None) -> None:
        self._lessons = lessons or []
        self.fail = False

    def list_recent(
        self,
        *,
        kinds: list[str] | None = None,
        sources: list[str] | None = None,
        domain: str | None = None,
        days: int = 7,
        limit: int = 200,
        include_superseded: bool = False,
    ) -> list[_FakeLesson]:
        if self.fail:
            raise RuntimeError("simulated lessons outage")
        return [lesson for lesson in self._lessons if kinds is None or lesson.kind in kinds][:limit]


def _make(
    *,
    tickets: list[_FakeTicket] | None = None,
    lessons: list[_FakeLesson] | None = None,
    window_days: int = 7,
) -> AlphaFunnel:
    return AlphaFunnel(
        queue=_FakeQueue(tickets),
        lessons=_FakeLessons(lessons),
        scout_file=None,  # domain-agnostic; not part of the breakdown
        window_days=window_days,
        now=NOW,
    )


# ---------------------------------------------------------------------------
# Tournament runs bucketed by domain
# ---------------------------------------------------------------------------


class TestTournamentRunBreakdown:
    def test_buckets_by_domain(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=2), {"domain": "equities"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=3), {"domain": "crypto"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "nfl"}),
            ],
        )
        bd = funnel.report().breakdown["tournament_runs"]
        assert bd == {"equities": 2, "crypto": 1, "nfl": 1}

    def test_other_kinds_excluded_from_bucket(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"}),
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1), {"domain": "crypto"}),
                _FakeTicket("AUDIT", NOW - timedelta(days=1), {"domain": "crypto"}),
            ],
        )
        report = funnel.report()
        assert report.breakdown["tournament_runs"] == {"equities": 1}
        assert report.breakdown["hypothesis_tickets"] == {"crypto": 1}

    def test_out_of_window_runs_excluded(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"}),
                # 10 days old — outside the 7d window
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=10), {"domain": "equities"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=30), {"domain": "crypto"}),
            ],
            window_days=7,
        )
        assert funnel.report().breakdown["tournament_runs"] == {"equities": 1}


# ---------------------------------------------------------------------------
# Lessons bucketed by domain
# ---------------------------------------------------------------------------


class TestLessonBreakdown:
    def test_promotions_and_deprecations_bucketed(self) -> None:
        funnel = _make(
            lessons=[
                _FakeLesson("auto_promotion", domain="equities"),
                _FakeLesson("auto_promotion", domain="equities"),
                _FakeLesson("auto_promotion", domain="crypto"),
                _FakeLesson("auto_deprecation", domain="nfl"),
                _FakeLesson("manual", domain="equities"),  # other kind, ignored
            ],
        )
        report = funnel.report()
        assert report.breakdown["auto_promotions"] == {"equities": 2, "crypto": 1}
        assert report.breakdown["auto_deprecations"] == {"nfl": 1}


# ---------------------------------------------------------------------------
# Untagged → "" bucket
# ---------------------------------------------------------------------------


class TestUntaggedBucket:
    def test_queue_untagged_variants_fold_into_empty_string(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1), {"domain": "equities"}),
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1), {}),  # empty payload
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1), None),  # no payload
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1), {"domain": None}),  # null domain
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1), {"domain": ""}),  # blank domain
            ],
        )
        assert funnel.report().breakdown["hypothesis_tickets"] == {"equities": 1, "": 4}

    def test_lessons_untagged_fold_into_empty_string(self) -> None:
        funnel = _make(
            lessons=[
                _FakeLesson("auto_promotion", domain="crypto"),
                _FakeLesson("auto_promotion", domain=None),
                _FakeLesson("auto_promotion"),  # domain defaults to None
            ],
        )
        assert funnel.report().breakdown["auto_promotions"] == {"crypto": 1, "": 2}


# ---------------------------------------------------------------------------
# Breakdown sums to aggregate
# ---------------------------------------------------------------------------


class TestBreakdownSumsToAggregate:
    def test_every_domain_stage_sum_matches_its_count(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1), {"domain": "equities"}),
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=2), {}),  # untagged
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=2), {"domain": "crypto"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=3), {"domain": "crypto"}),
            ],
            lessons=[
                _FakeLesson("auto_promotion", domain="equities"),
                _FakeLesson("auto_promotion", domain=None),  # untagged
                _FakeLesson("auto_deprecation", domain="crypto"),
            ],
        )
        report = funnel.report()
        counts = {s.name: s.count for s in report.stages}
        for stage_name, _ in (*_QUEUE_STAGES, *_LESSON_STAGES):
            assert sum(report.breakdown[stage_name].values()) == counts[stage_name], stage_name

    def test_sum_holds_when_window_excludes_some_rows(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=2), {"domain": "crypto"}),
                # excluded by window — must not appear in count or breakdown
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=20), {"domain": "nfl"}),
            ],
            window_days=7,
        )
        report = funnel.report()
        stage_count = next(s.count for s in report.stages if s.name == "tournament_runs")
        assert stage_count == 2
        assert sum(report.breakdown["tournament_runs"].values()) == stage_count

    def test_zero_state_breakdowns_are_empty(self) -> None:
        report = _make().report()
        for stage_name, _ in (*_QUEUE_STAGES, *_LESSON_STAGES):
            assert report.breakdown[stage_name] == {}


# ---------------------------------------------------------------------------
# Shape + robustness
# ---------------------------------------------------------------------------


class TestBreakdownShapeAndRobustness:
    def test_scout_findings_has_no_breakdown_entry(self) -> None:
        # scout_findings is a domain-agnostic text file — no per-domain entry.
        report = _make().report()
        assert "scout_findings" not in report.breakdown
        for stage_name, _ in (*_QUEUE_STAGES, *_LESSON_STAGES):
            assert stage_name in report.breakdown

    def test_breakdown_round_trips_through_to_dict(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"})
            ],
            lessons=[_FakeLesson("auto_promotion", domain="crypto")],
        )
        report = funnel.report()
        d = funnel.to_dict(report)
        assert d["breakdown"] == report.breakdown
        assert d["breakdown"]["tournament_runs"] == {"equities": 1}
        assert d["breakdown"]["auto_promotions"] == {"crypto": 1}

    def test_queue_outage_yields_empty_breakdown(self) -> None:
        queue = _FakeQueue([_FakeTicket("TOURNAMENT_RUN", NOW, {"domain": "equities"})])
        queue.fail = True
        funnel = AlphaFunnel(queue=queue, lessons=_FakeLessons(), scout_file=None, now=NOW)
        report = funnel.report()
        assert report.breakdown["tournament_runs"] == {}
        assert report.breakdown["hypothesis_tickets"] == {}

    def test_lessons_outage_yields_empty_breakdown(self) -> None:
        lessons = _FakeLessons([_FakeLesson("auto_promotion", domain="equities")])
        lessons.fail = True
        funnel = AlphaFunnel(queue=_FakeQueue(), lessons=lessons, scout_file=None, now=NOW)
        report = funnel.report()
        assert report.breakdown["auto_promotions"] == {}
        assert report.breakdown["auto_deprecations"] == {}
