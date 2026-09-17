"""The store appends; it never rewrites (ADR-031 §1.0).

A second capture of the same market APPENDS. Two captures that disagree are the
interesting case — a venue restatement, or a capture path that is not stable — and
an upsert would destroy exactly that evidence. Migration 069 enforces this in the
database with a BEFORE UPDATE OR DELETE trigger; these tests hold the Python half.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

from sibyl.reality.determination_store import (
    DeterminationStore,
    capture_determinations,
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


class TestAppendOnly:
    def test_insert_carries_the_venue_fields_verbatim(self):
        db = _FakeDb()
        assert DeterminationStore(db).record(_det(), domain="weather") is True
        query, params = db.calls[0]
        assert query.strip().upper().startswith("INSERT INTO VENUE_DETERMINATION")
        # (determination_id, venue_ticker, venue_result, venue_status, ...)
        assert params[1] == "KXHIGHCHI-26SEP16-T71"
        assert params[2] == "no"
        assert params[3] == "finalized"
        assert params[10] == "weather"  # domain — ours, labelled
        assert params[11] == "confirmed"  # attachment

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
        assert {call[1][2] for call in db.calls} == {"no", "yes"}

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


class TestCaptureDeterminations:
    def test_empty_input_is_a_no_op(self):
        db = _FakeDb()
        summary = capture_determinations([], domain="weather", db=db)
        assert summary.n_attempted == 0
        assert db.calls == []

    def test_a_raising_fetcher_never_escapes(self):
        def _boom(_tickers):
            raise RuntimeError("network gone")

        summary = capture_determinations(["A", "B"], domain="weather", db=_FakeDb(), fetcher=_boom)
        assert summary.n_attempted == 2
        assert summary.n_failed == 2

    def test_fetcher_output_is_appended(self):
        db = _FakeDb()
        summary = capture_determinations(
            ["A", "B"],
            domain="weather",
            db=db,
            fetcher=lambda tickers: (_det(t) for t in tickers),
        )
        assert summary.n_recorded == 2
        assert summary.terminal_tickers == {"A", "B"}
