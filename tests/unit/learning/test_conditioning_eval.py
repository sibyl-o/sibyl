"""Tests for ConditioningEval — conditioned vs unconditioned cohort PnL."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.learning.conditioning import ConditioningPartitioner
from sibyl.learning.conditioning_eval import (
    CohortStats,
    ConditioningEval,
    ConditioningReport,
)


@pytest.fixture
def fake_db():
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    conn.cursor.return_value.__exit__.return_value = False
    db = MagicMock()
    db.transaction.return_value.__enter__.return_value = conn
    db.transaction.return_value.__exit__.return_value = False
    return db, cur


def _seed_trades(cur: MagicMock, rows: list[tuple]) -> None:
    """Each row = (account, contract_id, pnl_cents, win)."""
    cur.fetchall.return_value = rows


# ── CohortStats / ConditioningReport ──────────────────────────────────


class TestCohortStatsMath:
    def test_means_handle_zero_division(self) -> None:
        s = CohortStats(bucket="conditioned")
        assert s.mean_pnl_cents == 0.0
        assert s.win_rate == 0.0

    def test_basic_aggregates(self) -> None:
        s = CohortStats(bucket="conditioned", n_trades=4, sum_pnl_cents=400, n_wins=3)
        assert s.mean_pnl_cents == 100.0
        assert s.win_rate == 0.75

    def test_to_dict_keys(self) -> None:
        s = CohortStats(bucket="conditioned", n_trades=2, sum_pnl_cents=50, n_wins=1)
        d = s.to_dict()
        assert d["bucket"] == "conditioned"
        assert d["mean_pnl_cents"] == 25.0
        assert d["win_rate"] == 0.5


class TestConditioningReport:
    def test_lift_when_both_populated(self) -> None:
        r = ConditioningReport()
        r.conditioned = CohortStats(bucket="conditioned", n_trades=10, sum_pnl_cents=1500, n_wins=7)
        r.unconditioned = CohortStats(
            bucket="unconditioned", n_trades=10, sum_pnl_cents=500, n_wins=4
        )
        assert r.lift_cents == 100.0  # 150 - 50
        assert r.lift_win_rate == pytest.approx(0.3)
        assert r.has_data is True

    def test_has_data_false_when_one_side_empty(self) -> None:
        r = ConditioningReport()
        r.conditioned = CohortStats(bucket="conditioned", n_trades=10, sum_pnl_cents=100, n_wins=5)
        # unconditioned defaults to zeros
        assert r.has_data is False

    def test_to_dict_round_trip(self) -> None:
        r = ConditioningReport()
        d = r.to_dict()
        assert "lift_cents" in d
        assert "has_data" in d
        assert d["conditioned"]["bucket"] == "conditioned"


# ── ConditioningEval.evaluate ─────────────────────────────────────────


@pytest.fixture
def eval_with_db(fake_db, monkeypatch):
    db, cur = fake_db
    monkeypatch.setattr("sibyl.learning.conditioning_eval.get_db", lambda: db)
    return ConditioningEval(partitioner=ConditioningPartitioner(salt="test")), cur


class TestEvaluate:
    def test_partitions_rows_into_buckets(self, eval_with_db) -> None:
        eval_, cur = eval_with_db
        # Fake 50 trades across 50 contracts (so the partitioner spreads
        # them); use uniform PnL per bucket to make assertions stable.
        rows = [
            ("paper:economics", f"C{i}", 100 if i % 2 == 0 else 50, i % 2 == 0) for i in range(50)
        ]
        _seed_trades(cur, rows)
        report = eval_.evaluate()
        # Each row contributes to exactly one bucket.
        assert report.conditioned.n_trades + report.unconditioned.n_trades == 50
        # Both buckets should have *some* trades on 50 random keys.
        assert report.conditioned.n_trades > 0
        assert report.unconditioned.n_trades > 0

    def test_query_filters_unsettled(self, eval_with_db) -> None:
        eval_, cur = eval_with_db
        _seed_trades(cur, [])
        eval_.evaluate()
        sql = cur.execute.call_args.args[0]
        assert "settled_at IS NOT NULL" in sql

    def test_domain_and_since_filters_propagate(self, eval_with_db) -> None:
        eval_, cur = eval_with_db
        _seed_trades(cur, [])
        ts = datetime(2026, 5, 1, tzinfo=UTC)
        eval_.evaluate(domain="crypto", since=ts)
        sql, params = cur.execute.call_args.args
        assert "domain = %s" in sql
        assert "ts >= %s" in sql
        assert "crypto" in params
        assert ts in params

    def test_uses_provided_partitioner(self, fake_db, monkeypatch) -> None:
        # Force every key into "conditioned" by setting pct=1.0.
        db, cur = fake_db
        monkeypatch.setattr("sibyl.learning.conditioning_eval.get_db", lambda: db)
        all_cond = ConditioningPartitioner(pct_conditioned=1.0)
        eval_ = ConditioningEval(partitioner=all_cond)

        _seed_trades(
            cur,
            [
                ("paper:x", "AAPL", 200, True),
                ("paper:x", "MSFT", -100, False),
            ],
        )
        report = eval_.evaluate()
        assert report.conditioned.n_trades == 2
        assert report.unconditioned.n_trades == 0
        assert report.conditioned.sum_pnl_cents == 100
        assert report.conditioned.n_wins == 1

    def test_handles_null_pnl(self, eval_with_db) -> None:
        eval_, cur = eval_with_db
        _seed_trades(
            cur,
            [
                ("paper:x", "AAPL", None, True),  # pnl_cents NULL coerces to 0.
            ],
        )
        report = eval_.evaluate()
        # Whatever bucket it lands in, the sum is 0, n_trades=1.
        total = report.conditioned.n_trades + report.unconditioned.n_trades
        assert total == 1
