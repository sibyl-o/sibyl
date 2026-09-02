"""The acted cohort, and the error bar a gate must read beside it.

Rewritten after panel review of the first draft, which ran a SECOND query
windowed by ``settled_at >= now() - window_days``. The scalar/CRPS paths window
by ``scalar_window_events`` (an EVENT count), so that query described a
different set of rows than the series it annotated — for crypto above all, the
domain the whole repair exists for. The count is now derived from the cohort
rows the series was actually computed from.
"""

from __future__ import annotations

import pytest

from sibyl.monitoring.scoreboard import (
    _CRPS_LEDGER_SELECT,
    _LEDGER_SELECT,
    _SCALAR_LEDGER_SELECT,
    ScoreboardSubscriber,
)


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
