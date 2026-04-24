"""Tests for the Slack-rec → operator-approve trade pipeline."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.monitoring.recommendations import (
    RecommendationQueue,
    TradeRecommendation,
    format_for_slack,
    publish_recommendation,
)


def _rec(
    strategy: str = "funding_harvest",
    ticker: str = "BTCUSDT",
    **kwargs,
) -> TradeRecommendation:
    defaults = {
        "side": "OPEN_PAIR",
        "qty": 0.1,
        "est_price": 72_000.0,
        "reason": "funding rate 0.03% = 32% APY",
        "confidence": 0.75,
        "risk_cents": 450_000,  # $4500
    }
    defaults.update(kwargs)
    return TradeRecommendation.create(strategy=strategy, ticker=ticker, **defaults)


class TestCreate:
    def test_request_id_has_strategy_prefix(self):
        r = _rec()
        assert r.request_id.startswith("rec-funding_harvest-")

    def test_sets_timestamps_and_expiry(self):
        r = _rec()
        assert r.created_at
        assert r.expires_at
        assert r.status == "pending"

    def test_notional_computed(self):
        r = _rec(qty=0.25, est_price=100_000.0)
        assert r.est_notional_usd == pytest.approx(25_000.0)


class TestRecommendationQueue:
    def test_append_and_read_roundtrip(self, tmp_path: Path):
        q = RecommendationQueue(queue_dir=tmp_path)
        r = _rec()
        q.append(r)
        got = q.get(r.request_id)
        assert got is not None
        assert got.ticker == r.ticker

    def test_current_state_returns_latest_snapshot_per_id(self, tmp_path: Path):
        q = RecommendationQueue(queue_dir=tmp_path)
        r = _rec()
        q.append(r)
        q.mark(r.request_id, "approved", notes="yes")
        got = q.get(r.request_id)
        assert got.status == "approved"
        assert got.notes == "yes"

    def test_pending_filters_by_status(self, tmp_path: Path):
        q = RecommendationQueue(queue_dir=tmp_path)
        r1 = _rec()
        r2 = _rec(ticker="ETHUSDT")
        q.append(r1)
        q.append(r2)
        q.mark(r2.request_id, "rejected", notes="no")
        pending = q.pending()
        assert len(pending) == 1
        assert pending[0].request_id == r1.request_id

    def test_ttl_expiration_on_read(self, tmp_path: Path):
        q = RecommendationQueue(queue_dir=tmp_path)
        r = _rec()
        # Force an expired timestamp.
        r.expires_at = "2020-01-01T00:00:00.000000Z"
        q.append(r)
        got = q.get(r.request_id)
        assert got.status == "expired"

    def test_mark_missing_id_returns_none(self, tmp_path: Path):
        q = RecommendationQueue(queue_dir=tmp_path)
        assert q.mark("nope", "approved") is None


class TestSlackFormat:
    def test_includes_request_id_for_copy_paste(self):
        r = _rec(ticker="SPY", strategy="put_write")
        body = format_for_slack(r)
        assert r.request_id in body
        # Approve + reject commands present
        assert "sibyl rec approve" in body
        assert "sibyl rec reject" in body

    def test_shows_kill_switches_when_present(self):
        r = _rec(strategy="put_write", reason="vix<18")
        r.kill_switches = ["drawdown>12%", "vix>30"]
        body = format_for_slack(r)
        assert "drawdown>12%" in body
        assert "Kill switches" in body

    def test_unbounded_risk_renders_string(self):
        r = _rec(risk_cents=0)
        body = format_for_slack(r)
        assert "unbounded" in body


class TestPublishIntegration:
    def test_publish_persists_even_without_webhook(self, tmp_path: Path, monkeypatch):
        monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
        q = RecommendationQueue(queue_dir=tmp_path)
        r = _rec()
        publish_recommendation(r, queue=q)
        # Disk write happened even though slack unreachable.
        assert q.get(r.request_id) is not None

    def test_publish_calls_slack_when_webhook_set(self, tmp_path: Path, monkeypatch):
        calls = []

        def fake_urlopen(req, timeout=10):

            calls.append({"url": req.full_url, "data": req.data})

            class _R:
                status = 200

                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            return _R()

        monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/xxx")
        monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
        q = RecommendationQueue(queue_dir=tmp_path)
        r = _rec()
        publish_recommendation(r, queue=q)
        assert len(calls) == 1
        body = json.loads(calls[0]["data"])
        assert r.request_id in body["text"]
