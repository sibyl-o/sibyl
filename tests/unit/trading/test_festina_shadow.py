"""Unit tests for FestinaShadowPortfolio (mocked DB)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from sibyl.trading.festina import ConvictionComposite, ConvictionScore, FestinaConfig
from sibyl.trading.festina_runner import FestinaRunResult, _hash_composite_config
from sibyl.trading.festina_shadow import FestinaShadowPortfolio

NOW = datetime(2026, 4, 18, 12, 0, 0, tzinfo=UTC)


def _mock_db_with_cursor(cur: MagicMock) -> MagicMock:
    db = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    db.get_connection.return_value.__enter__.return_value = conn
    db.get_connection.return_value.__exit__.return_value = False
    return db


def _result(tickers: dict[str, tuple[float, float, str]]) -> FestinaRunResult:
    # tickers: {ticker: (composite, acceleration, verdict)}
    comp = ConvictionComposite(FestinaConfig(weights={"equities_v7": 1.0}, min_sources=1))
    scores = {
        t: ConvictionScore(
            ticker=t,
            composite=c,
            by_source={},
            acceleration=a,
            missing_sources=(),
            n_sources=1,
            timestamp=NOW,
        )
        for t, (c, a, _v) in tickers.items()
    }
    verdicts = {t: v for t, (_c, _a, v) in tickers.items()}
    return FestinaRunResult(
        as_of=NOW,
        scores=scores,
        verdicts=verdicts,
        sources_fired=("equities_v7",),
        n_tickers_scored=len(tickers),
        briefing_md="# demo",
        config_hash=_hash_composite_config(comp),
    )


class TestRecordRun:
    def test_inserts_one_row_per_ticker(self):
        cur = MagicMock()
        repo = FestinaShadowPortfolio(db=_mock_db_with_cursor(cur))
        result = _result(
            {"AAPL": (0.5, 0.8, "HOLD"), "XOM": (-0.5, -0.8, "EXIT"), "MSFT": (0.0, 0.0, "WATCH")}
        )
        count = repo.record_run(run_id=7, result=result)
        assert count == 3
        # executemany should have been called with 3 rows.
        call_args = cur.executemany.call_args
        sql, rows = call_args[0]
        assert "INSERT INTO festina_shadow_positions" in sql
        assert len(rows) == 3
        # Each row: (run_id, ticker, verdict, composite, acceleration)
        for row in rows:
            assert row[0] == 7
            assert row[1] in {"AAPL", "XOM", "MSFT"}
            assert row[2] in {"HOLD", "WATCH", "TRIM", "EXIT"}

    def test_on_conflict_do_nothing_in_sql(self):
        # Regression for C3: retry on same (run_id, ticker) previously aborted
        # the executemany batch mid-flight, silently dropping remaining rows.
        # ON CONFLICT DO NOTHING makes retries fully idempotent.
        cur = MagicMock()
        repo = FestinaShadowPortfolio(db=_mock_db_with_cursor(cur))
        result = _result({"AAPL": (0.5, 0.8, "HOLD")})
        repo.record_run(run_id=1, result=result)
        sql = cur.executemany.call_args[0][0]
        assert "ON CONFLICT (run_id, ticker) DO NOTHING" in sql

    def test_empty_scores_returns_zero_no_execute(self):
        cur = MagicMock()
        repo = FestinaShadowPortfolio(db=_mock_db_with_cursor(cur))
        result = _result({})
        assert repo.record_run(run_id=7, result=result) == 0
        cur.executemany.assert_not_called()


class TestGetPositions:
    def test_returns_dicts_sorted_desc_by_composite(self):
        cur = MagicMock()
        cur.fetchall.return_value = [
            ("AAPL", "HOLD", 0.8, 1.2, NOW),
            ("MSFT", "WATCH", 0.0, 0.0, NOW),
            ("XOM", "EXIT", -0.6, -1.1, NOW),
        ]
        repo = FestinaShadowPortfolio(db=_mock_db_with_cursor(cur))
        rows = repo.get_positions(run_id=7)
        assert [r["ticker"] for r in rows] == ["AAPL", "MSFT", "XOM"]
        assert rows[0]["verdict"] == "HOLD"
        assert rows[-1]["composite"] == -0.6
        # Confirm ORDER BY composite DESC was in the SQL.
        sql = cur.execute.call_args[0][0]
        assert "ORDER BY composite DESC" in sql


class TestGetTickerHistory:
    def test_honors_default_limit_of_twelve(self):
        cur = MagicMock()
        cur.fetchall.return_value = []
        repo = FestinaShadowPortfolio(db=_mock_db_with_cursor(cur))
        repo.get_ticker_history("AAPL")
        _sql, params = cur.execute.call_args[0]
        assert params == ("AAPL", 12)

    def test_custom_limit_passed_through(self):
        cur = MagicMock()
        cur.fetchall.return_value = []
        repo = FestinaShadowPortfolio(db=_mock_db_with_cursor(cur))
        repo.get_ticker_history("AAPL", limit=4)
        _sql, params = cur.execute.call_args[0]
        assert params == ("AAPL", 4)
