"""Tests for per-strategy kill-switch automation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sibyl.monitoring.recommendations import (
    RecommendationQueue,
    TradeRecommendation,
)
from sibyl.monitoring.strategy_kill_switch import (
    check_all,
    clear_halt,
    compute_window_dd,
    halt_file,
    is_halted,
)


def _patched_halt_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        "sibyl.monitoring.strategy_kill_switch._halt_dir",
        lambda: tmp_path / "ks",
    )


def _rec(strategy: str, pnl_cents: int, offset_days: int, status: str = "filled"):
    r = TradeRecommendation.create(
        strategy=strategy,
        ticker="X",
        side="SELL_TO_OPEN",
        qty=1,
        est_price=1.0,
        reason="t",
        confidence=0.5,
        risk_cents=1000,
    )
    r.status = status
    r.realized_pnl_cents = pnl_cents
    ts = datetime.now(UTC) - timedelta(days=offset_days)
    r.updated_at = ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return r


class TestHaltFile:
    def test_write_creates_file(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        assert not is_halted("put_write")
        halt_file("put_write", "test reason")
        assert is_halted("put_write")

    def test_clear_removes_halt(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        halt_file("put_write", "t")
        assert clear_halt("put_write")
        assert not is_halted("put_write")

    def test_clear_when_not_halted_returns_false(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        assert not clear_halt("put_write")


class TestWindowDD:
    def test_returns_zero_with_no_fills(self, tmp_path: Path):
        q = RecommendationQueue(queue_dir=tmp_path)
        dd, n = compute_window_dd("put_write", queue=q)
        assert dd == 0.0 and n == 0

    def test_computes_cumulative_dd(self, tmp_path: Path):
        q = RecommendationQueue(queue_dir=tmp_path)
        # Wins, then big loss → 15% DD on 100k bankroll (1.5M cents).
        for i, (pnl_c, days_ago) in enumerate(
            [
                (+500_000, 20),  # +$5k
                (+400_000, 15),  # +$4k
                (-1_500_000, 10),  # −$15k → peak was +$9k, trough −$6k, DD = $15k / $100k = 15%
            ]
        ):
            r = _rec("put_write", pnl_c, days_ago)
            r.request_id = f"x-{i}"
            q.append(r)
        dd, n = compute_window_dd("put_write", queue=q, bankroll_usd=100_000.0)
        assert n == 3
        assert dd == pytest.approx(0.15, abs=0.005)

    def test_ignores_fills_outside_window(self, tmp_path: Path):
        # queue.append() stamps updated_at to now, so bypass it and write
        # the JSONL line directly with a backdated updated_at.
        import json as _json

        queue_file = tmp_path / "recommendations.jsonl"
        old_ts = (datetime.now(UTC) - timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        row = {
            "request_id": "old-rec-1",
            "strategy": "put_write",
            "ticker": "X",
            "side": "SELL_TO_OPEN",
            "qty": 1,
            "est_price": 1.0,
            "est_notional_usd": 1.0,
            "reason": "t",
            "confidence": 0.5,
            "risk_cents": 1000,
            "kill_switches": [],
            "status": "filled",
            "created_at": old_ts,
            "updated_at": old_ts,
            "expires_at": old_ts,
            "notes": "",
            "broker_order_id": "",
            "fill_price": 0.0,
            "fill_qty": 0.0,
            "realized_pnl_cents": -5_000_000,
        }
        queue_file.write_text(_json.dumps(row) + "\n")
        q = RecommendationQueue(queue_dir=tmp_path)
        dd, n = compute_window_dd("put_write", queue=q, window_days=30)
        assert dd == 0.0 and n == 0


class TestCheckAll:
    def test_trips_when_dd_exceeds_threshold(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        q = RecommendationQueue(queue_dir=tmp_path)
        # 15% DD on put_write (threshold 12%) → trip.
        for i, (pnl_c, days_ago) in enumerate(
            [
                (+200_000, 10),
                (-1_700_000, 5),  # DD ≈ 19% of $100k bankroll
            ]
        ):
            r = _rec("put_write", pnl_c, days_ago)
            r.request_id = f"p-{i}"
            q.append(r)
        statuses = check_all(queue=q, bankroll_usd=100_000.0)
        put_write = next(s for s in statuses if s.strategy == "put_write")
        assert put_write.halted is True
        assert is_halted("put_write")

    def test_does_not_trip_within_threshold(self, tmp_path: Path, monkeypatch):
        _patched_halt_dir(tmp_path, monkeypatch)
        q = RecommendationQueue(queue_dir=tmp_path)
        # 5% DD on put_write (threshold 12%) → no trip.
        for i, (pnl_c, days_ago) in enumerate(
            [
                (+200_000, 10),
                (-500_000, 5),
            ]
        ):
            r = _rec("put_write", pnl_c, days_ago)
            r.request_id = f"p-{i}"
            q.append(r)
        statuses = check_all(queue=q, bankroll_usd=100_000.0)
        put_write = next(s for s in statuses if s.strategy == "put_write")
        assert put_write.halted is False
        assert not is_halted("put_write")
