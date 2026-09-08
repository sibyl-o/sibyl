"""`mlb_games.game_date` is the game's LOCAL calendar day, and two writers must agree.

Kalshi addresses an MLB game by an ET civil date and a start time
(``KXMLBGAME-{YY}{MON}{DD}{HHMM}{AWAY}{HOME}-{TEAM}``), and the settler joins
``(game_date, home_team, away_team)`` on that date. So the stored day has to be
the day the game was played locally, not the day its first pitch falls on in UTC.

Two writers produce that column and they disagreed:

* ``domains/mlb/data/fetcher.py:167-186`` prefers statsapi's ``officialDate``. It
  made exactly this correction on 2026-07-24 (P0-3a) and its comment spells out
  the consequence of not doing so.
* ``domains/mlb/ingestion/ingest_games.R`` took ``as.Date(game_date)``, where
  baseballr's ``game_date`` is the UTC instant as a **character** string
  (``"2026-09-06T00:10:00Z"``), so the cast truncated the string to the UTC day.
  It runs daily at 10:00 UTC and does DELETE-season-then-insert, which made it the
  last writer every day. **A fix on one of two writers is not a fix.**

Measured before the change, on the live database and against statsapi:

* baseballr's schedule carries BOTH ``game_date`` (the UTC instant) and
  ``official_date`` (``"2026-09-05"``). The correct field was present and unused.
* Of the 15 games on 2026-09-05, three had a UTC day different from their official
  date, and all three sat in ``mlb_games`` under 2026-09-06.
* Season 2026 holds 2,430 rows; 1,283 MLB predictions are already settled in the
  append-only ledger.

The failure is not a quiet miss. In a series the shifted row matches the PREVIOUS
NIGHT'S game between the same two teams, so a real-looking outcome is written.
Verified against statsapi: ``KXMLBGAME-26AUG052140DETSEA-DET`` is recorded in the
ledger as a Detroit win. Detroit won on 2026-08-04; Seattle won on 2026-08-05.

That direction is the reason this ranks where it does: a wrong outcome in an
append-only ledger is silencing — it has no error, no NaN and no log line, and it
becomes the ground truth a correct model is then scored against.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

R_INGEST = (
    Path(__file__).resolve().parents[4]
    / "src"
    / "sibyl"
    / "domains"
    / "mlb"
    / "ingestion"
    / "ingest_games.R"
)


@pytest.fixture(scope="module")
def r_source() -> str:
    assert R_INGEST.is_file(), f"missing {R_INGEST}"
    return R_INGEST.read_text()


def _stored_day_expr(src: str) -> str:
    """The right-hand side the R transmute assigns to the stored `game_date`."""
    m = re.search(r"^\s*game_date\s*=\s*(?P<rhs>.+?),?\s*$", src, re.M)
    assert m, "no `game_date = ...` assignment found in the transmute"
    return m.group("rhs").strip()


class TestTheStoredDayIsTheLocalDay:
    def test_the_transmute_reads_official_date(self, r_source):
        rhs = _stored_day_expr(r_source)
        assert "official_date" in rhs, (
            f"stored game_date comes from {rhs!r}. baseballr's `game_date` is the UTC "
            "instant as a character string, so as.Date() truncates it to the UTC day "
            "and every game starting at or after 20:00 ET is filed one day late."
        )

    def test_it_does_not_read_the_utc_instant(self, r_source):
        rhs = _stored_day_expr(r_source)
        assert not re.fullmatch(r"as\.Date\(\s*game_date\s*\)", rhs), (
            "as.Date(game_date) is the defect verbatim — it truncates "
            '"2026-09-06T00:10:00Z" to 2026-09-06 for a game played on 2026-09-05'
        )


class TestTheDedupStillOrdersOnTheInstant:
    """Ordering is the ONE place the UTC instant is the right field: it decides
    which row survives when a postponed game appears on several dates, and the
    latest instant is the one actually played. `official_date` is day-resolution
    and would tie. A future reader 'fixing' this for consistency would break the
    postponement rule, so it is pinned."""

    def test_arrange_orders_on_a_PARSED_instant(self, r_source):
        """It must order on `game_date`, and it must PARSE it first.

        Panel review: `desc()` on the raw character column is a byte-lexicographic
        sort, which equals chronological order only if every value is the same
        fixed-width Zulu form. A date-only value, a millisecond form or a `+00:00`
        offset each sort against `Z` differently, so a placeholder row could
        outrank the played one. That mattered less before this change, because
        both rows produced the same stored day; it matters now, because the
        surviving row's `official_date` is what gets written."""
        assert re.search(
            r"arrange\(\s*game_pk\s*,\s*desc\(\s*as\.POSIXct\(\s*game_date", r_source
        ), "the dedup must order on a PARSED instant, not the raw character column"
        assert "official_date" not in r_source.split("arrange(")[1].split("|>")[0], (
            "ordering must still use the instant; official_date is day-resolution and ties"
        )


class TestBothWritersAgree:
    """The Python fetcher already preferred officialDate. The point of this change
    is that the OTHER writer now does too — the defect was never that one of them
    was wrong in isolation, it was that they disagreed and the wrong one ran last."""

    def test_the_python_fetcher_still_prefers_official_date(self):
        py = (
            Path(__file__).resolve().parents[4]
            / "src"
            / "sibyl"
            / "domains"
            / "mlb"
            / "data"
            / "fetcher.py"
        ).read_text()
        assert 'official_date_str: str = g.get("officialDate", "")' in py
        assert "date.fromisoformat(official_date_str)" in py

    def test_neither_writer_derives_the_day_from_a_utc_instant(self, r_source):
        """The shared invariant, stated once. If either writer regresses to the
        instant, the two disagree again and whichever runs last silently wins."""
        py = (
            Path(__file__).resolve().parents[4]
            / "src"
            / "sibyl"
            / "domains"
            / "mlb"
            / "data"
            / "fetcher.py"
        ).read_text()
        # the fetcher keeps a documented FALLBACK to the instant for rows with no
        # officialDate; that is a last resort, not the primary path
        primary = py.index("if official_date_str:")
        fallback = py.index("game_date_str.replace")
        assert primary < fallback, "the instant must remain the fallback, not the primary"
        assert "official_date" in _stored_day_expr(r_source)
