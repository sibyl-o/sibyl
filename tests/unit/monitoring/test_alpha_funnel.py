"""Unit tests for AlphaFunnel.

Uses fakes for ResearchQueue + LessonsStore so the suite never touches
PG. The scout-pending.md path is also injectable via tmp_path.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.monitoring.alpha_funnel import (
    AlphaFunnel,
    FunnelReport,
    FunnelStage,
    _count_scout_entries,
)

NOW = datetime(2026, 4, 30, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


@dataclass
class _FakeTicket:
    kind: str
    created_at: datetime
    payload: dict | None = None  # D6: domain lives in payload["domain"]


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
    domain: str | None = None  # D6: per-domain breakdown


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


# ---------------------------------------------------------------------------
# _count_scout_entries
# ---------------------------------------------------------------------------


class TestCountScoutEntries:
    def test_empty(self) -> None:
        assert _count_scout_entries("") == 0

    def test_dash_bullet_links(self) -> None:
        text = """\
# Pending review

- [Paper one](https://arxiv.org/abs/1)
- [Paper two](https://example.com/x)
- [Paper three](https://github.com/x/y)
"""
        assert _count_scout_entries(text) == 3

    def test_star_bullet_links(self) -> None:
        text = """\
* [Paper](https://arxiv.org/abs/1)
* [Paper2](https://arxiv.org/abs/2)
"""
        assert _count_scout_entries(text) == 2

    def test_does_not_count_plain_text_lines(self) -> None:
        text = "Some intro\nLine without bullet\n"
        assert _count_scout_entries(text) == 0


# ---------------------------------------------------------------------------
# Stage counts
# ---------------------------------------------------------------------------


def _make(
    *,
    tickets: list[_FakeTicket] | None = None,
    lessons: list[_FakeLesson] | None = None,
    scout_text: str | None = None,
    tmp_path: Path | None = None,
    window_days: int = 7,
) -> AlphaFunnel:
    scout_path = None
    if scout_text is not None and tmp_path is not None:
        scout_path = tmp_path / "scout-pending.md"
        scout_path.write_text(scout_text)
    return AlphaFunnel(
        queue=_FakeQueue(tickets),
        lessons=_FakeLessons(lessons),
        scout_file=scout_path,
        window_days=window_days,
        now=NOW,
    )


class TestStageCounts:
    def test_zero_state(self) -> None:
        funnel = _make()
        report = funnel.report()
        for s in report.stages:
            assert s.count == 0

    def test_counts_each_stage(self, tmp_path: Path) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1)),
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=2)),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1)),
                _FakeTicket("AUDIT", NOW - timedelta(days=1)),  # other kind, ignored
            ],
            lessons=[
                _FakeLesson("auto_promotion"),
                _FakeLesson("auto_deprecation"),
                _FakeLesson("manual"),  # other kind, ignored
            ],
            scout_text="- [a](https://x.com)\n- [b](https://y.com)\n",
            tmp_path=tmp_path,
        )
        report = funnel.report()
        by_name = {s.name: s.count for s in report.stages}
        assert by_name["scout_findings"] == 2
        assert by_name["hypothesis_tickets"] == 2
        assert by_name["tournament_runs"] == 1
        assert by_name["auto_promotions"] == 1
        assert by_name["auto_deprecations"] == 1

    def test_excludes_tickets_outside_window(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1)),
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=15)),  # outside
            ],
            window_days=7,
        )
        report = funnel.report()
        by_name = {s.name: s.count for s in report.stages}
        assert by_name["hypothesis_tickets"] == 1


# ---------------------------------------------------------------------------
# Drop-off ratios
# ---------------------------------------------------------------------------


class TestDropOffs:
    def test_zero_findings_means_none_ratio(self) -> None:
        funnel = _make()
        report = funnel.report()
        assert report.drop_offs["scout_to_hypothesis"] is None

    def test_basic_conversion_ratios(self, tmp_path: Path) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1)),
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1)),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1)),
            ],
            lessons=[
                _FakeLesson("auto_promotion"),
            ],
            scout_text="- [a](https://x.com)\n- [b](https://y.com)\n- [c](https://z.com)\n- [d](https://w.com)\n",
            tmp_path=tmp_path,
        )
        report = funnel.report()
        # 4 scout, 2 hypothesis, 1 tournament, 1 promotion
        assert report.drop_offs["scout_to_hypothesis"] == pytest.approx(2 / 4)
        assert report.drop_offs["hypothesis_to_tournament"] == pytest.approx(1 / 2)
        assert report.drop_offs["tournament_to_promotion"] == pytest.approx(1 / 1)

    def test_ratio_clamped_to_one(self, tmp_path: Path) -> None:
        # Window-mismatch artifact: 1 tournament run promoted 4 candidates
        # that had been queued from prior runs. Pre-fix this rendered as
        # 400% on the dashboard. Now clamps to 100%.
        funnel = _make(
            tickets=[
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1)),
            ],
            lessons=[
                _FakeLesson("auto_promotion"),
                _FakeLesson("auto_promotion"),
                _FakeLesson("auto_promotion"),
                _FakeLesson("auto_promotion"),
            ],
            tmp_path=tmp_path,
        )
        report = funnel.report()
        # 4 promotions / 1 tournament run = 4.0 raw, clamped to 1.0
        assert report.drop_offs["tournament_to_promotion"] == pytest.approx(1.0)

    def test_overall_conversion(self, tmp_path: Path) -> None:
        funnel = _make(
            scout_text="- [a](https://x.com)\n" * 10,
            tmp_path=tmp_path,
            lessons=[_FakeLesson("auto_promotion")],
        )
        report = funnel.report()
        assert report.overall_conversion == pytest.approx(1 / 10)

    def test_overall_conversion_none_when_no_scout(self) -> None:
        funnel = _make(lessons=[_FakeLesson("auto_promotion")])
        assert funnel.report().overall_conversion is None


# ---------------------------------------------------------------------------
# Robustness
# ---------------------------------------------------------------------------


class TestRobustness:
    def test_queue_outage_yields_zero(self) -> None:
        queue = _FakeQueue()
        queue.fail = True
        funnel = AlphaFunnel(
            queue=queue,
            lessons=_FakeLessons(),
            scout_file=None,
            now=NOW,
        )
        report = funnel.report()
        for s in report.stages:
            if s.name in ("hypothesis_tickets", "tournament_runs"):
                assert s.count == 0

    def test_lessons_outage_yields_zero(self) -> None:
        lessons = _FakeLessons()
        lessons.fail = True
        funnel = AlphaFunnel(
            queue=_FakeQueue(),
            lessons=lessons,
            scout_file=None,
            now=NOW,
        )
        report = funnel.report()
        for s in report.stages:
            if s.name in ("auto_promotions", "auto_deprecations"):
                assert s.count == 0

    def test_missing_scout_file(self) -> None:
        funnel = AlphaFunnel(
            queue=_FakeQueue(),
            lessons=_FakeLessons(),
            scout_file=Path("/tmp/nonexistent-scout-file.md"),
            now=NOW,
        )
        report = funnel.report()
        scout_count = next(s.count for s in report.stages if s.name == "scout_findings")
        assert scout_count == 0


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


class TestSerialization:
    def test_to_dict_shape(self, tmp_path: Path) -> None:
        funnel = _make(
            tickets=[_FakeTicket("HYPOTHESIS", NOW - timedelta(days=1))],
            lessons=[_FakeLesson("auto_promotion")],
            scout_text="- [a](https://x.com)\n",
            tmp_path=tmp_path,
        )
        report = funnel.report()
        d = funnel.to_dict(report)
        assert d["window_days"] == 7
        assert isinstance(d["stages"], list)
        assert len(d["stages"]) == 5
        assert all("name" in s and "count" in s and "label" in s for s in d["stages"])
        assert "drop_offs" in d
        assert "overall_conversion" in d
        assert "total_promotions" in d


# ---------------------------------------------------------------------------
# Dataclass shape
# ---------------------------------------------------------------------------


class TestDataclasses:
    def test_funnel_stage_frozen(self) -> None:
        s = FunnelStage("x", 1, "X")
        with pytest.raises(Exception):
            s.count = 99  # type: ignore[misc]

    def test_funnel_report_total_promotions(self) -> None:
        report = FunnelReport(
            window_days=7,
            stages=[
                FunnelStage("scout_findings", 0, "x"),
                FunnelStage("auto_promotions", 5, "x"),
            ],
        )
        assert report.total_promotions == 5


# ---------------------------------------------------------------------------
# D6: per-domain breakdown
# ---------------------------------------------------------------------------


class TestPerDomainBreakdown:
    def test_breakdown_key_present(self) -> None:
        report = _make().report()
        assert isinstance(report.breakdown, dict)
        # Domain-carrying stages have an entry; scout_findings does not.
        assert "tournament_runs" in report.breakdown
        assert "hypothesis_tickets" in report.breakdown
        assert "scout_findings" not in report.breakdown

    def test_tournament_runs_bucketed_by_domain(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=2), {"domain": "crypto"}),
                # outside the 7d window — excluded
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=10), {"domain": "equities"}),
            ],
            window_days=7,
        )
        bd = funnel.report().breakdown["tournament_runs"]
        assert bd == {"equities": 2, "crypto": 1}

    def test_hypothesis_untagged_bucketed_empty_string(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1), {"domain": "nfl"}),
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1), {}),  # no domain
                _FakeTicket("HYPOTHESIS", NOW - timedelta(days=1), None),  # no payload
            ],
            window_days=7,
        )
        bd = funnel.report().breakdown["hypothesis_tickets"]
        assert bd == {"nfl": 1, "": 2}

    def test_lessons_bucketed_by_domain(self) -> None:
        funnel = _make(
            lessons=[
                _FakeLesson("auto_promotion", domain="equities"),
                _FakeLesson("auto_promotion", domain="crypto"),
                _FakeLesson("auto_deprecation", domain="equities"),
                _FakeLesson("auto_deprecation", domain=None),
            ],
        )
        report = funnel.report()
        assert report.breakdown["auto_promotions"] == {"equities": 1, "crypto": 1}
        assert report.breakdown["auto_deprecations"] == {"equities": 1, "": 1}

    def test_breakdown_sums_match_stage_counts(self) -> None:
        """The per-domain breakdown for a stage must sum to that stage's count."""
        funnel = _make(
            tickets=[
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=2), {"domain": "crypto"}),
            ],
            window_days=7,
        )
        report = funnel.report()
        stage_count = next(s.count for s in report.stages if s.name == "tournament_runs")
        assert sum(report.breakdown["tournament_runs"].values()) == stage_count

    def test_to_dict_includes_breakdown(self) -> None:
        funnel = _make(
            tickets=[
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"})
            ],
        )
        d = funnel.to_dict(funnel.report())
        assert "breakdown" in d
        assert d["breakdown"]["tournament_runs"] == {"equities": 1}

    def test_aggregate_counts_unchanged_by_breakdown(self) -> None:
        """Adding the breakdown must not change the existing aggregate stage counts."""
        funnel = _make(
            tickets=[
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=1), {"domain": "equities"}),
                _FakeTicket("TOURNAMENT_RUN", NOW - timedelta(days=2), {"domain": "crypto"}),
            ],
            window_days=7,
        )
        report = funnel.report()
        assert next(s.count for s in report.stages if s.name == "tournament_runs") == 2

    def test_queue_outage_yields_empty_breakdown(self) -> None:
        """A queue failure must not crash the breakdown — returns {}."""
        funnel = _make(tickets=[])
        funnel._get_queue().fail = True  # type: ignore[attr-defined]
        report = funnel.report()
        assert report.breakdown["tournament_runs"] == {}
