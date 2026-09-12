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
import shutil
import subprocess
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

    def test_the_stored_day_is_exactly_as_Date_official_date(self, r_source):
        """The stored-day expression is pinned EXACTLY, not by token search.

        Panel round 1 named `as.Date(coalesce(official_date, game_date))` as the
        mutation the original suite could not catch — it contains "official_date"
        and is not a fullmatch of `as.Date(game_date)`, so the two tests above
        stayed green while the UTC-day defect was reinstated, preferentially on
        postponed rows. The runtime guard cannot see it either, because the
        fallback produces no NAs.

        Round 2 then pointed out that a "does not mention game_date" check is
        still a token check: `as.Date(game_start_utc)` would pass it. There is
        exactly one correct right-hand side, so pin exactly that. Any deliberate
        change to it should have to edit this line and say why.
        """
        rhs = _stored_day_expr(r_source)
        assert re.fullmatch(r"as\.Date\(\s*official_date\s*\)", rhs), (
            f"stored game_date expression is {rhs!r}, not `as.Date(official_date)`. "
            "Any other source — a coalesce fallback, `game_date`, `game_start_utc` "
            "— reintroduces an instant-derived day on exactly the rows most likely "
            "to need the fallback."
        )

    def test_the_predelete_guard_is_present(self, r_source):
        """`game_date` is NOT NULL, so an NA aborts the INSERT *after* the season
        has been DELETEd; Postgres rolls back but the table survives STALE, and it
        would go stale again every night. Deleting this guard was a second mutation
        the original suite could not catch."""
        assert "n_bad <- sum(is.na(games_df$game_date))" in r_source, (
            "the pre-DELETE NA guard is gone — an unparseable official_date would "
            "leave mlb_games stale nightly with no loud failure"
        )
        guard = r_source.index("n_bad <- sum(")
        delete = r_source.index("DELETE FROM mlb_games")
        assert guard < delete, "the guard must run BEFORE the DELETE, not after"
        assert "if (n_bad > 0)" in r_source, (
            "the guard must trip on ANY bad row; a threshold above 0 lets wrong days ship"
        )


class TestTheDedupStillOrdersOnTheInstant:
    """Ordering is the ONE place the UTC instant is the right field: it decides
    which row survives when a postponed game appears on several dates, and the
    latest instant is the one actually played. `official_date` is day-resolution
    and would tie. A future reader 'fixing' this for consistency would break the
    postponement rule, so it is pinned."""

    def test_arrange_parses_game_date_with_an_EXPLICIT_format(self, r_source):
        """It must order on `game_date`, parsed with an explicit `format=`.

        The explicit format is the whole point, and a bare `as.POSIXct` is a trap
        this file previously walked into. Base R's format probe contains only
        SPACE-separated forms, so the `T` in an ISO-8601 instant blocks every
        datetime format, the probe falls through to "%Y-%m-%d", and `strptime`
        discards the rest of the string. The measured result on this repo's R:

            as.POSIXct(c("2026-09-06T00:10:00Z","2026-09-06T23:05:00Z"), tz="UTC")
            #> [1] "2026-09-06 UTC" "2026-09-06 UTC"

        Both midnight, both tied — day resolution, which is the very property the
        class docstring says `official_date` has and the instant avoids.
        """
        arrange_block = r_source.split("arrange(")[1].split("|>")[0]
        assert "as.POSIXct" in arrange_block, (
            "the dedup must order on a PARSED instant, not the raw character column"
        )
        assert 'format = "%Y-%m-%dT%H:%M:%OSZ"' in arrange_block, (
            "as.POSIXct without an explicit format= does NOT parse ISO-8601: it "
            "falls through to %Y-%m-%d and silently discards the time-of-day, "
            "collapsing this ordering to the UTC day"
        )
        assert "official_date" not in arrange_block, (
            "ordering must still use the instant; official_date is day-resolution and ties"
        )

    @pytest.mark.skipif(shutil.which("Rscript") is None, reason="Rscript not installed")
    def test_the_ordering_expression_actually_orders_two_same_day_instants(self):
        """Execute the real expression instead of grepping for it.

        A source regex is green whether or not the parse works — that is exactly
        how the bare-`as.POSIXct` version shipped review. This drives the ordering
        key over two instants on the SAME UTC day and asserts the later one sorts
        first under `desc()`. Under the unparsed form both collapse to midnight and
        the assertion fails, which is the behaviour we want pinned.
        """
        arrange_block = R_INGEST.read_text().split("arrange(")[1].split("|>")[0]
        m = re.search(r"desc\((?P<key>.+)\)\s*\)\s*$", arrange_block.strip(), re.S)
        assert m, f"could not isolate the ordering key from:\n{arrange_block}"
        key = m.group("key").strip()

        # Base-R stand-in for dplyr::coalesce (first non-NA, element-wise) so the
        # test needs only Rscript — a test that can only run where the full ingest
        # stack is installed would skip everywhere that matters.
        script = (
            "coalesce <- function(...) { a <- list(...); r <- a[[1]]; "
            "for (b in a[-1]) r[is.na(r)] <- b[is.na(r)]; r }\n"
            'game_date <- c("2026-09-06T00:10:00Z", "2026-09-06T23:05:00Z")\n'
            f"k <- {key}\n"
            "cat(order(k, decreasing = TRUE), sep=',')\n"
        )
        proc = subprocess.run(
            ["Rscript", "-e", script], capture_output=True, text=True, timeout=120
        )
        assert proc.returncode == 0, f"Rscript failed:\n{proc.stderr}"
        order = proc.stdout.strip().splitlines()[-1]
        assert order == "2,1", (
            f"ordering key {key!r} put the EARLIER instant first (order={order!r}). "
            "Two instants on the same UTC day must not tie — if they do, the parse "
            "silently degraded to date resolution and the surviving row (whose "
            "official_date becomes the stored day) is decided by frame order."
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
