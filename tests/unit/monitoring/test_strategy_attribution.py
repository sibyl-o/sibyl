"""Tests for per-strategy attribution rollups."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.monitoring.recommendations import RecommendationQueue
from sibyl.monitoring.strategy_attribution import compute_attribution


def _append_row(
    queue_file: Path,
    *,
    strategy: str,
    status: str,
    pnl_cents: int,
    offset_days: float,
    request_id: str,
) -> None:
    ts = (datetime.now(UTC) - timedelta(days=offset_days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    # Use a future expires_at so pending status survives the TTL auto-expiration
    # applied by RecommendationQueue.current_state().
    future_ts = (datetime.now(UTC) + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    row = {
        "request_id": request_id,
        "strategy": strategy,
        "ticker": "X",
        "side": "SELL_TO_OPEN",
        "qty": 1,
        "est_price": 1.0,
        "est_notional_usd": 1.0,
        "reason": "t",
        "confidence": 0.5,
        "risk_cents": 1000,
        "kill_switches": [],
        "status": status,
        "created_at": ts,
        "updated_at": ts,
        "expires_at": future_ts,
        "notes": "",
        "broker_order_id": "",
        "fill_price": 0.0,
        "fill_qty": 0.0,
        "realized_pnl_cents": pnl_cents,
    }
    with open(queue_file, "a") as f:
        f.write(json.dumps(row) + "\n")


class TestAttribution:
    def test_empty_queue_empty_output(self, tmp_path: Path):
        q = RecommendationQueue(queue_dir=tmp_path)
        out = compute_attribution(queue=q)
        assert out == {}

    def test_splits_by_strategy(self, tmp_path: Path):
        qf = tmp_path / "recommendations.jsonl"
        _append_row(
            qf,
            strategy="put_write",
            status="filled",
            pnl_cents=+5000,
            offset_days=1,
            request_id="a",
        )
        _append_row(
            qf,
            strategy="funding_harvest",
            status="filled",
            pnl_cents=-2000,
            offset_days=2,
            request_id="b",
        )
        q = RecommendationQueue(queue_dir=tmp_path)
        out = compute_attribution(queue=q)
        assert set(out) == {"put_write", "funding_harvest"}
        assert out["put_write"].total_realized_cents == 5000
        assert out["funding_harvest"].total_realized_cents == -2000

    def test_status_counts(self, tmp_path: Path):
        qf = tmp_path / "recommendations.jsonl"
        _append_row(
            qf, strategy="put_write", status="filled", pnl_cents=1000, offset_days=1, request_id="a"
        )
        _append_row(
            qf, strategy="put_write", status="pending", pnl_cents=0, offset_days=0, request_id="b"
        )
        _append_row(
            qf, strategy="put_write", status="rejected", pnl_cents=0, offset_days=1, request_id="c"
        )
        q = RecommendationQueue(queue_dir=tmp_path)
        out = compute_attribution(queue=q)
        s = out["put_write"]
        assert s.n_filled == 1
        assert s.n_pending == 1
        assert s.n_rejected == 1

    def test_rolling_windows_respect_cutoffs(self, tmp_path: Path):
        qf = tmp_path / "recommendations.jsonl"
        _append_row(
            qf, strategy="put_write", status="filled", pnl_cents=100, offset_days=3, request_id="7d"
        )
        _append_row(
            qf,
            strategy="put_write",
            status="filled",
            pnl_cents=200,
            offset_days=15,
            request_id="30d",
        )
        _append_row(
            qf,
            strategy="put_write",
            status="filled",
            pnl_cents=400,
            offset_days=60,
            request_id="90d",
        )
        _append_row(
            qf,
            strategy="put_write",
            status="filled",
            pnl_cents=800,
            offset_days=120,
            request_id="old",
        )
        q = RecommendationQueue(queue_dir=tmp_path)
        out = compute_attribution(queue=q)
        s = out["put_write"]
        assert s.realized_7d_cents == 100
        assert s.realized_30d_cents == 300  # 100 + 200
        assert s.realized_90d_cents == 700  # 100 + 200 + 400
        assert s.total_realized_cents == 1500  # +800 outside 90d still in total

    def test_to_dict_is_json_safe(self, tmp_path: Path):
        qf = tmp_path / "recommendations.jsonl"
        _append_row(
            qf, strategy="put_write", status="filled", pnl_cents=1000, offset_days=1, request_id="a"
        )
        q = RecommendationQueue(queue_dir=tmp_path)
        d = list(compute_attribution(queue=q).values())[0].to_dict()
        json.dumps(d)  # should not raise
