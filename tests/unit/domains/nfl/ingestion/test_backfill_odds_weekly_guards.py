"""The guards that make `run_backfill` safe to run UNATTENDED every week.

1. **Future filter.** `get_missing_snapshot_dates` works BACKWARDS from
   kickoff (opening = kickoff−7d, closing = kickoff−1d), so mid-season the
   needed list is dominated by dates that have not happened yet. Measured
   2026-09-08: 146 needed for season 2026, of which only 5 were <= today. The
   historical endpoint cannot serve a future date, but each attempt still
   bills its credit. `max_snapshot_date` defaults to today in UTC, which makes
   the filter a no-op for a genuinely historical backfill.
2. **A failed fetch is not an empty snapshot.** Auth, 5xx, transport and
   exhausted-429 all used to flatten into `[]`, so an expired ODDS_API_KEY
   produced a green run that wrote nothing — with the timer live, the unit's
   `OnFailure=` would never fire on the very failure class it exists for.
3. **A SERVED-empty snapshot is terminal.** Coverage is measured by row
   presence, which a zero-event snapshot can never satisfy, so without a
   durable marker that date is re-billed every Tuesday for the rest of the
   season. A FAILED fetch must never get that marker.
4. **The logged credit estimate is the billed one.** 20/call (2 markets x 1
   region x 10), measured live 2026-09-08: 3,815 -> 3,895 across 5 calls.
5. **Coverage is PER-LABEL.** The predicate asked whether a game had a row in
   EITHER label, so one closing row retired both dates — and the opening row,
   the only one `market_features.py` reads, became unreachable for that game.
   It also silently defeated (3): the retry list comes from this query, so a
   failed opening beside a successful closing was retryable in principle and
   unrequestable in practice.
6. **The season range is DERIVED.** `default=[2020..2025]` and a coverage
   report pinned to `BETWEEN 2020 AND 2025` both excluded 2026 — the season
   the weekly timer exists to serve.

Nothing here opens a PostgreSQL database or makes a network call. The
per-label and season-range cases DO execute the module's own SQL, against an
in-memory sqlite with dialect-only rewrites (see `_PgToSqlite`).
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import sys
from typing import Any
from unittest.mock import MagicMock

import pandas as pd
import pytest

from sibyl.domains.nfl.ingestion import backfill_odds


@pytest.fixture
def sandbox(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """Stub out the API, the DB and the pacing sleep; record fetched dates."""
    monkeypatch.setenv("ODDS_API_KEY", "TESTONLY_not_a_real_key")
    monkeypatch.setattr(backfill_odds, "PROGRESS_FILE", tmp_path / "progress.json")

    fake_db = MagicMock()
    # The end-of-run coverage report merges two frames on `season`.
    fake_db.fetch_dataframe.side_effect = [
        pd.DataFrame({"season": [2026], "games_with_odds": [1]}),
        pd.DataFrame({"season": [2026], "total": [272]}),
    ]
    monkeypatch.setattr(backfill_odds, "NFLDatabase", lambda *_a, **_k: fake_db)
    monkeypatch.setattr(backfill_odds.NFLDatabaseConfig, "from_env", classmethod(lambda cls: cls()))

    fetched: list[str] = []
    # Per-date scripted outcomes; anything unscripted is a served-empty 200.
    outcomes: dict[str, backfill_odds.SnapshotResult] = {}

    async def _fake_fetch(
        _client: Any, _key: str, snapshot_date: str, **_kw: Any
    ) -> backfill_odds.SnapshotResult:
        fetched.append(snapshot_date)
        return outcomes.get(snapshot_date, backfill_odds.SnapshotResult("ok", []))

    monkeypatch.setattr(backfill_odds, "fetch_snapshot", _fake_fetch)

    async def _no_sleep(_secs: float) -> None:
        return None

    monkeypatch.setattr(backfill_odds.asyncio, "sleep", _no_sleep)
    return {"fetched": fetched, "db": fake_db, "outcomes": outcomes}


def _set_needed(monkeypatch: pytest.MonkeyPatch, pairs: list[tuple[str, str]]) -> None:
    monkeypatch.setattr(backfill_odds, "get_missing_snapshot_dates", lambda _db, _s: list(pairs))


def test_future_snapshot_dates_are_deferred_past_ones_are_fetched(sandbox, monkeypatch):
    """The load-bearing assertion: with a cutoff of 2026-09-08, the two elapsed
    dates are fetched and the two future ones are not.

    Delete the filter in `run_backfill` and this reddens — all four dates get
    fetched.
    """
    _set_needed(
        monkeypatch,
        [
            ("2026-09-01", "opening"),
            ("2026-09-07", "closing"),
            ("2026-09-15", "opening"),  # future
            ("2026-12-20", "opening"),  # future
        ],
    )

    asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

    assert sandbox["fetched"] == ["2026-09-01", "2026-09-07"]


def test_the_cutoff_date_itself_is_inclusive(sandbox, monkeypatch):
    """`d <= cutoff`, not `<`. Today's snapshot is observable; excluding it
    would silently delay every opening line by one week."""
    _set_needed(monkeypatch, [("2026-09-08", "opening"), ("2026-09-09", "opening")])

    asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

    assert sandbox["fetched"] == ["2026-09-08"]


def test_all_future_returns_early_without_claiming_full_coverage(sandbox, monkeypatch, caplog):
    """When everything left is in the future there is nothing to fetch — but
    the run must NOT log "All games already have odds coverage!", which is how
    a starved feature stays invisible."""
    _set_needed(monkeypatch, [("2026-09-15", "opening"), ("2026-09-20", "closing")])

    with caplog.at_level("INFO"):
        asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

    assert sandbox["fetched"] == []
    text = caplog.text
    assert "All games already have odds coverage" not in text
    assert "Nothing fetchable yet" in text
    sandbox["db"].close.assert_called_once()


def test_default_cutoff_is_today_utc(sandbox, monkeypatch):
    """Callers that never pass the keyword (the CLI, `sibyl ingest nfl
    odds-backfill`) still get future-safety — the default is today in UTC, so a
    date far in the future is dropped and a historical one is kept."""
    _set_needed(monkeypatch, [("2020-09-10", "opening"), ("2099-01-01", "opening")])

    asyncio.run(backfill_odds.run_backfill(seasons=[2020]))

    assert sandbox["fetched"] == ["2020-09-10"]


def test_existing_keyword_callers_still_work(sandbox, monkeypatch):
    """The signature stays backward-compatible: `_ingest_odds_backfill` in
    cli/ingest_cli.py calls `run_backfill(seasons=..., resume=True)`."""
    _set_needed(monkeypatch, [("2020-09-10", "opening")])

    asyncio.run(backfill_odds.run_backfill(seasons=[2020], dry_run=False, resume=True))

    assert sandbox["fetched"] == ["2020-09-10"]


# --- a failed fetch is not an empty snapshot ---------------------------------


def _failed(reason: str) -> backfill_odds.SnapshotResult:
    return backfill_odds.SnapshotResult("failed", [], reason)


class TestFailuresPropagate:
    """The run must exit non-zero when a snapshot was requested and did not
    arrive. Every failure class used to `return []`, which `run_backfill` read
    as "the venue had nothing" — so an expired key, a 5xx, or a dead network
    produced a green unit that silently wrote nothing, and the `OnFailure=`
    the timer relies on never fired."""

    def test_auth_failure_raises_and_aborts_the_rest_of_the_run(self, sandbox, monkeypatch):
        """401 cannot be fixed inside the run — stop, and page via exit code.
        Continuing would fire N more doomed requests at the same credentials."""
        _set_needed(
            monkeypatch,
            [("2026-09-01", "opening"), ("2026-09-02", "opening"), ("2026-09-03", "opening")],
        )
        sandbox["outcomes"]["2026-09-01"] = _failed("auth")

        with pytest.raises(backfill_odds.BackfillFailed) as exc:
            asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

        assert sandbox["fetched"] == ["2026-09-01"], "must not keep calling with a rejected key"
        assert "auth" in str(exc.value)

    @pytest.mark.parametrize("reason", ["rate_limited", "http_500", "network"])
    def test_non_auth_failures_continue_but_still_fail_the_run(self, sandbox, monkeypatch, reason):
        """A transient failure should not abandon the dates after it — but the
        run still exits non-zero, and the failed date is NOT marked done."""
        _set_needed(monkeypatch, [("2026-09-01", "opening"), ("2026-09-02", "opening")])
        sandbox["outcomes"]["2026-09-01"] = _failed(reason)

        with pytest.raises(backfill_odds.BackfillFailed):
            asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

        assert sandbox["fetched"] == ["2026-09-01", "2026-09-02"]
        assert "2026-09-01_opening" not in backfill_odds.load_progress()
        assert "2026-09-01_opening" not in backfill_odds.load_empty_snapshots()

    def test_a_422_is_neither_fatal_nor_terminal(self, sandbox, monkeypatch):
        """The endpoint's "cannot serve that date" is an answer, not a broken
        call: the request instant is hardcoded to 12:00Z while the timer fires
        at 11:00Z, so a same-day 422 may be servable next week. Paging on it
        would page forever; recording it terminal would lose the snapshot."""
        _set_needed(monkeypatch, [("2026-09-08", "opening")])
        sandbox["outcomes"]["2026-09-08"] = backfill_odds.SnapshotResult(
            "unavailable", [], "http_422"
        )

        asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

        assert backfill_odds.load_empty_snapshots() == set()

    def test_a_write_failure_is_not_a_store(self, sandbox, monkeypatch):
        """`store_odds_rows` logged per-row write errors at DEBUG and returned
        a count that excluded them, so a run that stored NOTHING reported
        success. Surface it: the run fails."""
        _set_needed(monkeypatch, [("2026-09-01", "opening")])
        sandbox["outcomes"]["2026-09-01"] = backfill_odds.SnapshotResult(
            "ok", [{"home_team": "x", "away_team": "y", "commence_time": "2026-09-08"}]
        )
        monkeypatch.setattr(
            backfill_odds,
            "parse_event_odds",
            lambda *_a, **_k: [{"game_id": "G1", "market_type": "opening", "bookmaker": "dk"}],
        )
        sandbox["db"].execute.side_effect = RuntimeError("unique violation")

        with pytest.raises(backfill_odds.BackfillFailed) as exc:
            asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

        assert "1 row write failure" in str(exc.value)

    def test_store_odds_rows_reports_failures_separately(self):
        db = MagicMock()
        db.execute.side_effect = [None, RuntimeError("boom"), None]
        result = backfill_odds.store_odds_rows(db, [{"game_id": f"G{i}"} for i in range(3)])
        assert (result.stored, result.failed) == (2, 1)

    def test_the_summary_counts_what_the_run_actually_did(self, sandbox, monkeypatch, caplog):
        """An aborted run must not sign off as "complete" over a call count it
        did not place: `len(needed)` ignores the abort, and `len(completed)`
        under --resume also holds keys an EARLIER run finished."""
        _set_needed(
            monkeypatch,
            [("2026-09-01", "opening"), ("2026-09-02", "opening"), ("2026-09-03", "opening")],
        )
        sandbox["outcomes"]["2026-09-01"] = _failed("auth")

        with caplog.at_level("INFO"), pytest.raises(backfill_odds.BackfillFailed):
            asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

        assert "Backfill INCOMPLETE" in caplog.text
        assert "1 API call(s) of 3 planned; 1 failed" in caplog.text

    def test_a_clean_run_does_not_raise(self, sandbox, monkeypatch):
        """The null test: with no failure scripted, nothing is raised — so the
        tests above redden for the failure, not for the plumbing."""
        _set_needed(monkeypatch, [("2026-09-01", "opening")])

        asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

        assert sandbox["fetched"] == ["2026-09-01"]


# --- a served-empty snapshot is terminal -------------------------------------


class TestServedEmptyIsTerminal:
    """Coverage is measured by ROW PRESENCE, and a snapshot the venue served
    with zero events writes no row — so it is "missing" again next Tuesday,
    and every Tuesday after, at 20 credits a call, forever."""

    def test_an_empty_served_snapshot_is_not_refetched_next_run(self, sandbox, monkeypatch):
        _set_needed(monkeypatch, [("2026-09-01", "opening")])

        asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))
        assert sandbox["fetched"] == ["2026-09-01"]

        # Second week: coverage still says missing (no row was ever written),
        # so ONLY the terminal marker can stop the re-bill.
        sandbox["db"].fetch_dataframe.side_effect = [
            pd.DataFrame({"season": [2026], "games_with_odds": [1]}),
            pd.DataFrame({"season": [2026], "total": [272]}),
        ]
        asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-15"))

        assert sandbox["fetched"] == ["2026-09-01"], "re-billed a date the venue already answered"

    def test_the_terminal_record_survives_a_successful_run(self, sandbox, monkeypatch):
        """The progress file used to be unlinked wholesale on success, which
        destroyed the only record that the date had been answered."""
        _set_needed(monkeypatch, [("2026-09-01", "opening")])

        asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

        assert backfill_odds.load_empty_snapshots() == {"2026-09-01_opening"}
        # ...and the resumption half is still cleared.
        assert backfill_odds.load_progress() == set()

    def test_a_failed_fetch_never_becomes_terminal(self, sandbox, monkeypatch):
        """The distinction is the whole point: silence the venue's answer,
        never the failure. A retryable date must come back next week."""
        _set_needed(monkeypatch, [("2026-09-01", "opening")])
        sandbox["outcomes"]["2026-09-01"] = _failed("network")

        with pytest.raises(backfill_odds.BackfillFailed):
            asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

        assert backfill_odds.load_empty_snapshots() == set()

    def test_events_that_resolve_to_no_game_are_not_terminal(self, sandbox, monkeypatch):
        """Events arrived but none mapped to a game_id — that is a gap in
        `resolve_game_id`, not an answer from the venue, and silencing it
        would hide a mapping bug behind a "nothing to do" marker."""
        _set_needed(monkeypatch, [("2026-09-01", "opening")])
        sandbox["outcomes"]["2026-09-01"] = backfill_odds.SnapshotResult("ok", [{"id": "evt"}])
        monkeypatch.setattr(backfill_odds, "parse_event_odds", lambda *_a, **_k: [])

        asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

        assert backfill_odds.load_empty_snapshots() == set()

    def test_nothing_left_but_terminal_dates_does_not_claim_full_coverage(
        self, sandbox, monkeypatch, caplog
    ):
        _set_needed(monkeypatch, [("2026-09-01", "opening")])
        asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

        with caplog.at_level("INFO"):
            asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-15"))

        assert "All games already have odds coverage" not in caplog.text
        assert "already returned zero events" in caplog.text


# --- credit arithmetic -------------------------------------------------------


def test_credits_per_call_is_derived_from_the_billed_dimensions():
    """The Odds API bills 10 x markets x regions. The logged estimate said 10
    flat; the live measurement on 2026-09-08 was 20 (3,815 -> 3,895 used over
    5 calls). Derive it so it cannot drift from DEFAULT_MARKETS again."""
    assert backfill_odds.CREDITS_PER_CALL == 20
    assert backfill_odds.CREDITS_PER_CALL == 10 * len(backfill_odds.DEFAULT_MARKETS) * len(
        backfill_odds.DEFAULT_REGIONS
    )


def test_the_logged_cost_estimate_uses_the_real_rate(sandbox, monkeypatch, caplog):
    _set_needed(monkeypatch, [("2026-09-01", "opening"), ("2026-09-02", "closing")])

    with caplog.at_level("INFO"):
        asyncio.run(backfill_odds.run_backfill(seasons=[2026], max_snapshot_date="2026-09-08"))

    assert "API calls needed: 2 (≈40 credits at 20/call)" in caplog.text


# --- coverage is PER-LABEL ---------------------------------------------------
#
# These drive the REAL SQL. `_PgToSqlite` rewrites dialect only — the casts,
# the date arithmetic and the parameter marker — and never the coverage
# predicate, so the JOIN/UNION structure under test executes verbatim. A test
# that hand-implemented the predicate could not redden when the predicate is
# wrong, which is the whole point of these cases.


class _PgToSqlite:
    """Execute the module's own PG statements against an in-memory sqlite.

    Rewrites exactly four dialect constructs and nothing else:

    ``(x - N)::text``            -> ``date(x, '-N day')``
    ``x::date``                  -> ``date(x)``
    ``SUBSTRING(c FROM a FOR b)::int`` -> ``CAST(substr(c, a, b) AS INT)``
    ``= ANY(%s)`` / ``%s``       -> ``IN (?, ?, ...)`` / ``?``

    None of those carries the logic these tests assert on.
    """

    def __init__(self, games: list[tuple[str, int, str]], odds: list[tuple[str, str]]) -> None:
        self.con = sqlite3.connect(":memory:")
        self.con.execute("CREATE TABLE games (game_id TEXT, season INT, kickoff TEXT)")
        self.con.execute("CREATE TABLE odds_history (game_id TEXT, market_type TEXT)")
        self.con.executemany("INSERT INTO games VALUES (?,?,?)", games)
        self.con.executemany("INSERT INTO odds_history VALUES (?,?)", odds)
        self.con.commit()
        self.seen: list[tuple[str, Any]] = []

    @staticmethod
    def _translate(sql: str, n_params: int) -> str:
        sql = re.sub(
            r"\((\w+\.)?(\w+) - (\d+)\)::text",
            lambda m: f"date({m.group(1) or ''}{m.group(2)}, '-{m.group(3)} day')",
            sql,
        )
        sql = re.sub(
            r"SUBSTRING\((\w+) FROM (\d+) FOR (\d+)\)::int",
            r"CAST(substr(\1, \2, \3) AS INT)",
            sql,
        )
        sql = re.sub(r"(\w+(?:\.\w+)?)::date", r"date(\1)", sql)
        markers = ",".join("?" * n_params)
        sql = sql.replace("= ANY(%s)", f"IN ({markers})")
        return sql.replace("%s", "?")

    def fetch_dataframe(self, query: str, params: Any = None) -> pd.DataFrame:
        self.seen.append((query, params))
        bound: list[Any] = []
        if params:
            for p in params:
                bound.extend(p) if isinstance(p, list) else bound.append(p)
        cur = self.con.execute(self._translate(query, len(bound)), bound)
        cols = [d[0] for d in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=cols)

    def fetch_one(self, *_a: Any, **_k: Any) -> None:
        return None

    def execute(self, *_a: Any, **_k: Any) -> None:
        return None

    def close(self) -> None:
        return None

    def season_params(self, needle: str) -> Any:
        """The params bound to the one statement containing `needle`."""
        hits = [p for q, p in self.seen if needle in q]
        assert len(hits) == 1, f"expected exactly one statement containing {needle!r}"
        return hits[0]


# One game per coverage state, all season 2026.
_G_CLOSING_ONLY = ("2026_01_AAA_BBB", 2026, "2026-09-10 20:15:00+00:00")
_G_NEITHER = ("2026_01_CCC_DDD", 2026, "2026-09-14 20:15:00+00:00")
_G_BOTH = ("2026_01_EEE_FFF", 2026, "2026-09-20 20:15:00+00:00")
_G_OPENING_ONLY = ("2026_01_GGG_HHH", 2026, "2026-09-24 20:15:00+00:00")


class TestCoverageIsPerLabel:
    """`market_features.py` filters on `market_type = 'opening'` ALONE, but the
    coverage predicate used to ask whether the game had a row in EITHER label.
    So one closing row retired both dates and the opening line — the row this
    entire producer exists to write — became unreachable for that game."""

    def test_a_game_with_only_a_closing_row_is_still_offered_its_opening(self):
        db = _PgToSqlite([_G_CLOSING_ONLY], [(_G_CLOSING_ONLY[0], "closing")])

        assert backfill_odds.get_missing_snapshot_dates(db, [2026]) == [
            ("2026-09-03", "opening")
        ], "a closing row retired the opening date the consumer actually reads"

    def test_a_game_with_only_an_opening_row_is_still_offered_its_closing(self):
        db = _PgToSqlite([_G_OPENING_ONLY], [(_G_OPENING_ONLY[0], "opening")])

        assert backfill_odds.get_missing_snapshot_dates(db, [2026]) == [("2026-09-23", "closing")]

    def test_a_game_covered_on_both_labels_is_offered_nothing(self):
        db = _PgToSqlite([_G_BOTH], [(_G_BOTH[0], "opening"), (_G_BOTH[0], "closing")])

        assert backfill_odds.get_missing_snapshot_dates(db, [2026]) == []

    def test_both_labels_missing_costs_exactly_what_it_always_did(self):
        """The credit guard. Per-label coverage must COLLAPSE to the old set in
        the common case — a game missing both labels contributes the same two
        dates, and the UNION still dedupes them across games. Anything more
        would be per-label coverage buying its correctness with credits."""
        db = _PgToSqlite([_G_NEITHER, _G_BOTH[:1] + (2026, "2026-09-14 17:00:00+00:00")], [])

        # Two games on the SAME gameday: two dates total, not four.
        assert backfill_odds.get_missing_snapshot_dates(db, [2026]) == [
            ("2026-09-07", "opening"),
            ("2026-09-13", "closing"),
        ]

    def test_the_mixed_slate_asks_only_for_the_gaps(self):
        db = _PgToSqlite(
            [_G_CLOSING_ONLY, _G_NEITHER, _G_BOTH, _G_OPENING_ONLY],
            [
                (_G_CLOSING_ONLY[0], "closing"),
                (_G_BOTH[0], "opening"),
                (_G_BOTH[0], "closing"),
                (_G_OPENING_ONLY[0], "opening"),
            ],
        )

        assert backfill_odds.get_missing_snapshot_dates(db, [2026]) == [
            ("2026-09-03", "opening"),  # closing-only game — invisible before
            ("2026-09-07", "opening"),
            ("2026-09-13", "closing"),
            ("2026-09-23", "closing"),  # opening-only game — invisible before
        ]

    def test_a_season_outside_the_requested_list_is_invisible(self):
        db = _PgToSqlite([("2025_01_XXX_YYY", 2025, "2025-09-10 20:15:00+00:00")], [])

        assert backfill_odds.get_missing_snapshot_dates(db, [2026]) == []


class TestPerLabelComposesWithTheTerminalMarkers:
    """Round 1 made a failed fetch retryable; the retry list comes from this
    query. The two mechanisms have to compose: a per-label miss whose date is
    TERMINAL must not be re-requested, and one that merely FAILED must be."""

    def _run(self, db, monkeypatch, cutoff: str):
        monkeypatch.setattr(backfill_odds, "NFLDatabase", lambda *_a, **_k: db)
        return backfill_odds.run_backfill(seasons=[2026], max_snapshot_date=cutoff)

    def test_a_failed_opening_fetch_on_a_closing_only_game_is_retried_next_week(
        self, sandbox, monkeypatch
    ):
        """The interaction the coarse predicate hid: with the game already
        holding a closing row, the OLD query dropped it from the missing set
        entirely, so the retryable failure was never offered again."""
        db = _PgToSqlite([_G_CLOSING_ONLY], [(_G_CLOSING_ONLY[0], "closing")])
        sandbox["outcomes"]["2026-09-03"] = _failed("network")

        with pytest.raises(backfill_odds.BackfillFailed):
            asyncio.run(self._run(db, monkeypatch, "2026-09-08"))

        assert sandbox["fetched"] == ["2026-09-03"]
        assert backfill_odds.load_empty_snapshots() == set()

        # Next week: nothing was written, so coverage still says missing — and
        # the failed date must come back rather than be silently retired.
        sandbox["outcomes"].clear()
        asyncio.run(self._run(db, monkeypatch, "2026-09-15"))

        assert sandbox["fetched"] == ["2026-09-03", "2026-09-03"]

    def test_a_served_empty_opening_on_a_closing_only_game_is_not_retried(
        self, sandbox, monkeypatch
    ):
        """The other half. Same game, same date, same per-label gap — but the
        venue ANSWERED, so the terminal marker (keyed on date_label, already
        the right granularity) stops the weekly re-bill."""
        db = _PgToSqlite([_G_CLOSING_ONLY], [(_G_CLOSING_ONLY[0], "closing")])

        asyncio.run(self._run(db, monkeypatch, "2026-09-08"))
        assert sandbox["fetched"] == ["2026-09-03"]
        assert backfill_odds.load_empty_snapshots() == {"2026-09-03_opening"}

        asyncio.run(self._run(db, monkeypatch, "2026-09-15"))

        assert sandbox["fetched"] == ["2026-09-03"], "re-billed a date already answered"

    def test_the_terminal_marker_does_not_leak_across_labels(self, sandbox, monkeypatch):
        """`2026-09-03_opening` must not retire `2026-09-03_closing`. Per-label
        coverage makes both keys reachable for the first time, so the marker's
        granularity now has to be right rather than merely unused."""
        db = _PgToSqlite(
            [
                ("g_open", 2026, "2026-09-10 20:15:00+00:00"),  # needs opening 09-03
                ("g_close", 2026, "2026-09-04 20:15:00+00:00"),  # needs closing 09-03
            ],
            [("g_open", "closing"), ("g_close", "opening")],
        )

        asyncio.run(self._run(db, monkeypatch, "2026-09-08"))

        assert backfill_odds.load_empty_snapshots() == {
            "2026-09-03_opening",
            "2026-09-03_closing",
        }


# --- the season range is DERIVED, never a literal ----------------------------


class TestSeasonRangeIsDerived:
    """`default=[2020..2025]` meant a bare invocation could never touch 2026 —
    the season the new weekly timer exists to serve — and the end-of-run
    coverage report queried `WHERE season BETWEEN 2020 AND 2025`, so a 2026
    run reported success against a window that excluded its own work."""

    def test_the_default_season_list_is_derived_from_the_schedule(self):
        db = _PgToSqlite(
            [
                ("2019_01_A_B", 2019, "2019-09-10 00:00:00+00:00"),  # below the floor
                ("2020_01_A_B", 2020, "2020-09-10 00:00:00+00:00"),
                ("2026_01_A_B", 2026, "2026-09-10 00:00:00+00:00"),
            ],
            [],
        )

        assert backfill_odds.resolve_seasons(db, None) == [2020, 2026]

    def test_the_floor_does_not_track_the_calendar(self):
        assert backfill_odds.EARLIEST_BACKFILL_SEASON == 2020

    def test_explicit_seasons_are_honoured_and_normalised(self):
        db = _PgToSqlite([("2026_01_A_B", 2026, "2026-09-10 00:00:00+00:00")], [])

        assert backfill_odds.resolve_seasons(db, [2026, 2024, 2026]) == [2024, 2026]

    def test_argparse_no_longer_carries_a_hardcoded_season_window(self, monkeypatch):
        """The CLI default is the derivation, not a literal that has to be
        edited every September."""
        monkeypatch.setattr(sys, "argv", ["backfill_odds"])
        seen: dict[str, Any] = {}

        async def _capture(**kwargs: Any) -> None:
            seen.update(kwargs)

        monkeypatch.setattr(backfill_odds, "run_backfill", _capture)
        backfill_odds.main()

        assert seen["seasons"] is None

    @pytest.mark.parametrize(
        ("start", "end", "expected"),
        [
            (None, None, None),  # was `start or 2022, end or 2024` — a THIRD literal
            (2026, 2026, [2026]),  # what deploy/scripts/nfl-odds-backfill.sh passes
            (2024, 2026, [2024, 2025, 2026]),
            (2026, None, [2026]),  # one bound given: that season alone
        ],
    )
    def test_the_cli_derives_its_window_instead_of_hardcoding_one(
        self, monkeypatch, start, end, expected
    ):
        """`sibyl ingest nfl odds-backfill` defaulted to `2022-2024`, so a bare
        invocation could not reach 2025, let alone 2026.

        Driven through `ingest_impl`, not through the private helper, because
        the literal lived on the DISPATCH line (`start_season or 2022`) — a
        test that called the helper directly would leave it standing.
        """
        from sibyl.cli import ingest_cli

        seen: dict[str, Any] = {}

        async def _capture(**kwargs: Any) -> None:
            seen.update(kwargs)

        monkeypatch.setattr(backfill_odds, "run_backfill", _capture)
        ingest_cli.ingest_impl(
            domain="nfl",
            source="odds-backfill",
            season=None,
            week=None,
            seasons=None,
            start_season=start,
            end_season=end,
            backfill=False,
            tickers=None,
            lookback_days=0,
            include_boxscores=False,
            include_statcast=False,
        )

        assert seen["seasons"] == expected

    def test_the_cli_refuses_an_inverted_season_window(self, monkeypatch):
        import typer
        from rich.console import Console

        from sibyl.cli import ingest_cli

        async def _never(**_kw: Any) -> None:  # pragma: no cover — must not run
            raise AssertionError("run_backfill called on an inverted window")

        monkeypatch.setattr(backfill_odds, "run_backfill", _never)
        with pytest.raises(typer.Exit):
            ingest_cli._ingest_odds_backfill(2026, 2024, Console())

    def test_the_final_coverage_report_covers_the_season_the_run_processed(
        self, sandbox, monkeypatch, caplog
    ):
        """A 2026 run must SEE 2026 in its own Final coverage block."""
        db = _PgToSqlite([_G_BOTH], [(_G_BOTH[0], "opening"), (_G_BOTH[0], "closing")])
        monkeypatch.setattr(backfill_odds, "NFLDatabase", lambda *_a, **_k: db)
        # Give the run one fetchable date so it reaches the report at all.
        db.con.execute(
            "INSERT INTO games VALUES (?,?,?)",
            ("2026_01_ZZZ_WWW", 2026, "2026-09-08 00:00:00+00:00"),
        )
        db.con.commit()

        with caplog.at_level("INFO"):
            asyncio.run(backfill_odds.run_backfill(seasons=None, max_snapshot_date="2026-09-08"))

        assert db.season_params("COUNT(*) as total") == ([2026],)
        assert "  2026: 1/2 games (50%)" in caplog.text

    def test_an_empty_schedule_is_not_reported_as_full_coverage(self, sandbox, monkeypatch, caplog):
        """Zero seasons in `games` means the schedule ingest has not run — the
        exact silent-success shape this PR exists to end."""
        db = _PgToSqlite([], [])
        monkeypatch.setattr(backfill_odds, "NFLDatabase", lambda *_a, **_k: db)

        with caplog.at_level("INFO"):
            asyncio.run(backfill_odds.run_backfill(seasons=None))

        assert "All games already have odds coverage" not in caplog.text
        assert "the schedule is EMPTY, not covered" in caplog.text
