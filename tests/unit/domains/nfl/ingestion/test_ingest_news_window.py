"""News ingest must not stamp an article onto a week that ended before it was published.

The exhibit is real: devdb01's ``semantic_news`` held 66 rows stamped season 2024 week 1
that ESPN published on 2026-02-10..14, written by ``ingest_team(team, 2024, 1)`` from the
then-current feed. The week closes are real too (nflverse ``games.csv``). Both fixtures
and their provenance are in ``tests/fixtures/nfl_news_window/``.
"""

from __future__ import annotations

import csv
import hashlib
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from sibyl.domains.nfl.ingestion import ingest_news
from sibyl.domains.nfl.ingestion.ingest_news import (
    ESPN_NFL_RSS,
    NewsIngester,
    split_at_close,
    week_for_publish_time,
)

FIXTURES = Path(__file__).resolve().parents[4] / "fixtures" / "nfl_news_window"
EXHIBIT_SHA256 = "661c6a57e2577d46f456113bb303e170b033fc7a4c468403d3e87204fd285a08"
CLOSES_SHA256 = "7a054d4dacf4547cea575c7fc91b87894fa47d7ea60dad99cd12ebfdf460af43"
_ET = ZoneInfo("America/New_York")


def _read(name: str) -> list[dict[str, str]]:
    with (FIXTURES / name).open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _kickoff(gameday: str, gametime: str) -> datetime:
    """``games.kickoff`` as ingest_current_season.R builds it: Eastern wall time."""
    return datetime.strptime(f"{gameday} {gametime}", "%Y-%m-%d %H:%M").replace(tzinfo=_ET)


EXHIBIT = _read("semantic_news_exhibit.csv")
CLOSES = {
    (int(r["season"]), int(r["week"])): (
        r["game_type"],
        _kickoff(r["last_gameday"], r["last_gametime"]),
    )
    for r in _read("week_closes.csv")
}


def _articles() -> list[dict[str, Any]]:
    """The exhibit's 17 distinct articles, shaped as ``_fetch_feed`` returns them.

    Bodies were not committed, so ``body`` is empty; matching on the headline alone
    accepts fewer teams than the real ingest did, which no assertion below depends on.
    """
    seen: dict[str, dict[str, Any]] = {}
    for r in EXHIBIT:
        seen.setdefault(
            r["headline"],
            {
                "headline": r["headline"],
                "body": "",
                "published_at": datetime.fromisoformat(r["published_at"]),
                "source": "espn",
                "link": "",
            },
        )
    return list(seen.values())


class _ScheduleDB:
    """Answers the two schedule queries from the fixture's real closes; records inserts."""

    def __init__(self) -> None:
        self.inserted: list[dict[str, Any]] = []

    def fetch_one(self, query: str, params: tuple[Any, ...]) -> tuple[Any, ...]:
        assert "MAX(kickoff)" in query and "FROM games" in query
        close = CLOSES.get((params[0], params[1]))
        return (close[1] if close else None,)  # MAX over no rows is one NULL row

    def fetch_all(self, query: str, params: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        assert "game_type = 'REG'" in query and "GROUP BY week" in query
        (season,) = params
        return [
            (week, close)
            for (s, week), (game_type, close) in sorted(CLOSES.items())
            if s == season and game_type == "REG"
        ]

    def execute(self, query: str, row: dict[str, Any]) -> None:
        assert "INSERT INTO semantic_news" in query
        self.inserted.append(row)


@pytest.fixture
def ingester(monkeypatch: pytest.MonkeyPatch) -> NewsIngester:
    """An ingester on the fake schedule whose general feed serves the exhibit."""
    fetched: list[str] = []

    async def fake_fetch(self: NewsIngester, url: str) -> list[dict[str, Any]]:
        fetched.append(url)
        return _articles() if url == ESPN_NFL_RSS else []

    monkeypatch.setattr(NewsIngester, "_fetch_feed", fake_fetch)
    ing = NewsIngester(db=_ScheduleDB())
    ing.fetched = fetched  # type: ignore[attr-defined]
    return ing


def _matched(ing: NewsIngester, team: str) -> list[dict[str, Any]]:
    return [
        a
        for a in _articles()
        if ing._map_team_from_article(a["headline"], a["body"], target_team=team)
    ]


def test_the_fixtures_are_the_extracted_bytes() -> None:
    assert (
        hashlib.sha256((FIXTURES / "semantic_news_exhibit.csv").read_bytes()).hexdigest()
        == EXHIBIT_SHA256
    )
    assert hashlib.sha256((FIXTURES / "week_closes.csv").read_bytes()).hexdigest() == CLOSES_SHA256
    assert len(EXHIBIT) == 66
    assert {(r["season"], r["week"]) for r in EXHIBIT} == {("2024", "1")}
    assert len(_articles()) == 17


class TestTheWindow:
    def test_every_exhibit_row_was_published_after_its_week_closed(self) -> None:
        rows = [{"published_at": datetime.fromisoformat(r["published_at"])} for r in EXHIBIT]
        week1_2024 = CLOSES[(2024, 1)][1]  # 2024_01_NYJ_SF, Mon 2024-09-09 20:15 ET
        assert week1_2024.astimezone(ZoneInfo("UTC")).isoformat() == "2024-09-10T00:15:00+00:00"
        kept, late = split_at_close(rows, week1_2024)
        assert (len(kept), len(late)) == (0, 66)

    def test_the_super_bowl_week_closed_before_the_exhibit_too(self) -> None:
        rows = [{"published_at": datetime.fromisoformat(r["published_at"])} for r in EXHIBIT]
        kept, late = split_at_close(rows, CLOSES[(2025, 22)][1])  # 2026-02-08 18:30 ET
        assert (len(kept), len(late)) == (0, 66)

    def test_the_coming_week_keeps_them(self) -> None:
        rows = [{"published_at": datetime.fromisoformat(r["published_at"])} for r in EXHIBIT]
        kept, late = split_at_close(rows, CLOSES[(2026, 1)][1])  # 2026_01_DEN_KC, 2026-09-14
        assert (len(kept), len(late)) == (66, 0)

    def test_a_week_owns_its_own_close(self) -> None:
        closes = [(week, close) for (s, week), (_, close) in CLOSES.items() if s == 2024]
        assert len(closes) == 18
        for week, close in closes:
            assert week_for_publish_time(close, closes) == week
        # After the last regular-season kickoff (2024_18_MIN_DET): no week.
        assert (
            week_for_publish_time(datetime.fromisoformat(EXHIBIT[0]["published_at"]), closes)
            is None
        )

    def test_off_season_news_belongs_to_week_one(self) -> None:
        closes_2026 = [(week, close) for (s, week), (_, close) in CLOSES.items() if s == 2026]
        assert (
            week_for_publish_time(datetime.fromisoformat(EXHIBIT[0]["published_at"]), closes_2026)
            == 1
        )


class TestTheBoundary:
    """The window's edges, on the fixture's real closes.

    The publish instants here are constructed: a real close, one second after it, or a real
    weekday after a real Monday-night kickoff. Every other test uses the exhibit's February
    2026 times, which sit more than 40 hours from any close, so without these pins a grace
    period after the close (the old code's ``MAX(kickoff::date) + 1 day`` bound included)
    would pass the whole module.
    """

    #: A real exhibit headline that names New England, so the matcher accepts it for NE.
    HEADLINE = "Source: Patriots to move DC Williams to new role"

    def _closes(self, season: int) -> list[tuple[int, datetime]]:
        return [(week, close) for (s, week), (_, close) in CLOSES.items() if s == season]

    def _feed(self, monkeypatch: pytest.MonkeyPatch, published_at: datetime) -> NewsIngester:
        assert self.HEADLINE in {r["headline"] for r in EXHIBIT}
        article = {
            "headline": self.HEADLINE,
            "body": "",
            "published_at": published_at,
            "source": "espn",
            "link": "",
        }

        async def one_article(self: NewsIngester, url: str) -> list[dict[str, Any]]:
            return [dict(article)] if url == ESPN_NFL_RSS else []

        monkeypatch.setattr(NewsIngester, "_fetch_feed", one_article)
        return NewsIngester(db=_ScheduleDB())

    def test_a_close_is_its_own_week_and_one_second_later_is_the_next(self) -> None:
        close = CLOSES[(2024, 1)][1]  # 2024_01_NYJ_SF, Mon 2024-09-09 20:15 ET
        assert week_for_publish_time(close, self._closes(2024)) == 1
        assert week_for_publish_time(close + timedelta(seconds=1), self._closes(2024)) == 2

    def test_tuesday_after_monday_night_is_the_next_week(self) -> None:
        # Noon ET the day after 2024 week 1's last kickoff. The old backfill window ran to
        # midnight UTC after that kickoff's date and filed this under week 1.
        tuesday = datetime(2024, 9, 10, 12, 0, tzinfo=_ET)
        assert week_for_publish_time(tuesday, self._closes(2024)) == 2

    def test_split_keeps_the_close_and_marks_one_second_later_late(self) -> None:
        close = CLOSES[(2024, 1)][1]
        at_close = {"published_at": close}
        after = {"published_at": close + timedelta(seconds=1)}
        assert split_at_close([at_close, after], close) == ([at_close], [after])

    async def test_ingest_team_refuses_one_second_after_a_past_close(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 2026 week 1 closed at 2026_01_DEN_KC (Mon 2026-09-14 20:15 ET).
        ing = self._feed(monkeypatch, CLOSES[(2026, 1)][1] + timedelta(seconds=1))
        assert await ing.ingest_team("NE", 2026, 1) == 0
        assert ing.db.inserted == []  # type: ignore[union-attr]

    async def test_ingest_team_keeps_an_article_at_the_close(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ing = self._feed(monkeypatch, CLOSES[(2026, 1)][1])
        assert await ing.ingest_team("NE", 2026, 1) == 1
        rows = ing.db.inserted  # type: ignore[union-attr]
        assert [(r["team"], r["season"], r["week"]) for r in rows] == [("NE", 2026, 1)]

    async def test_backfill_files_one_second_after_a_close_under_the_next_week(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ing = self._feed(monkeypatch, CLOSES[(2026, 1)][1] + timedelta(seconds=1))
        assert await ing.backfill(2026) == 1
        rows = ing.db.inserted  # type: ignore[union-attr]
        assert [(r["season"], r["week"]) for r in rows] == [(2026, 2)]


class TestIngestTeam:
    async def test_a_past_week_stores_nothing_from_todays_feed(
        self, ingester: NewsIngester, caplog: pytest.LogCaptureFixture
    ) -> None:
        teams = sorted({r["team"] for r in EXHIBIT})
        assert len(teams) == 10
        with caplog.at_level(logging.WARNING, logger=ingest_news.__name__):
            stored = [await ingester.ingest_team(team, 2024, 1) for team in teams]
        assert stored == [0] * len(teams)
        assert ingester.db.inserted == []  # type: ignore[union-attr]
        # Not vacuous: the matcher accepted articles, and the window refused each of them.
        matched = {team: len(_matched(ingester, team)) for team in teams}
        assert matched["NE"] > 0
        late = [
            r.getMessage()
            for r in caplog.records
            if "after the week's last kickoff" in r.getMessage()
        ]
        assert len(late) == sum(1 for n in matched.values() if n)
        assert any(f"skipped {matched['NE']} of {matched['NE']} NE" in m for m in late)

    async def test_the_current_week_still_stores(self, ingester: NewsIngester) -> None:
        stored = await ingester.ingest_team("NE", 2026, 1)
        matched = _matched(ingester, "NE")
        assert stored == len(matched) > 0
        rows = ingester.db.inserted  # type: ignore[union-attr]
        assert {(r["team"], r["season"], r["week"]) for r in rows} == {("NE", 2026, 1)}
        assert sorted(r["headline"] for r in rows) == sorted(a["headline"] for a in matched)

    async def test_a_week_the_schedule_cannot_place_is_refused_before_fetching(
        self, ingester: NewsIngester, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger=ingest_news.__name__):
            assert await ingester.ingest_team("NE", 2027, 1) == 0
        assert ingester.fetched == []  # type: ignore[attr-defined]
        assert "no kickoff on the schedule" in caplog.text

    async def test_a_naive_kickoff_is_not_a_window(
        self, ingester: NewsIngester, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # timestamp WITHOUT time zone would hand back a naive datetime; it cannot be
        # ordered against an article's UTC instant, so the week is refused, not guessed.
        naive = CLOSES[(2026, 1)][1].replace(tzinfo=None)
        monkeypatch.setattr(ingester.db, "fetch_one", lambda query, params: (naive,))
        assert await ingester.ingest_team("NE", 2026, 1) == 0
        assert ingester.fetched == []  # type: ignore[attr-defined]

    async def test_no_database_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def must_not_fetch(self: NewsIngester, url: str) -> list[dict[str, Any]]:
            raise AssertionError("fetched without a schedule")

        monkeypatch.setattr(NewsIngester, "_fetch_feed", must_not_fetch)
        assert await NewsIngester(db=None).ingest_team("NE", 2026, 1) == 0


class TestBackfill:
    async def test_a_past_season_gets_nothing(
        self, ingester: NewsIngester, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Before 2026-10-25 every one of these fell back to week 1 of 2024.
        with caplog.at_level(logging.WARNING, logger=ingest_news.__name__):
            assert await ingester.backfill(2024) == 0
        assert ingester.db.inserted == []  # type: ignore[union-attr]
        assert "skipped 17 of 17 articles published after season 2024's last" in caplog.text

    async def test_the_coming_season_files_them_under_week_one(
        self, ingester: NewsIngester
    ) -> None:
        stored = await ingester.backfill(2026)
        rows = ingester.db.inserted  # type: ignore[union-attr]
        assert stored == len(rows) > 0
        assert {(r["season"], r["week"]) for r in rows} == {(2026, 1)}

    async def test_a_weeks_filter_skips_articles_of_other_weeks(
        self, ingester: NewsIngester
    ) -> None:
        assert await ingester.backfill(2026, weeks=[2]) == 0
        assert ingester.db.inserted == []  # type: ignore[union-attr]

    async def test_no_schedule_refuses(
        self, ingester: NewsIngester, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger=ingest_news.__name__):
            assert await ingester.backfill(2027) == 0
        assert "no regular-season kickoff on the schedule" in caplog.text
