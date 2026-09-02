"""The acted cohort, and the error bar a gate must read beside it.

Rewritten after panel review of the first draft, which ran a SECOND query
windowed by ``settled_at >= now() - window_days``. The scalar/CRPS paths window
by ``scalar_window_events`` (an EVENT count), so that query described a
different set of rows than the series it annotated — for crypto above all, the
domain the whole repair exists for. The count is now derived from the cohort
rows the series was actually computed from.
"""

from __future__ import annotations

import os

import pytest

from sibyl.monitoring.scoreboard import (
    _CRPS_LEDGER_SELECT,
    _LEDGER_SELECT,
    _SCALAR_LEDGER_SELECT,
    ScoreboardSubscriber,
)

#: `tests/unit/monitoring/conftest.py` points DB_HOST/DB_PORT at a closed port
#: for EVERY test in this package so a stray unit test cannot touch a real
#: database. It has no integration exemption, so an integration test here is
#: silently unrunnable unless it restores the real values — and a skipped
#: integration test renders green while proving nothing. Captured at import,
#: which happens before that autouse fixture rewrites them; the conftest's own
#: docstring names this as the sanctioned escape ("a test that wants a live DB
#: re-sets the relevant var in its body, which runs afterward and wins").
_REAL_DB_ENV = {k: os.environ.get(k) for k in ("DB_HOST", "DB_PORT", "DB_NAME", "DB_USER")}


def _row(cid, *, acted=None, count=None, event=None):
    r: dict = {"contract_id": cid}
    if acted is not None:
        r["contract_acted"] = acted
    if count is not None:
        r["approval_count"] = count
    if event is not None:
        r["scalar_bracket_event_id"] = event
    return r


class TestActedCounts:
    def test_it_counts_contracts_the_book_acted_on(self):
        rows = [_row("A", acted=True), _row("B", acted=False), _row("C", acted=True)]
        assert ScoreboardSubscriber._acted_counts(rows) == {"acted_contracts": 2}

    def test_zero_is_a_measurement_not_an_absence(self):
        # The whole point: a series whose cohort was never traded must SAY zero.
        rows = [_row("A", acted=False), _row("B", acted=False)]
        assert ScoreboardSubscriber._acted_counts(rows) == {"acted_contracts": 0}

    def test_one_contract_with_many_rows_counts_once_never_sums(self):
        # approval_count is a PER-ROW counter and one crypto contract was observed
        # with 85 open rows. Summing reports a multiple of the real decisions.
        rows = [_row("A", count=3), _row("A", count=40), _row("A", count=42)]
        assert ScoreboardSubscriber._acted_counts(rows)["acted_contracts"] == 1

    def test_scalar_path_also_reports_the_series_own_unit(self):
        # The scalar/CRPS headline is an RPS/CRPS over n_events, so a contract
        # count sitting beside it is a different denominator.
        rows = [
            _row("E1-B1", count=1, event="E1"),
            _row("E1-B2", count=0, event="E1"),
            _row("E2-B1", count=2, event="E2"),
            _row("E3-B1", count=0, event="E3"),
        ]
        out = ScoreboardSubscriber._acted_counts(rows, event_key="scalar_bracket_event_id")
        assert out == {"acted_contracts": 2, "acted_events": 2}

    def test_binary_path_reports_no_event_count(self):
        # Binary series have no event partition; inventing one would be a fiction.
        assert "acted_events" not in ScoreboardSubscriber._acted_counts([_row("A", acted=True)])

    def test_a_cohort_with_neither_column_reports_zero_not_a_crash(self):
        assert ScoreboardSubscriber._acted_counts([{"contract_id": "A"}]) == {"acted_contracts": 0}


class TestCohortQueriesCarryTheFlag:
    def test_binary_uses_a_window_aggregate_so_dedup_cannot_hide_an_approval(self):
        # DISTINCT ON keeps the EARLIEST row while an approval stamps the earliest
        # OPEN one. Postgres evaluates window functions before DISTINCT ON, so the
        # surviving row must already carry the contract-level answer.
        assert "bool_or(approval_count > 0) OVER (PARTITION BY contract_id)" in _LEDGER_SELECT
        assert "contract_acted" in _LEDGER_SELECT

    @pytest.mark.parametrize("q", [_SCALAR_LEDGER_SELECT, _CRPS_LEDGER_SELECT])
    def test_scalar_and_crps_carry_the_raw_counter(self, q):
        assert "approval_count" in q

    @pytest.mark.parametrize("q", [_LEDGER_SELECT, _SCALAR_LEDGER_SELECT, _CRPS_LEDGER_SELECT])
    def test_no_cohort_query_sums_the_counter(self, q):
        assert "sum(approval_count" not in q.lower().replace(" ", "")


class TestLedgerHealthIsScopedToTheSeries:
    class _Ledger:
        unmatched_settlements = 4
        skipped_missing_identity = 1
        unmatched_approvals = 47  # process-global total across ALL domains
        unmatched_approvals_by_model = {("crypto_v16b", 3): 47}

    def _sub(self, ledger):
        s = ScoreboardSubscriber.__new__(ScoreboardSubscriber)
        s._ledger = ledger
        return s

    def test_it_reports_only_this_models_unmatched_approvals(self):
        # The named defect: one ledger serves every domain, so the bare total
        # would report crypto's 47 dropped approvals on weather's series point.
        out = self._sub(self._Ledger())._ledger_health("weather_v2", 1)
        assert out["ledger_unmatched_approvals_this_model"] == 0

    def test_the_owning_model_sees_its_own_count(self):
        out = self._sub(self._Ledger())._ledger_health("crypto_v16b", 3)
        assert out["ledger_unmatched_approvals_this_model"] == 47

    def test_the_process_global_total_is_never_stamped_unscoped(self):
        out = self._sub(self._Ledger())._ledger_health("crypto_v16b", 3)
        assert "ledger_unmatched_approvals" not in out

    def test_absent_ledger_yields_no_keys_rather_than_zeros(self):
        # Absent and zero are different claims; zeros would assert a measurement.
        assert self._sub(None)._ledger_health("m", 1) == {}

    def test_a_ledger_without_the_map_omits_only_that_key(self):
        class Old:
            unmatched_settlements = 2

        out = self._sub(Old())._ledger_health("m", 1)
        assert out == {"ledger_unmatched_settlements": 2}


@pytest.mark.integration
def test_window_aggregate_survives_distinct_on_against_real_pg(monkeypatch):
    """The design's load-bearing claim, provable only by a real database.

    ``_LEDGER_SELECT`` dedups with ``DISTINCT ON (contract_id) ... ORDER BY
    predicted_at ASC`` — it keeps the EARLIEST row. An approval stamps the
    earliest OPEN row. So a contract carrying an earlier ALREADY-SETTLED row has
    its approval recorded on a row the dedup discards, and reading
    ``approval_count`` off the survivor would report the contract as never
    traded. That hazard is exactly why the first draft ran a separate query.

    The fix relies on Postgres evaluating window functions BEFORE ``DISTINCT ON``,
    so ``bool_or(...) OVER (PARTITION BY contract_id)`` reaches the surviving row.
    A substring assertion cannot test that; only the engine can.
    """
    from datetime import UTC, datetime, timedelta

    from sibyl.db import SibylDatabase
    from sibyl.monitoring.scoreboard import _EPOCH_FLOOR, _LEDGER_SELECT, _SERIES_EPOCH

    for key, value in _REAL_DB_ENV.items():
        if value is not None:
            monkeypatch.setenv(key, value)
    try:
        db = SibylDatabase.from_env()
        db.execute_returning("SELECT 1", ())
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"no reachable Postgres: {type(exc).__name__}: {exc}")

    mid = "TEST-window-distincton-066"
    hazard, control = "TEST-WIN-HAZARD", "TEST-WIN-CONTROL"
    now = datetime.now(UTC).replace(microsecond=0)
    early, late = now - timedelta(days=2), now - timedelta(days=1)

    def _clean():
        db.execute(
            "DELETE FROM alpha_event_ledger WHERE contract_id IN (%s, %s)", (hazard, control)
        )

    _clean()
    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'crypto', 0, '/tmp/win', 'experimental') "
            "ON CONFLICT (model_id) DO NOTHING",
            (mid,),
        )
        # hazard: the APPROVAL lands on the LATER row; DISTINCT ON keeps the earlier.
        # control: same two-row shape, never approved.
        rows_to_seed = [
            (hazard, early, 0),
            (hazard, late, 3),
            (control, early, 0),
            (control, late, 0),
        ]
        for cid, pat, approvals in rows_to_seed:
            db.execute(
                "INSERT INTO alpha_event_ledger "
                "(prediction_id, model_id, model_version, domain, contract_id, predicted_prob, "
                " predicted_at, side_known, settled_at, outcome, approval_count) "
                "VALUES (gen_random_uuid(), %s, 0, 'crypto', %s, 0.6, %s, TRUE, %s, TRUE, %s)",
                (mid, cid, pat, now, approvals),
            )

        rows = db.fetch_all_dicts(
            _LEDGER_SELECT,
            (
                mid,
                0,
                "crypto",
                now - timedelta(days=30),
                _SERIES_EPOCH.get("crypto", _EPOCH_FLOOR),
            ),
        )
        by_cid = {str(r["contract_id"]): r for r in rows}
        assert set(by_cid) == {hazard, control}, f"dedup returned {sorted(by_cid)}"

        # The dedup really did keep the EARLIEST row — otherwise this test would
        # pass for the wrong reason (it would be reading the approved row directly).
        assert by_cid[hazard]["predicted_at"].replace(tzinfo=UTC) == early

        assert by_cid[hazard]["contract_acted"] is True, (
            "the approval landed on a row DISTINCT ON discarded; the window "
            "aggregate did not reach the surviving row"
        )
        assert by_cid[control]["contract_acted"] is False

        counts = ScoreboardSubscriber._acted_counts(list(rows))
        assert counts == {"acted_contracts": 1}
    finally:
        _clean()
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (mid,))
