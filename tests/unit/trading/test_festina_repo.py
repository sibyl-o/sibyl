"""Unit tests for FestinaRunRepository (mocked DB).

Integration tests that hit a real PG would live under tests/integration/
once devdb01 fixtures are wired up for festina_runs; these tests verify
the SQL/parameter shape and error paths with psycopg2-style mocks.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.trading.festina import ConvictionComposite, ConvictionScore, FestinaConfig
from sibyl.trading.festina.repo import FestinaRunRepository
from sibyl.trading.festina.runner import FestinaRunResult, _hash_composite_config

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def _mock_db_with_cursor(cursor_mock: MagicMock) -> MagicMock:
    """Build a db mock whose transaction() / get_connection() yield a conn
    whose cursor() yields `cursor_mock`."""
    db = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cursor_mock
    conn.cursor.return_value.__exit__.return_value = False
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    db.get_connection.return_value.__enter__.return_value = conn
    db.get_connection.return_value.__exit__.return_value = False
    return db


def _sample_result() -> FestinaRunResult:
    comp = ConvictionComposite(FestinaConfig(weights={"equities_v7": 1.0}, min_sources=1))
    score = ConvictionScore(
        ticker="AAPL",
        composite=0.5,
        by_source={"equities_v7": 0.5},
        acceleration=0.0,
        missing_sources=(),
        n_sources=1,
        timestamp=NOW,
    )
    return FestinaRunResult(
        as_of=NOW,
        scores={"AAPL": score},
        verdicts={"AAPL": "HOLD"},
        sources_fired=("equities_v7",),
        n_tickers_scored=1,
        briefing_md="# demo",
        config_hash=_hash_composite_config(comp),
    )


class TestInsertRunAndShadow:
    def test_single_transaction_spans_run_and_shadow_positions(self):
        # Regression for I6: insert_run + record_run as separate calls could
        # leave an orphan festina_runs row if the shadow insert fails. The
        # run-row INSERT and the festina_shadow_positions INSERT happen
        # inside one db.transaction() (atomicity property — this is what
        # the test name refers to).
        #
        # festina_shadow_pnl seeding (audit Phase 3, 2026-05-21) is a
        # *best-effort* follow-up that intentionally opens its own
        # transaction *after* the run+shadow_positions txn commits —
        # documented in repo.insert_run_and_shadow as "must not poison
        # the run itself". So db.transaction.call_count is 2: one
        # atomic run+shadow_positions txn, one best-effort shadow_pnl
        # seed. The atomicity that matters is run+shadow_positions,
        # asserted via the single cur.execute + single execute_values
        # observed before the with-block exits.
        from unittest.mock import patch

        cur = MagicMock()
        cur.fetchone.return_value = (99,)
        db = _mock_db_with_cursor(cur)
        repo = FestinaRunRepository(db=db)
        with patch("sibyl.trading.festina.repo.execute_values") as xv:
            run_id = repo.insert_run_and_shadow(_sample_result())

        assert run_id == 99
        # 1 atomic txn (run + shadow_positions) + 1 best-effort txn (shadow_pnl seed)
        assert db.transaction.call_count == 2
        # Run-row INSERT via cur.execute; festina_shadow_positions INSERT +
        # festina_shadow_pnl INSERT via execute_values (2 calls total).
        assert cur.execute.call_count == 1
        # festina_shadow_positions INSERT is always the first execute_values
        # call (issued before the shadow_pnl seed).
        shadow_sql = xv.call_args_list[0][0][1]
        assert "festina_shadow_positions" in shadow_sql
        assert "VALUES %s" in shadow_sql
        assert "ON CONFLICT (run_id, ticker) DO NOTHING" in shadow_sql

    def test_shadow_rows_bound_to_returned_run_id(self):
        from unittest.mock import patch

        cur = MagicMock()
        cur.fetchone.return_value = (42,)
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        with patch("sibyl.trading.festina.repo.execute_values") as xv:
            repo.insert_run_and_shadow(_sample_result())
        shadow_rows = xv.call_args[0][2]
        assert all(row[0] == 42 for row in shadow_rows)

    def test_empty_scores_skips_shadow_insert(self):
        from unittest.mock import patch

        cur = MagicMock()
        cur.fetchone.return_value = (1,)
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        empty_result = FestinaRunResult(
            as_of=NOW,
            scores={},
            verdicts={},
            sources_fired=(),
            n_tickers_scored=0,
            briefing_md="empty",
            config_hash="abc",
        )
        with patch("sibyl.trading.festina.repo.execute_values") as xv:
            repo.insert_run_and_shadow(empty_result)
        xv.assert_not_called()

    def test_publishes_run_completed_after_both_inserts(self):
        from unittest.mock import patch

        cur = MagicMock()
        cur.fetchone.return_value = (42,)
        event_bus = MagicMock()
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur), event_bus=event_bus)
        with patch("sibyl.trading.festina.repo.execute_values"):
            repo.insert_run_and_shadow(_sample_result())
        # Publish should happen exactly once, for the full run+shadow.
        event_bus.publish_cross_domain.assert_called_once()
        assert event_bus.publish_cross_domain.call_args[0][0] == "festina.run_completed"


class TestInsertRun:
    def test_returns_generated_run_id(self):
        cur = MagicMock()
        cur.fetchone.return_value = (42,)
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        run_id = repo.insert_run(_sample_result(), notes="test")
        assert run_id == 42

    def test_publishes_run_completed_event(self):
        cur = MagicMock()
        cur.fetchone.return_value = (42,)
        event_bus = MagicMock()
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur), event_bus=event_bus)
        repo.insert_run(_sample_result(), notes="test")
        event_bus.publish_cross_domain.assert_called_once()
        call = event_bus.publish_cross_domain.call_args
        assert call[0][0] == "festina.run_completed"
        assert call[0][1] == "equities"
        payload = call[0][2]
        assert payload["run_id"] == 42
        assert "config_hash" in payload
        assert "sources_fired" in payload

    def test_publish_failure_does_not_poison_run(self, caplog):
        import logging

        cur = MagicMock()
        cur.fetchone.return_value = (42,)
        bad_bus = MagicMock()
        bad_bus.publish_cross_domain.side_effect = ConnectionError("pg down")
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur), event_bus=bad_bus)
        with caplog.at_level(logging.WARNING):
            run_id = repo.insert_run(_sample_result())
        assert run_id == 42  # still returns the inserted run_id
        assert any("publish failed" in rec.message for rec in caplog.records)

    def test_no_event_bus_skips_publish_cleanly(self):
        # Most test / dev flows don't have a bus configured. No-bus is valid.
        cur = MagicMock()
        cur.fetchone.return_value = (42,)
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur), event_bus=None)
        # Should not raise.
        assert repo.insert_run(_sample_result()) == 42

    def test_sql_parameters_include_required_fields(self):
        cur = MagicMock()
        cur.fetchone.return_value = (1,)
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        repo.insert_run(_sample_result(), notes="test")

        # Inspect the parameterized call: args[1] is the params tuple.
        call_args = cur.execute.call_args
        sql, params = call_args[0]
        assert "INSERT INTO festina_runs" in sql
        assert "%s::jsonb" in sql  # scores cast
        # Params order: run_at, config_hash, n_tickers, n_sources, scores, briefing_md, notes
        assert params[0] == NOW
        assert isinstance(params[1], str)  # config_hash
        assert params[2] == 1  # n_tickers
        assert params[3] == 1  # n_sources (one fired)
        # Scores are JSON-encoded and can round-trip.
        scores_payload = json.loads(params[4])
        assert "AAPL" in scores_payload
        assert params[5] == "# demo"  # briefing
        assert params[6] == "test"  # notes


class TestGetLatest:
    def test_returns_none_when_table_empty(self):
        cur = MagicMock()
        cur.fetchone.return_value = None
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        assert repo.get_latest() is None

    def test_returns_dict_with_all_columns(self):
        cur = MagicMock()
        cur.fetchone.return_value = (
            7,  # run_id
            NOW,  # run_at
            "abc123",  # config_hash
            10,  # n_tickers
            3,  # n_sources
            {"AAPL": {"composite": 0.5}},  # scores JSONB
            "# brief",  # briefing_md
            {},  # operator_override JSONB
            "weekly run",  # notes
        )
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        row = repo.get_latest()
        assert row is not None
        assert row["run_id"] == 7
        assert row["config_hash"] == "abc123"
        assert row["briefing_md"] == "# brief"
        assert row["scores"]["AAPL"]["composite"] == 0.5


class TestUpsertSourceStats:
    """Coverage for migration 017's horizon_days composite-PK behavior."""

    def _rows(self) -> list[dict[str, object]]:
        return [
            {
                "source": "equities_v7",
                "n_observations": 100,
                "n_periods": 5,
                "mean_ic": 0.10,
                "std_ic": 0.05,
                "ic_ir": 2.0,
            }
        ]

    def test_default_horizon_is_90(self):
        from unittest.mock import patch

        cur = MagicMock()
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        with patch("sibyl.trading.festina.repo.execute_values") as xv:
            n = repo.upsert_source_stats(self._rows())

        assert n == 1
        bound_rows = xv.call_args[0][2]
        # Schema-bound row order: source, horizon_days, n_obs, n_periods,
        # mean_ic, std_ic, ic_ir, refit_run_id.
        assert bound_rows[0][0] == "equities_v7"
        assert bound_rows[0][1] == 90  # default horizon

    def test_explicit_horizon_30_propagates(self):
        from unittest.mock import patch

        cur = MagicMock()
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        with patch("sibyl.trading.festina.repo.execute_values") as xv:
            repo.upsert_source_stats(self._rows(), horizon_days=30)
        bound_rows = xv.call_args[0][2]
        assert bound_rows[0][1] == 30

    def test_sql_uses_composite_pk_on_conflict(self):
        from unittest.mock import patch

        cur = MagicMock()
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        with patch("sibyl.trading.festina.repo.execute_values") as xv:
            repo.upsert_source_stats(self._rows(), horizon_days=30)
        sql = xv.call_args[0][1]
        assert "festina_source_stats" in sql
        assert "(source, horizon_days)" in sql  # composite PK
        assert "horizon_days" in sql.split("VALUES")[0]  # column listed

    def test_empty_rows_returns_0_no_db_call(self):
        from unittest.mock import patch

        cur = MagicMock()
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        with patch("sibyl.trading.festina.repo.execute_values") as xv:
            n = repo.upsert_source_stats([])
        assert n == 0
        xv.assert_not_called()


class TestGetSourceStats:
    def test_default_horizon_90_filters_query(self):
        cur = MagicMock()
        cur.fetchall.return_value = []
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        repo.get_source_stats()
        sql, params = cur.execute.call_args[0]
        assert "horizon_days = %s" in sql
        assert params == (90,)

    def test_explicit_horizon_30_filters_query(self):
        cur = MagicMock()
        cur.fetchall.return_value = []
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        repo.get_source_stats(horizon_days=30)
        params = cur.execute.call_args[0][1]
        assert params == (30,)

    def test_returns_dict_with_horizon_days_key(self):
        cur = MagicMock()
        cur.fetchall.return_value = [
            ("equities_v7", 30, 100, 5, 0.10, 0.05, 2.0, NOW, 42),
        ]
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        out = repo.get_source_stats(horizon_days=30)
        assert "equities_v7" in out
        row = out["equities_v7"]
        assert row["horizon_days"] == 30
        assert row["n_observations"] == 100
        assert row["mean_ic"] == 0.10


class TestSetOperatorOverride:
    def test_updates_existing_row(self):
        cur = MagicMock()
        cur.fetchone.return_value = (5,)  # row existed
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        repo.set_operator_override(5, {"AAPL": "HOLD", "XOM": "EXIT"})
        # Confirm RETURNING was used so rowcount issues don't matter.
        call_args = cur.execute.call_args
        sql, params = call_args[0]
        assert "UPDATE festina_runs" in sql
        assert "RETURNING run_id" in sql
        override_payload = json.loads(params[0])
        assert override_payload == {"AAPL": "HOLD", "XOM": "EXIT"}
        assert params[1] == 5

    def test_missing_row_raises_lookup_error(self):
        cur = MagicMock()
        cur.fetchone.return_value = None
        repo = FestinaRunRepository(db=_mock_db_with_cursor(cur))
        with pytest.raises(LookupError, match="999 not found"):
            repo.set_operator_override(999, {"AAPL": "HOLD"})
