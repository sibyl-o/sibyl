"""The store appends; it never rewrites (ADR-031 §1.0).

A second capture of the same market APPENDS. Two captures that disagree are the
interesting case — a venue restatement, or a capture path that is not stable — and
an upsert would destroy exactly that evidence. Migration 069 enforces this in the
database with a BEFORE UPDATE OR DELETE trigger; these tests hold the Python half.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.reality.determination_store import (
    DeterminationStore,
    uncaptured_settled_tickers,
)
from sibyl.reality.kalshi_determination import VenueDetermination

REPO = Path(__file__).resolve().parents[3]


class _FakeDb:
    def __init__(self, fail: bool = False):
        self.calls: list[tuple[str, tuple]] = []
        self._fail = fail

    def execute(self, query, params=None):
        if self._fail:
            raise RuntimeError("db down")
        self.calls.append((query, params))


def _det(ticker="KXHIGHCHI-26SEP16-T71", **over) -> VenueDetermination:
    base = dict(
        requested_ticker=ticker,
        venue_ticker=ticker,
        venue_result="no",
        venue_status="finalized",
        fetched_at=datetime(2026, 9, 17, 12, 0, tzinfo=UTC),
        source_url=f"https://api.elections.kalshi.com/trade-api/v2/markets/{ticker}",
    )
    base.update(over)
    return VenueDetermination(**base)  # type: ignore[arg-type]


def _column_index(query: str) -> dict[str, int]:
    """``{column_name: position}`` parsed from the INSERT's own column list.

    The store binds parameters POSITIONALLY, so every assertion about "which value
    landed in which column" is really an assertion about an index. Hard-coding those
    indexes makes the tests agree with whatever the code does after a column is
    inserted in the middle — the fixture defends the bug. Reading the order out of
    the SQL under test keeps the mapping honest.
    """
    columns = query[query.index("(") + 1 : query.index(")")]
    names = [c.strip() for c in columns.split(",") if c.strip()]
    return {name: i for i, name in enumerate(names)}


class TestAppendOnly:
    def test_insert_carries_the_venue_fields_verbatim(self):
        db = _FakeDb()
        assert DeterminationStore(db).record(_det(), domain="weather") is True
        query, params = db.calls[0]
        assert query.strip().upper().startswith("INSERT INTO VENUE_DETERMINATION")
        # Positional params, so read the column order out of the SQL instead of
        # hard-coding indexes: adding a column shifts every index after it, and a
        # silently shifted index is how a verdict ends up in the scalar's column.
        at = _column_index(query)
        assert params[at["venue_ticker"]] == "KXHIGHCHI-26SEP16-T71"
        assert params[at["venue_result"]] == "no"
        assert params[at["venue_status"]] == "finalized"
        assert params[at["domain"]] == "weather"  # ours, labelled
        assert params[at["attachment"]] == "confirmed"

    def test_insert_carries_the_venue_scalar_in_its_own_column(self):
        db = _FakeDb()
        det = _det(venue_expiration_value="77583.15")
        assert DeterminationStore(db).record(det, domain="crypto") is True
        query, params = db.calls[0]
        at = _column_index(query)
        assert params[at["venue_expiration_value"]] == "77583.15"
        # The verdict and the scalar are DIFFERENT columns. One placeholder out of
        # place puts each where the other belongs, and the INSERT still succeeds.
        assert params[at["venue_result"]] == "no"

    def test_insert_carries_the_settlement_value_in_its_own_column(self):
        # #2393 round 1 (F8e): which param lands in venue_settlement_value, read off the
        # statement's own column list, beside the scalar it must never be swapped with.
        db = _FakeDb()
        det = _det(venue_settlement_value="0.9900", venue_expiration_value="")
        assert DeterminationStore(db).record(det, domain="weather") is True
        query, params = db.calls[0]
        at = _column_index(query)
        assert params[at["venue_settlement_value"]] == "0.9900"
        assert params[at["venue_expiration_value"]] == ""
        assert params[at["venue_result"]] == "no"

    def test_insert_carries_the_rules_text_in_its_own_column(self):
        # #2397 (R4 B9): the market's own statement of its station and source, verbatim,
        # beside the verdict it explains. Still ONE execute per capture.
        rules = (
            "If the maximum temperature recorded at Chicago(CLIMDW) for Aug 14, 2026, is "
            "between 80-81\u00b0 fahrenheit according to The Weather Company, then the market "
            "resolves to Yes."
        )
        db = _FakeDb()
        det = _det(venue_rules_primary=rules, venue_settlement_value="0.0000")
        assert DeterminationStore(db).record(det, domain="weather") is True
        assert len(db.calls) == 1
        query, params = db.calls[0]
        at = _column_index(query)
        assert params[at.get("venue_rules_primary", -1)] == rules
        assert params[at["venue_settlement_value"]] == "0.0000"
        assert params[at["venue_result"]] == "no"

    def test_a_null_scalar_is_still_inserted_not_dropped(self):
        db = _FakeDb()
        assert DeterminationStore(db).record(_det(), domain="weather") is True
        query, params = db.calls[0]
        at = _column_index(query)
        assert params[at["venue_expiration_value"]] is None
        # A missing scalar must not suppress the row — the verdict is the evidence.
        assert params[at["venue_result"]] == "no"

    def test_every_column_has_exactly_one_placeholder_and_one_param(self):
        db = _FakeDb()
        DeterminationStore(db).record(_det(), domain="weather")
        query, params = db.calls[0]
        n_columns = len(_column_index(query))
        n_placeholders = query[query.upper().index("VALUES") :].count("%s")
        assert n_columns == n_placeholders == len(params)

    def test_migration_070_adds_the_scalar_column_additively(self):
        path = REPO / "migrations" / "versions" / "070_venue_determination_expiration_value.py"
        source = path.read_text()
        upper = source.upper()
        assert "ADD COLUMN IF NOT EXISTS VENUE_EXPIRATION_VALUE TEXT" in upper
        assert 'revision: str = "070"' in source
        assert 'down_revision: str | None = "069"' in source
        # TEXT, because a parsed number is a number we computed. Storing it as one
        # would make the column a reading rather than a transcription.
        assert "NUMERIC" not in upper and "DOUBLE PRECISION" not in upper
        # 069's append-only trigger is not touched by 070.
        assert "DROP TRIGGER" not in upper

    def test_sql_contains_no_update_and_no_upsert(self):
        db = _FakeDb()
        DeterminationStore(db).record(_det(), domain="weather")
        query = db.calls[0][0].upper()
        assert "ON CONFLICT" not in query
        assert not re.search(r"\bUPDATE\b", query)
        assert not re.search(r"\bDELETE\b", query)

    def test_two_captures_of_one_market_both_insert(self):
        db = _FakeDb()
        store = DeterminationStore(db)
        store.record(_det(venue_result="no"), domain="weather")
        store.record(_det(venue_result="yes"), domain="weather")
        assert len(db.calls) == 2
        at = _column_index(db.calls[0][0])["venue_result"]
        assert {call[1][at] for call in db.calls} == {"no", "yes"}

    def test_migration_069_installs_a_database_level_append_only_trigger(self):
        source = (
            (REPO / "migrations" / "versions" / "069_venue_determination.py").read_text().upper()
        )
        assert "BEFORE UPDATE OR DELETE ON VENUE_DETERMINATION" in source
        assert "RAISE EXCEPTION" in source


class TestFailSoftButNotSilent:
    def test_no_db_returns_false_and_does_not_raise(self):
        store = DeterminationStore()
        store._db_explicit = None

        class _NoDb(DeterminationStore):
            @property
            def _db(self):
                return None

        assert _NoDb().record(_det(), domain="weather") is False

    def test_insert_failure_returns_false(self):
        assert DeterminationStore(_FakeDb(fail=True)).record(_det(), domain="weather") is False

    def test_record_many_counts_store_failures(self):
        summary = DeterminationStore(_FakeDb(fail=True)).record_many(
            [_det("A"), _det("B")], domain="weather"
        )
        assert summary.n_attempted == 2
        assert summary.n_recorded == 0
        assert summary.n_failed == 2


class TestTerminality:
    def test_a_usable_recorded_capture_is_terminal(self):
        summary = DeterminationStore(_FakeDb()).record_many([_det("A")], domain="weather")
        assert summary.terminal_tickers == {"A"}

    @pytest.mark.parametrize("status", ["determined", None, "closed", " finalized"])
    def test_a_usable_capture_the_venue_has_not_finalized_is_not_terminal(self, status):
        """#2326 round 2: `determined` carries a result, so `is_usable` alone retired it
        in-process, and the backfill's "ask until finalized" then waited for a restart
        while the 24h fallback settled on the one answer we had stopped re-reading.
        `' finalized'` is not `'finalized'` to the SQL either (`lower()`, no trim)."""
        summary = DeterminationStore(_FakeDb()).record_many(
            [_det("A", venue_status=status)], domain="weather"
        )
        assert summary.n_usable == 1, "usable — the verdict is evidence, just not final"
        assert summary.terminal_tickers == set()

    def test_finality_is_read_case_insensitively_like_the_sql(self):
        summary = DeterminationStore(_FakeDb()).record_many(
            [_det("A", venue_status="Finalized"), _det("B", venue_status="FINALIZED")],
            domain="weather",
        )
        assert summary.terminal_tickers == {"A", "B"}

    def test_an_unsettled_market_is_never_terminal(self):
        # "The venue has not settled this yet" must be re-asked, or the contract
        # is permanently uncaptured the moment it does settle.
        summary = DeterminationStore(_FakeDb()).record_many(
            [_det("A", venue_result="", venue_status="active")], domain="weather"
        )
        assert summary.terminal_tickers == set()
        assert summary.n_recorded == 1
        assert summary.n_usable == 0

    def test_a_failed_fetch_is_never_terminal(self):
        summary = DeterminationStore(_FakeDb()).record_many(
            [_det("A", venue_result=None, fetch_error="HTTP 503")], domain="weather"
        )
        assert summary.terminal_tickers == set()
        assert summary.n_fetch_error == 1

    def test_an_unverifiable_attachment_is_never_terminal(self):
        summary = DeterminationStore(_FakeDb()).record_many(
            [_det("A", venue_ticker="SOMETHING-ELSE")], domain="weather"
        )
        assert summary.terminal_tickers == set()
        assert summary.n_unverifiable == 1

    def test_a_usable_capture_whose_insert_failed_is_not_terminal(self):
        # Retiring it would leave the contract with no stored determination
        # forever — silent attrition, the failure ADR-031 predicts.
        summary = DeterminationStore(_FakeDb(fail=True)).record_many([_det("A")], domain="weather")
        assert summary.n_usable == 1
        assert summary.terminal_tickers == set()


class TestTheBackfillQuery:
    """Which SETTLED contracts still need asking about.

    Added after a panel round: capture eligibility drawn from OPEN rows alone
    leaks contracts settled before the venue finalised. This query is the second
    leg of the eligibility set, for them. It does not reach contracts held as
    positions (the sweep offers those to the capture directly, #2345) or contracts
    the settler dead-lettered (they never settle). It returns QUESTIONS, never answers.
    """

    def test_it_returns_the_contract_ids_the_db_yields(self):
        class _Reader:
            def __init__(self):
                self.calls = []

            def execute(self, q, p=None):  # pragma: no cover - unused
                raise AssertionError("the backfill must not write")

            def fetch_all_dicts(self, q, p=None):
                self.calls.append((q, p))
                return [{"contract_id": "A"}, {"contract_id": "B"}, {"contract_id": None}]

        db = _Reader()
        out = uncaptured_settled_tickers(
            "weather", since=datetime(2026, 8, 1, tzinfo=UTC), limit=50, db=db
        )
        assert out == ["A", "B"]
        assert db.calls[0][1] == ("weather", datetime(2026, 8, 1, tzinfo=UTC), 50)

    def test_the_query_is_read_only_and_does_not_hide_quarantined_rows(self):
        from sibyl.reality import determination_store as mod

        sql = mod._UNCAPTURED_SETTLED.upper()
        for verb in ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER"):
            assert verb not in sql
        assert "QUARANTINED" not in sql
        # It must select only SETTLED, non-backtest rows lacking a USABLE capture.
        for needed in (
            "SETTLED_AT IS NOT NULL",
            "NOT COALESCE(L.IS_BACKTEST, FALSE)",
            "NOT EXISTS",
            "D.FETCH_ERROR IS NULL",
            "D.ATTACHMENT = 'CONFIRMED'",
        ):
            assert needed in sql, needed

    def test_a_failing_lookup_returns_empty_rather_than_raising(self):
        class _Boom:
            def execute(self, q, p=None):  # pragma: no cover - unused
                raise AssertionError

            def fetch_all_dicts(self, q, p=None):
                raise RuntimeError("relation does not exist")

        out = uncaptured_settled_tickers(
            "weather", since=datetime(2026, 8, 1, tzinfo=UTC), limit=50, db=_Boom()
        )
        assert out == []


class TestTheBackfillQueryCannotStarve:
    """Ordering and the usability predicates are part of the claim.

    A ticker the venue has rotated out answers 404 forever, and a 404 writes a
    `fetch_error` row, which does NOT satisfy the `NOT EXISTS`. Under
    `ORDER BY contract_id` a permanently dead alphabetical prefix would occupy the
    whole LIMIT and wall off every newly settled row behind it — the healer would
    never reach the rows it exists to heal.
    """

    def test_the_least_recently_asked_are_offered_first(self):
        from sibyl.reality import determination_store as mod

        sql = " ".join(mod._UNCAPTURED_SETTLED.upper().split())
        # Least recently asked first, never-asked before all (#2326 round 2), then newest
        # settlements first — the behaviour is pinned against Postgres in
        # test_the_backfill_is_a_queue_least_recently_asked_first.
        order_by = sql[sql.index("ORDER BY") :]
        assert order_by.index("MAX(D.FETCHED_AT)") < order_by.index("ASC NULLS FIRST")
        assert order_by.index("ASC NULLS FIRST") < order_by.index("NEWEST_SETTLED_AT DESC")
        assert "ORDER BY L.CONTRACT_ID" not in sql

    def test_an_empty_verdict_does_not_count_as_coverage(self):
        # Without both predicates a capture carrying `venue_result = ''` would
        # count as covered, the ticker would never be re-asked, and the exact leak
        # the backfill exists to heal would come back permanently.
        from sibyl.reality import determination_store as mod

        sql = " ".join(mod._UNCAPTURED_SETTLED.upper().split())
        assert "D.VENUE_RESULT IS NOT NULL" in sql
        assert "D.VENUE_RESULT <> ''" in sql

    def test_the_limit_is_applied_at_the_database(self):
        from sibyl.reality import determination_store as mod

        assert "LIMIT %s" in mod._UNCAPTURED_SETTLED


class TestTheBackfillAsksUntilTheVenueFinalizes:
    """#2325. Behaviour is pinned against Postgres in
    ``tests/integration/test_remediate_weather_from_venue.py``; these pin the two copies
    of the finality rule to each other, so the trader's backfill and the operator's
    ``--capture-missing`` cannot drift into different ideas of "final"."""

    def test_the_remediation_script_uses_the_same_finality_rule(self):
        import importlib.util
        from pathlib import Path

        from sibyl.reality import determination_store as mod

        path = Path(__file__).resolve().parents[3] / "scripts" / "remediate_weather_from_venue.py"
        spec = importlib.util.spec_from_file_location("remediate_wx_finality", path)
        assert spec and spec.loader
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)

        assert script._FINALIZED == mod._FINALIZED_SQL
        assert mod._FINALIZED_SQL in mod._UNCAPTURED_SETTLED
        assert script._FINALIZED in script._UNCAPTURED_SQL
        # ... and the outcome-review chronology (#2394 panel G2), excluded from BOTH the
        # correction and the release (the stuck invariant shares the release predicate).
        assert script._REVIEW_ROW == mod._REVIEW_ROW_SQL.replace("d.", "r.")
        assert script._FINAL_ROW == mod._FINAL_ROW_SQL.replace("d.", "f.")
        assert script._UNDER_REVIEW_EXISTS in script._LEDGER_VS_VENUE_SQL
        assert script._UNDER_REVIEW_EXISTS in script._UNQUARANTINE_SQL
        assert script._UNDER_REVIEW_EXISTS in script._STUCK_INVARIANT_SQL


class TestVenueVerdictsClassification:
    """The three states are disjoint, and one bad row is not a dead database."""

    @staticmethod
    def _db(rows):
        class _Db:
            def fetch_all_dicts(self, query, params=None):
                return rows

        return _Db()

    def test_a_ticker_lands_in_exactly_one_state(self):
        """The `continue` after each arm is what makes the docstring's "at most one"
        true, and nothing else does.

        An external reviewer named deleting the `continue` after `conflicted.add` as a
        mutation that survives the suite, and it did: a `{yes, no}` ticker would fall
        through and ALSO be written to `decided`, with a bool decided by set-iteration
        order. The settler checks `contradictory` first, so the settlement is unchanged
        and no behavioural test can see it — but `VenueVerdicts` would be handing every
        other future consumer a ticker that is simultaneously contradictory and decided
        `yes` or `no` depending on a hash seed.
        """
        from sibyl.reality.determination_store import venue_verdicts

        out = venue_verdicts(
            ["CLASH", "GARBLED", "CLEAN", "PRICED"],
            domain="weather",
            db=self._db(
                [
                    # Finalized captures, as ~99% of production rows are (#2325).
                    {"ticker": "CLASH", "final_verdicts": ["yes", "no"]},
                    {"ticker": "GARBLED", "final_verdicts": ["void"]},
                    {"ticker": "CLEAN", "final_verdicts": ["yes"]},
                    # A "last fair price" (#2393, round 1 F8): the fourth state.
                    {
                        "ticker": "PRICED",
                        "final_verdicts": ["scalar"],
                        "final_scalar_values": ["0.9900"],
                    },
                ]
            ),
        )
        assert out.contradictory == frozenset({"CLASH"})
        assert out.unreadable == frozenset({"GARBLED"})
        assert out.decided == {"CLEAN": True}
        assert out.fractional == {"PRICED": 99}
        # The property the mutation broke, asserted directly rather than inferred.
        states = [set(out.decided), out.contradictory, out.unreadable, set(out.fractional)]
        for i, a in enumerate(states):
            for b in states[i + 1 :]:
                assert a & b == set()
        assert out.lookup_failed is False

    def test_one_unreadable_row_does_not_report_the_whole_lookup_as_failed(self, caplog):
        """A poison row withholds itself; it must not impersonate a dead database.

        `lookup_failed` makes the settler pend its entire batch and skip the give-up
        window. Row data is persistent, so a row that raises would raise on every sweep
        and stall the whole weather book until a restart AND a code change — a
        deterministic bug wearing the costume of a transient outage.
        """
        import logging

        from sibyl.reality.determination_store import venue_verdicts

        class _Hostile:
            """Raises on the attribute access the loop makes."""

            def get(self, *_a, **_k):
                raise TypeError("row is not the shape you think")

        with caplog.at_level(logging.WARNING, logger="sibyl.reality.determination_store"):
            out = venue_verdicts(
                ["GOOD", "BAD"],
                domain="weather",
                db=self._db([{"ticker": "GOOD", "final_verdicts": ["no"]}, _Hostile()]),
            )
        assert out.lookup_failed is False, "one bad row is not a lookup failure"
        assert out.decided == {"GOOD": False}, "the healthy rows must still be classified"
        assert any("could not read a determination row" in r.getMessage() for r in caplog.records)

    def test_a_row_whose_ticker_reads_but_body_does_not_is_withheld_by_name(self, caplog):
        """The handler must FILE the ticker, not merely survive it.

        Three reviewers named mutations here that all survived: flipping `if ticker:`
        to `if not ticker:`, and deleting the `illegible.add` outright. Both leave the
        ticker in no set at all, which reads downstream as "the venue has not ruled" —
        the same disposition, so nothing behavioural caught it, and the wrong diagnosis
        for an operator. The existing hostile-row test could not catch it either,
        because its row fails at the ticker itself and is correctly unattributable.
        """
        import logging

        from sibyl.reality.determination_store import venue_verdicts

        class _BodyRaises(dict):
            def get(self, k, *a):
                if k == "ticker":
                    return "NAMED"
                raise TypeError("verdicts unreadable")

        with caplog.at_level(logging.WARNING, logger="sibyl.reality.determination_store"):
            out = venue_verdicts(
                ["NAMED", "FINE"],
                domain="weather",
                db=self._db(
                    [
                        _BodyRaises(),
                        {"ticker": "FINE", "final_verdicts": ["yes"]},
                    ]
                ),
            )
        assert out.unreadable == frozenset({"NAMED"}), (
            "a row we could identify but not read must be withheld BY NAME"
        )
        assert out.decided == {"FINE": True}
        assert out.lookup_failed is False
        assert out.contradictory == frozenset()


class TestFinalityDecidesTheVerdict:
    """#2325: the venue's FINALIZED captures are its verdict; `determined` alone is a
    verdict that has not finished, reported with when it was first seen."""

    T0 = datetime(2026, 9, 19, 12, 7, 20, tzinfo=UTC)

    @staticmethod
    def _verdicts(rows):
        from sibyl.reality.determination_store import venue_verdicts

        class _Db:
            def fetch_all_dicts(self, query, params=None):
                return rows

        return venue_verdicts([r["ticker"] for r in rows], domain="weather", db=_Db())

    def test_a_determined_only_verdict_is_decided_and_marked_unfinalized(self):
        out = self._verdicts(
            [
                {
                    "ticker": "D",
                    "final_verdicts": None,
                    "determined_verdicts": ["no"],
                    "first_unfinalized_at": self.T0,
                }
            ]
        )
        assert out.decided == {"D": False}
        assert out.unfinalized == {"D": self.T0}

    def test_a_finalized_capture_supersedes_a_different_determined_one(self):
        # The venue restated between the two states: that is not a contradiction.
        out = self._verdicts(
            [
                {
                    "ticker": "R",
                    "final_verdicts": ["no"],
                    "determined_verdicts": ["yes"],
                    "first_unfinalized_at": self.T0,
                }
            ]
        )
        assert out.decided == {"R": False}
        assert out.contradictory == frozenset()
        assert out.unfinalized == {}, "a finalized verdict is final, whatever preceded it"

    def test_finalized_captures_that_disagree_are_still_a_contradiction(self):
        out = self._verdicts([{"ticker": "F", "final_verdicts": ["yes", "no"]}])
        assert out.contradictory == frozenset({"F"})
        assert out.decided == {}

    def test_determined_captures_that_disagree_are_a_contradiction(self):
        out = self._verdicts(
            [
                {
                    "ticker": "DD",
                    "final_verdicts": None,
                    "determined_verdicts": ["yes", "no"],
                    "first_unfinalized_at": self.T0,
                }
            ]
        )
        assert out.contradictory == frozenset({"DD"})
        assert out.unfinalized == {}

    def test_a_determined_verdict_with_no_capture_time_is_withheld(self):
        # The cap cannot be measured without it; neither final nor overdue.
        out = self._verdicts(
            [{"ticker": "N", "final_verdicts": None, "determined_verdicts": ["yes"]}]
        )
        assert out.decided == {}
        assert out.unreadable == frozenset({"N"})

    def test_usable_captures_at_neither_settled_status_are_withheld(self):
        """#2326 round 2: a row reaches Python whenever ANY usable capture exists, and a
        capture at `active`/`closed`/NULL carries a result the venue has not settled on.
        With no finalized and no determined verdict there is nothing to read; the
        agreement check reports the same captures as unreadable."""
        out = self._verdicts(
            [
                {
                    "ticker": "OPEN",
                    "final_verdicts": None,
                    "determined_verdicts": None,
                    "first_unfinalized_at": None,
                }
            ]
        )
        assert out.decided == {}
        assert out.unreadable == frozenset({"OPEN"})
        assert out.contradictory == frozenset()


class TestTheSettlementBound:
    """The one comparison against VENUE_SETTLEMENT_BOUND, shared by the settler (#2395)
    and R3 (``scripts/check_r3.py``). The day end it takes is
    ``sibyl.domains.weather.parser.target_day_end``'s (tested beside the parser)."""

    def test_no_day_end_places_no_bound(self):
        from sibyl.reality.determination_store import past_venue_settlement_bound

        assert past_venue_settlement_bound(None, datetime.now(UTC)) is None

    def test_the_bound_is_inclusive_to_the_microsecond(self):
        from sibyl.reality.determination_store import (
            VENUE_SETTLEMENT_BOUND,
            past_venue_settlement_bound,
        )

        day_end = datetime(2025, 8, 17, tzinfo=UTC)
        edge = day_end + VENUE_SETTLEMENT_BOUND
        tick = timedelta(microseconds=1)
        assert past_venue_settlement_bound(day_end, edge - tick) is False
        assert past_venue_settlement_bound(day_end, edge) is False
        assert past_venue_settlement_bound(day_end, edge + tick) is True


class TestTheLastFairPrice:
    """#2393: a market the venue FINALIZED at a price (``result='scalar'``) is fractional
    only when its value is exactly a whole number of cents in [0, 1]; never a float."""

    @pytest.mark.parametrize(
        ("value", "cents"),
        [
            ("0.9900", 99),
            ("0.0100", 1),
            ("0.99", 99),
            ("1.0000", 100),
            ("1", 100),
            ("0", 0),
            ("0.0000", 0),
            ("0.5", 50),
            ("9.9E-1", 99),  # exponent notation, when exact (a known, harmless limit)
            ("0E+5", 0),
            ("0." + "99" + "0" * 40, 99),  # trailing zeros past the 28-digit context
            ("0." + "0" * 48, 0),  # zero, however spelled: never a "finer than a cent"
            ("0E+999999999", 0),  # and never a 10**huge
            # Round 2: a coefficient past int()'s 4,300-digit limit is still exact cents.
            ("0.99" + "0" * 5000, 99),
        ],
    )
    def test_an_exact_cent_value_parses(self, value, cents):
        from sibyl.reality.determination_store import settlement_value_cents

        assert settlement_value_cents(value) == cents
        assert type(settlement_value_cents(value)) is int

    @pytest.mark.parametrize(
        "value",
        [
            "0.995",  # finer than a cent
            "0.9901",
            "1.01",  # above 1
            "1.0001",
            "-0.01",  # below 0
            "",
            " 0.99",  # padded
            "0.99 ",
            "abc",
            "NaN",
            "Infinity",
            None,
            0.99,  # a float is never money
            99,
            # Round 1, F4: sub-cent past the Decimal context's 28 digits. ``dollars * 100``
            # rounded these to whole cents; exact integer arithmetic does not.
            "0.99000000000000000000000000000001",
            "0." + "9" * 40,
            "1E-999999999",  # finer than a cent, and no 10**huge is ever built
            "1E+999999999",
            "0.99" + "0" * 5000 + "1",  # round 2: a long sub-cent value, refused, not raised
        ],
    )
    def test_anything_else_is_refused(self, value):
        from sibyl.reality.determination_store import settlement_value_cents

        assert settlement_value_cents(value) is None

    @staticmethod
    def _verdicts(row):
        from sibyl.reality.determination_store import venue_verdicts

        class _Db:
            def fetch_all_dicts(self, query, params=None):
                return [row]

        return venue_verdicts([row["ticker"]], domain="weather", db=_Db())

    def test_a_finalized_scalar_with_one_exact_value_is_fractional(self):
        out = self._verdicts(
            {"ticker": "B80", "final_verdicts": ["scalar"], "final_scalar_values": ["0.9900"]}
        )
        assert out.fractional == {"B80": 99}
        assert "B80" not in out.decided and "B80" not in out.unreadable

    @pytest.mark.parametrize(
        ("row", "why"),
        [
            ({"final_verdicts": ["scalar"], "final_scalar_values": [None]}, "a pre-073 NULL"),
            ({"final_verdicts": ["scalar"]}, "no value column at all"),
            ({"final_verdicts": ["scalar"], "final_scalar_values": ["0.99", "0.98"]}, "two"),
            ({"final_verdicts": ["scalar"], "final_scalar_values": ["0.995"]}, "sub-cent"),
            (
                {"determined_verdicts": ["scalar"], "first_unfinalized_at": datetime.now(UTC)},
                "determined only",
            ),
        ],
    )
    def test_any_other_scalar_shape_stays_unreadable(self, row, why):
        out = self._verdicts({"ticker": "B80", **row})
        assert out.fractional == {}, why
        assert "B80" in out.unreadable, why

    def test_control_a_yes_no_market_is_unchanged(self):
        out = self._verdicts(
            {"ticker": "T70", "final_verdicts": ["no"], "final_scalar_values": None}
        )
        assert (out.decided, out.fractional) == ({"T70": False}, {})

    def test_two_spellings_of_one_price_are_one_price(self):
        # Round 1, F5: unanimity is over the PARSED cents, not the venue's strings.
        out = self._verdicts(
            {
                "ticker": "B80",
                "final_verdicts": ["scalar"],
                "final_scalar_values": ["0.99", "0.9900"],
            }
        )
        assert out.fractional == {"B80": 99}

    @pytest.mark.parametrize(
        "values",
        [["0.99", "abc"], ["0.9900", "0.995"], ["abc"]],
        ids=["junk", "sub-cent", "only-junk"],
    )
    def test_a_member_that_does_not_parse_keeps_the_capture_unreadable(self, values):
        out = self._verdicts(
            {"ticker": "B80", "final_verdicts": ["scalar"], "final_scalar_values": values}
        )
        assert out.fractional == {} and "B80" in out.unreadable


class TestSettleable:
    """The ONE place the finality policy lives: final now; determined-only after 24h."""

    T0 = datetime(2026, 9, 19, 12, 0, tzinfo=UTC)

    @staticmethod
    def _v(decided, unfinalized=None):
        from sibyl.reality.determination_store import VenueVerdicts

        return VenueVerdicts(
            decided=decided, contradictory=frozenset(), unfinalized=unfinalized or {}
        )

    def test_a_finalized_verdict_settles_at_once(self):
        from sibyl.reality import determination_store as ds

        v = self._v({"A": True})
        assert ds.settleable(v, "A", now=self.T0) == (True, ds.SETTLE_REASON_FINAL)
        assert ds.SETTLE_REASON_FINAL == "venue_determination"

    @pytest.mark.parametrize(
        ("waited", "expected"),
        [
            (timedelta(hours=24) - timedelta(seconds=1), None),
            (timedelta(hours=24), (False, "venue_determined_unfinalized")),
            (timedelta(hours=30), (False, "venue_determined_unfinalized")),
        ],
        ids=["one-second-short-waits", "at-the-cap-settles", "past-the-cap-settles"],
    )
    def test_a_determined_verdict_waits_up_to_the_cap_then_settles_visibly(self, waited, expected):
        from sibyl.reality import determination_store as ds

        v = self._v({"D": False}, {"D": self.T0})
        assert ds.settleable(v, "D", now=self.T0 + waited) == expected

    def test_no_verdict_is_not_settleable(self):
        from sibyl.reality import determination_store as ds

        assert ds.settleable(self._v({}), "X", now=self.T0) is None

    def test_both_settle_reasons_count_as_inherited(self):
        from sibyl.reality import determination_store as ds

        assert ds.INHERITED_SETTLE_REASONS == frozenset(
            {"venue_determination", "venue_determined_unfinalized"}
        )


class TestVenueVerdictsAsOf:
    """The weather live gate reads look-1 AS OF the look (tau, 2026-09-30, from #2395's
    verify). ``as_of=None``, every other caller, must be exactly what it was: the same
    statement byte for byte, the same parameters, the same reading of what comes back."""

    #: sha256 of ``_VERDICTS_FOR_TICKERS``, the statement every caller (``as_of=None``)
    #: sends. A change to it must be deliberate and moves this pin with it: S3a-2a pinned
    #: main's bytes (4ea8d3f2..., c02b44c20) when ``as_of`` arrived; #2393 added the
    #: ``final_scalar_values`` aggregate (8776bed4...); #2394 (R4 B6) added the outcome
    #: review aggregates and admits confirmed review and finalized rows. RE-DERIVED from
    #: the merged statement's text, never copied.
    MAIN_SHA256 = "4989468101e4e4cf014dba669938e00244d0e152d78513e6cb640e14e8bb7c21"
    AT = datetime(2026, 10, 15, tzinfo=UTC)
    KEYS = ["FINAL", "DETERMINED", "CLASH", "GARBLED", "RESTATED"]
    #: A mixed return: finalized, determined-only, contradictory, unreadable, restated.
    ROWS = [
        {"ticker": "FINAL", "final_verdicts": ["yes"]},
        {"ticker": "DETERMINED", "determined_verdicts": ["no"],
         "first_unfinalized_at": datetime(2026, 10, 14, 6, tzinfo=UTC)},
        {"ticker": "CLASH", "final_verdicts": ["yes", "no"]},
        {"ticker": "GARBLED", "final_verdicts": ["void"]},
        {"ticker": "RESTATED", "final_verdicts": ["no"], "determined_verdicts": ["yes"]},
    ]  # fmt: skip

    class _Rec:
        def __init__(self, rows):
            self.rows, self.calls = rows, []

        def fetch_all_dicts(self, query, params=None):
            self.calls.append((query, params))
            return self.rows

    def test_none_sends_the_statement_every_caller_sent_before(self):
        import hashlib

        from sibyl.reality import determination_store as ds

        db = self._Rec(self.ROWS)
        ds.venue_verdicts(self.KEYS, domain="weather", db=db)
        ((query, params),) = db.calls
        assert query is ds._VERDICTS_FOR_TICKERS
        assert params == ("weather", self.KEYS)
        assert hashlib.sha256(query.encode()).hexdigest() == self.MAIN_SHA256

    def test_as_of_adds_one_bound_and_its_parameter(self):
        from sibyl.reality import determination_store as ds

        db = self._Rec(self.ROWS)
        ds.venue_verdicts(self.KEYS, domain="weather", db=db, as_of=self.AT)
        ((query, params),) = db.calls
        assert query is ds._VERDICTS_FOR_TICKERS_AS_OF
        assert params == ("weather", self.KEYS, self.AT)
        before = ds._VERDICTS_FOR_TICKERS.splitlines()
        after = ds._VERDICTS_FOR_TICKERS_AS_OF.splitlines()
        assert len(before) == len(after)
        assert [(b, a) for b, a in zip(before, after) if b != a] == [
            ("", "   AND d.fetched_at <= %s")
        ]

    def test_the_same_rows_read_the_same_either_way(self):
        """The Python half is shared: whatever the statement returns is read identically."""
        from sibyl.reality.determination_store import venue_verdicts

        none = venue_verdicts(self.KEYS, domain="weather", db=self._Rec(self.ROWS))
        at = venue_verdicts(self.KEYS, domain="weather", db=self._Rec(self.ROWS), as_of=self.AT)
        for field in ("decided", "contradictory", "unreadable", "unfinalized", "lookup_failed"):
            assert getattr(none, field) == getattr(at, field), field
        assert none.decided == {"FINAL": True, "DETERMINED": False, "RESTATED": False}

    def test_a_naive_as_of_is_refused(self):
        from sibyl.reality.determination_store import venue_verdicts

        with pytest.raises(ValueError, match="tz-aware"):
            venue_verdicts(["X"], domain="weather", db=self._Rec([]), as_of=datetime(2026, 10, 15))


class TestFinalizedDueForReask:
    """#2396: the backfill's re-ask arm and its durable anchor. Fail-soft like the
    uncaptured arm, but an unreadable anchor is None, never "no anchor"."""

    def test_the_re_ask_statement_with_its_bounds(self):
        from sibyl.reality import determination_store as ds

        seen: list = []

        class _Db:
            def fetch_all_dicts(self, query, params=None):
                seen.append((query, params))
                return [{"contract_id": "KX-1"}, {"contract_id": None}]

        since = datetime(2026, 8, 17, tzinfo=UTC)
        review = datetime(2026, 9, 21, tzinfo=UTC)
        before = datetime(2026, 9, 24, tzinfo=UTC)
        kw = {"finalized_since": since, "review_since": review, "asked_before": before}
        out = ds.finalized_due_for_reask("weather", **kw, limit=7, db=_Db())
        assert out == ["KX-1"]
        # the placeholders in statement order: domain, the window, the review bound, the
        # cadence, the limit
        assert seen == [(ds._FINALIZED_DUE_FOR_REASK, ("weather", since, review, before, 7))]
        assert ds.finalized_due_for_reask("weather", **kw, limit=0, db=_Db()) == []
        assert len(seen) == 1  # no room left: not even asked

    def test_a_failed_re_ask_lookup_is_empty_never_a_raise(self):
        from sibyl.reality import determination_store as ds

        class _Db:
            def fetch_all_dicts(self, query, params=None):
                raise ConnectionError("down")

        t0 = datetime(2026, 9, 1, tzinfo=UTC)
        assert (
            ds.finalized_due_for_reask(
                "weather",
                finalized_since=t0,
                review_since=t0,
                asked_before=t0,
                limit=1,
                db=_Db(),
            )
            == []
        )

    def test_the_anchor_read(self):
        from sibyl.reality import determination_store as ds

        seen: list = []
        t0 = datetime(2026, 9, 1, tzinfo=UTC)

        class _Db:
            def fetch_all_dicts(self, query, params=None):
                seen.append((query, params))
                return [
                    {"ticker": "KX-1", "first_finalized_at": t0},
                    {"ticker": "KX-2", "first_finalized_at": None},
                ]

        assert ds.first_finalized_at(["KX-2", "KX-1", "KX-1", ""], db=_Db()) == {"KX-1": t0}
        assert seen == [(ds._FIRST_FINALIZED_AT, (["KX-1", "KX-2"],))]
        assert ds.first_finalized_at([], db=_Db()) == {}
        assert len(seen) == 1

    def test_an_unreadable_anchor_is_none_never_empty(self):
        from sibyl.reality import determination_store as ds

        class _Db:
            def fetch_all_dicts(self, query, params=None):
                raise ConnectionError("down")

        assert ds.first_finalized_at(["KX-1"], db=_Db()) is None


class TestOutcomeReview:
    """#2394 (R4 B6). Rule 7.1(a): "Settlement will occur on the date that the Outcome
    Review Committee reaches a determination"; the API shows the review as ``disputed`` /
    ``amended``. A review capture with no LATER finalized one blocks labelling, named,
    whatever the captures before it said. (The status FILTER is SQL: its real-Postgres half
    is ``tests/integration/test_r4_weather_pg.py``'s B6.)"""

    T = datetime(2026, 9, 27, 11, tzinfo=UTC)

    @staticmethod
    def _read(rows):
        from sibyl.reality.determination_store import venue_verdicts

        class _Db:
            def fetch_all_dicts(self, query, params=None):
                return rows

        return venue_verdicts([r["ticker"] for r in rows], domain="weather", db=_Db())

    @pytest.mark.parametrize(
        ("final_at", "blocked"),
        [
            (None, True),
            (datetime(2026, 9, 27, 10, tzinfo=UTC), True),  # finalized BEFORE the review
            (datetime(2026, 9, 27, 11, tzinfo=UTC), True),  # AT the review: not later
            (datetime(2026, 9, 27, 11, 0, 0, 1, tzinfo=UTC), False),  # a microsecond later
        ],
        ids=["never-finalized", "finalized-before", "finalized-at-the-same-instant", "later"],
    )
    def test_only_a_later_finalized_capture_releases_the_review(self, final_at, blocked):
        row = {
            "ticker": "X",
            "final_verdicts": ["no"] if final_at else None,
            "determined_verdicts": None if final_at else ["yes"],
            "first_unfinalized_at": None if final_at else self.T - timedelta(hours=30),
            "last_review_at": self.T,
            "last_final_at": final_at,
            "last_usable_final_at": final_at,
        }
        v = self._read([row])
        if blocked:
            assert v.under_review == frozenset({"X"})
            assert v.decided == {} and v.unfinalized == {}
            assert v.contradictory == frozenset() and v.unreadable == frozenset()
        else:
            assert v.under_review == frozenset() and v.decided == {"X": False}

    def test_a_review_outranks_a_contradiction_and_an_unreadable_value(self):
        v = self._read(
            [
                {"ticker": "CLASH", "final_verdicts": ["yes", "no"], "last_review_at": self.T},
                {"ticker": "VOID", "final_verdicts": ["void"], "last_review_at": self.T},
            ]
        )
        assert v.under_review == frozenset({"CLASH", "VOID"})
        assert v.contradictory == frozenset() and v.unreadable == frozenset()

    def test_a_review_only_ticker_is_blocked_never_unreadable(self):
        """A review capture with an empty result reaches the reader (the statement admits
        review rows whatever their result): blocked by name, not 'unreadable'."""
        v = self._read([{"ticker": "R", "last_review_at": self.T}])
        assert v.under_review == frozenset({"R"}) and v.unreadable == frozenset()

    def test_settleable_never_falls_back_across_a_review(self):
        from sibyl.reality.determination_store import settleable

        v = self._read(
            [
                {
                    "ticker": "D",
                    "determined_verdicts": ["yes"],
                    "first_unfinalized_at": self.T - timedelta(hours=30),
                    "last_review_at": self.T,
                }
            ]
        )
        assert settleable(v, "D", now=self.T + timedelta(days=3)) is None

    def test_control_without_a_review_nothing_changes(self):
        """The shape every unit fake returns (no review keys): decided as before."""
        v = self._read([{"ticker": "F", "final_verdicts": ["yes"]}])
        assert v.decided == {"F": True} and v.under_review == frozenset()


class TestOutcomeReviewRelease:
    """Panel round 1 (#2394): what a RELEASED review reads, and the B11 shape kept."""

    T = datetime(2026, 9, 27, 11, tzinfo=UTC)

    _read = staticmethod(TestOutcomeReview._read)

    def test_released_by_a_finalized_capture_with_no_readable_result_is_unreadable(self):
        """G3: a later finalized '' releases the block (``last_final_at`` reads every
        confirmed finalized row), but the pre-review verdict never comes back: unreadable."""
        later = self.T + timedelta(hours=5)
        v = self._read([{"ticker": "X", "final_verdicts": ["yes"], "last_review_at": self.T,
                         "last_final_at": later, "last_usable_final_at": self.T - timedelta(hours=1)}])  # fmt: skip
        assert v.under_review == frozenset() and v.decided == {}
        assert v.unreadable == frozenset({"X"})

    def test_yes_review_then_no_reads_contradictory_released_is_not_scoreable(self):
        later = self.T + timedelta(hours=5)
        v = self._read([{"ticker": "X", "final_verdicts": ["yes", "no"], "last_review_at": self.T,
                         "last_final_at": later, "last_usable_final_at": later}])  # fmt: skip
        assert v.contradictory == frozenset({"X"}) and v.under_review == frozenset()

    def test_only_admitted_rows_and_no_review_is_absent_as_before(self):
        """A finalized capture with no result (R4 B11), now ADMITTED for the release clock:
        with no usable row and no review it is absent, exactly as before."""
        v = self._read([{"ticker": "G", "last_final_at": self.T, "any_usable": False}])
        assert (v.decided, v.unreadable, v.under_review) == ({}, frozenset(), frozenset())

    def test_a_review_released_only_by_rows_with_no_result_is_unreadable_never_absent(self):
        """Round 2 (unpaired half of the absent guard): the same admitted-only shape WITH a
        review that a later finalized '' released is ``unreadable``. Dropping the guard's
        ``review_at is None`` half would read it as absent."""
        row = {"ticker": "G", "last_review_at": self.T, "last_final_at": self.T + timedelta(hours=1),
               "any_usable": False}  # fmt: skip
        v = self._read([row])
        assert v.unreadable == frozenset({"G"}) and v.under_review == frozenset()

    def test_a_price_settle_under_review_is_under_review_never_fractional(self):
        """Post-rebase (a), B6 over B3 (#2393): the venue settled at a last fair price,
        then put the market under review. The review outranks the price; a later
        finalized capture at that price releases it into ``fractional``. CONTROL: the same
        price with no review is fractional."""
        later = self.T + timedelta(hours=5)
        scalar = {"final_verdicts": ["scalar"], "final_scalar_values": ["0.9900"]}
        v = self._read(
            [
                {"ticker": "UNDER", **scalar, "last_review_at": self.T,
                 "last_final_at": self.T - timedelta(hours=1),
                 "last_usable_final_at": self.T - timedelta(hours=1)},
                {"ticker": "RELEASED", **scalar, "last_review_at": self.T,
                 "last_final_at": later, "last_usable_final_at": later},
                {"ticker": "PLAIN", **scalar},
            ]
        )  # fmt: skip
        assert v.under_review == frozenset({"UNDER"})
        assert v.fractional == {"RELEASED": 99, "PLAIN": 99}
        assert v.decided == {} and v.unreadable == frozenset()

    def test_the_clocks_read_the_admission_predicates(self):
        """G5: ``last_review_at`` and ``last_final_at`` FILTER on the same predicates the
        WHERE admits. Today the WHERE makes a bare status FILTER equivalent; this pin keeps
        a later WHERE change from letting a failed fetch or another market's answer move
        either clock."""
        from sibyl.reality import determination_store as ds

        s = ds._VERDICTS_FOR_TICKERS
        assert f"FILTER (WHERE {ds._REVIEW_ROW_SQL}) AS last_review_at" in s
        assert f"FILTER (WHERE {ds._FINAL_ROW_SQL}) AS last_final_at" in s
        assert ds._REVIEW_ROW_SQL in s.split(" WHERE d.domain")[1]
        assert ds._FINAL_ROW_SQL in s.split(" WHERE d.domain")[1]


def test_settleable_refuses_a_reviewed_ticker_first_even_if_decided():
    """Panel G7: belt and braces. ``venue_verdicts`` never puts a ticker in both sets, so
    this is built by hand: the guard is the FIRST thing ``settleable`` checks."""
    from sibyl.reality.determination_store import VenueVerdicts, settleable

    v = VenueVerdicts(decided={"X": True}, contradictory=frozenset(), under_review=frozenset({"X"}))
    assert settleable(v, "X", now=datetime(2026, 10, 1, tzinfo=UTC)) is None
    control = VenueVerdicts(decided={"X": True}, contradictory=frozenset())
    assert settleable(control, "X", now=datetime(2026, 10, 1, tzinfo=UTC)) is not None
