"""Tests for TradeRecorder — write-side wrapper for the trades table."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.positions.trade_recorder import TradeRecorder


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
def recorder(fake_db, monkeypatch):
    db, _ = fake_db
    monkeypatch.setattr("sibyl.positions.trade_recorder.get_db", lambda: db)
    return TradeRecorder()


# ── record_fill happy path ────────────────────────────────────────────


class TestRecordFill:
    def test_returns_inserted_id(self, recorder, fake_db) -> None:
        _, cur = fake_db
        cur.fetchone.return_value = (42,)
        tid = recorder.record_fill(
            account="paper:economics",
            domain="economics",
            broker="paper",
            contract_id="KXCPI-26MAY-T3.0",
            side="YES",
            qty=37,
            price_cents=55,
        )
        assert tid == 42
        sql = cur.execute.call_args.args[0]
        assert "INSERT INTO trades" in sql
        assert "RETURNING id" in sql

    def test_attribution_columns_serialized(self, recorder, fake_db) -> None:
        _, cur = fake_db
        cur.fetchone.return_value = (1,)
        recorder.record_fill(
            account="paper:economics",
            domain="economics",
            broker="paper",
            contract_id="KXCPI-26MAY-T3.0",
            side="YES",
            qty=37,
            price_cents=55,
            feature_snapshot={"edge_cents": 12, "predicted_prob": 0.62},
            model_version_id="economics_v3",
            active_lesson_ids=[312, 415],
            regime_tag="rth:weekday",
            decision_path="should_trade:edge>5cents",
            strategy="kalshi_directional",
        )
        params = cur.execute.call_args.args[1]
        # feature_snapshot is at index 10 (0-based count of params).
        assert json.loads(params[10]) == {"edge_cents": 12, "predicted_prob": 0.62}
        assert params[11] == "economics_v3"
        assert params[12] == [312, 415]
        assert params[13] == "rth:weekday"
        assert params[14] == "should_trade:edge>5cents"

    def test_default_ts_is_now(self, recorder, fake_db) -> None:
        _, cur = fake_db
        cur.fetchone.return_value = (1,)
        before = datetime.now(UTC)
        recorder.record_fill(
            account="paper:economics",
            domain="economics",
            broker="paper",
            contract_id="X",
            side="YES",
            qty=1,
            price_cents=50,
        )
        after = datetime.now(UTC)
        params = cur.execute.call_args.args[1]
        ts = params[0]
        assert before <= ts <= after

    def test_explicit_ts_propagated(self, recorder, fake_db) -> None:
        _, cur = fake_db
        cur.fetchone.return_value = (1,)
        ts = datetime(2026, 5, 4, 12, 0, tzinfo=UTC)
        recorder.record_fill(
            account="x",
            domain="x",
            broker="paper",
            contract_id="x",
            side="YES",
            qty=1,
            price_cents=50,
            ts=ts,
        )
        assert cur.execute.call_args.args[1][0] == ts

    def test_feature_snapshot_none_passes_null(self, recorder, fake_db) -> None:
        _, cur = fake_db
        cur.fetchone.return_value = (1,)
        recorder.record_fill(
            account="x",
            domain="x",
            broker="paper",
            contract_id="x",
            side="YES",
            qty=1,
            price_cents=50,
        )
        params = cur.execute.call_args.args[1]
        assert params[10] is None  # feature_snapshot column

    def test_extras_default_empty_jsonb(self, recorder, fake_db) -> None:
        _, cur = fake_db
        cur.fetchone.return_value = (1,)
        recorder.record_fill(
            account="x",
            domain="x",
            broker="paper",
            contract_id="x",
            side="YES",
            qty=1,
            price_cents=50,
        )
        params = cur.execute.call_args.args[1]
        assert json.loads(params[15]) == {}


# ── record_fill validation ────────────────────────────────────────────


class TestRecordFillValidation:
    def test_unknown_broker_rejected(self, recorder) -> None:
        with pytest.raises(ValueError, match="unknown broker"):
            recorder.record_fill(
                account="x",
                domain="x",
                broker="binance",  # ibkr added in Stream 5; use a still-invalid one
                contract_id="x",
                side="YES",
                qty=1,
                price_cents=50,
            )

    def test_unknown_side_rejected(self, recorder) -> None:
        with pytest.raises(ValueError, match="unknown side"):
            recorder.record_fill(
                account="x",
                domain="x",
                broker="paper",
                contract_id="x",
                side="MAYBE",
                qty=1,
                price_cents=50,
            )

    def test_zero_qty_rejected(self, recorder) -> None:
        with pytest.raises(ValueError, match="qty must be > 0"):
            recorder.record_fill(
                account="x",
                domain="x",
                broker="paper",
                contract_id="x",
                side="YES",
                qty=0,
                price_cents=50,
            )

    def test_negative_price_rejected(self, recorder) -> None:
        with pytest.raises(ValueError, match="price_cents must be >= 0"):
            recorder.record_fill(
                account="x",
                domain="x",
                broker="paper",
                contract_id="x",
                side="YES",
                qty=1,
                price_cents=-1,
            )


# ── mark_settled ──────────────────────────────────────────────────────


class TestMarkSettled:
    def test_returns_true_when_row_updated(self, recorder, fake_db) -> None:
        _, cur = fake_db
        cur.rowcount = 1
        ok = recorder.mark_settled(
            trade_id=42,
            pnl_cents=4070,
            win=True,
            settle_reason="contract_yes",
        )
        assert ok is True
        sql = cur.execute.call_args.args[0]
        assert "UPDATE trades" in sql
        assert "pnl_cents" in sql
        assert "win" in sql

    def test_returns_false_when_row_missing(self, recorder, fake_db) -> None:
        _, cur = fake_db
        cur.rowcount = 0
        ok = recorder.mark_settled(
            trade_id=999,
            pnl_cents=0,
            win=False,
            settle_reason="missing",
        )
        assert ok is False

    def test_explicit_settled_at_propagated(self, recorder, fake_db) -> None:
        _, cur = fake_db
        cur.rowcount = 1
        ts = datetime(2026, 5, 5, tzinfo=UTC)
        recorder.mark_settled(
            trade_id=1,
            pnl_cents=100,
            win=True,
            settle_reason="x",
            settled_at=ts,
        )
        params = cur.execute.call_args.args[1]
        # Order: pnl_cents, win, settle_reason, settled_at, trade_id
        assert params[3] == ts
