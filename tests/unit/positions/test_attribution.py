"""Tests for TradesAttribution — query helpers over the trades table."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.positions.attribution import TradesAttribution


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


@pytest.fixture
def attr(fake_db, monkeypatch):
    db, _ = fake_db
    monkeypatch.setattr("sibyl.positions.attribution.get_db", lambda: db)
    return TradesAttribution()


# ── pnl_by_lesson ─────────────────────────────────────────────────────


class TestPnlByLesson:
    def test_unnest_active_lesson_ids(self, attr, fake_db) -> None:
        _, cur = fake_db
        cur.fetchall.return_value = [(312, 10, 50000, 0.7)]
        out = attr.pnl_by_lesson()
        sql = cur.execute.call_args.args[0]
        assert "UNNEST(active_lesson_ids)" in sql
        assert "settled_at IS NOT NULL" in sql
        assert "active_lesson_ids IS NOT NULL" in sql
        assert out == [
            {
                "lesson_id": 312,
                "n_trades": 10,
                "sum_pnl_cents": 50000,
                "win_rate": 0.7,
            }
        ]

    def test_domain_filter(self, attr, fake_db) -> None:
        _, cur = fake_db
        cur.fetchall.return_value = []
        attr.pnl_by_lesson(domain="crypto")
        sql, params = cur.execute.call_args.args
        assert "domain = %s" in sql
        assert "crypto" in params

    def test_since_filter(self, attr, fake_db) -> None:
        _, cur = fake_db
        cur.fetchall.return_value = []
        ts = datetime(2026, 5, 1, tzinfo=UTC)
        attr.pnl_by_lesson(since=ts)
        sql, params = cur.execute.call_args.args
        assert "ts >= %s" in sql
        assert ts in params


# ── pnl_by_regime ─────────────────────────────────────────────────────


class TestPnlByRegime:
    def test_groups_by_regime_tag(self, attr, fake_db) -> None:
        _, cur = fake_db
        cur.fetchall.return_value = [
            ("rth:weekday", 100, 8000, 0.55),
            ("asia:weekday", 50, -2000, 0.40),
        ]
        out = attr.pnl_by_regime(domain="crypto")
        sql = cur.execute.call_args.args[0]
        assert "GROUP BY regime_tag" in sql
        assert out[0]["regime_tag"] == "rth:weekday"
        assert out[1]["sum_pnl_cents"] == -2000


# ── pnl_by_strategy ───────────────────────────────────────────────────


class TestPnlByStrategy:
    def test_filters_null_strategy(self, attr, fake_db) -> None:
        _, cur = fake_db
        cur.fetchall.return_value = []
        attr.pnl_by_strategy()
        sql = cur.execute.call_args.args[0]
        assert "strategy IS NOT NULL" in sql


# ── pnl_by_decision_path ──────────────────────────────────────────────


class TestPnlByDecisionPath:
    def test_orders_by_pnl_desc(self, attr, fake_db) -> None:
        _, cur = fake_db
        cur.fetchall.return_value = [("zero-edge-gate", 50, 12000, 0.7)]
        out = attr.pnl_by_decision_path()
        sql = cur.execute.call_args.args[0]
        assert "ORDER BY sum_pnl_cents DESC" in sql
        assert out[0]["decision_path"] == "zero-edge-gate"


# ── feature_quintile_pnl ──────────────────────────────────────────────


class TestFeatureQuintilePnl:
    def test_buckets_with_ntile(self, attr, fake_db) -> None:
        _, cur = fake_db
        cur.fetchall.return_value = [
            (1, 20, -0.05, -200.0, 0.30),
            (2, 20, 0.00, 50.0, 0.50),
            (3, 20, 0.05, 100.0, 0.55),
            (4, 20, 0.10, 250.0, 0.65),
            (5, 20, 0.15, 400.0, 0.75),
        ]
        out = attr.feature_quintile_pnl("edge_confidence_distance")
        sql, params = cur.execute.call_args.args
        # Feature name appears twice — once for value extraction, once
        # for the existence-check ``feature_snapshot ? %s``.
        assert params[0] == "edge_confidence_distance"
        assert params[1] == "edge_confidence_distance"
        assert "NTILE(5)" in sql
        assert len(out) == 5
        # The bucketed PnL is monotonically increasing → real signal.
        assert out[0]["mean_pnl_cents"] < out[-1]["mean_pnl_cents"]

    def test_filters_missing_feature_key(self, attr, fake_db) -> None:
        _, cur = fake_db
        cur.fetchall.return_value = []
        attr.feature_quintile_pnl("nonexistent")
        sql = cur.execute.call_args.args[0]
        assert "feature_snapshot ? %s" in sql
        assert "feature_snapshot IS NOT NULL" in sql
