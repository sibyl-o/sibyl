"""Tests for llm_signals.training_join — the accrual log's training-side consumer.

The seam this closes: the WS2-A snapshot log had zero readers (write-only
exhaust). These tests pin the loader's provenance filters, the backward as-of
join contract (``refreshed_at <= ts < next``), staleness bounding, the
maturity gate's pre-registered thresholds, and schema tolerance (v1/v2/v3).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sibyl.domains.crypto.llm_signals.signal_cache import LLMSignalSnapshot
from sibyl.domains.crypto.llm_signals.training_join import (
    AccrualStatus,
    LlmSignalLookup,
    accrual_status,
    load_snapshots,
)

T0 = datetime(2026, 7, 22, 12, 0, tzinfo=UTC)


def _row(
    *,
    asset: str = "BTC",
    minutes: int = 0,
    writer_id: str | None = "paper-crypto",
    llm_backed: bool = True,
    news_rate_limited: bool | None = None,
    schema_version: int = 3,
    news_sentiment: float = 0.4,
    news_confidence: float = 0.7,
    event_count: int = 1,
    **extra: object,
) -> dict:
    row: dict = {
        "schema_version": schema_version,
        "refreshed_at": (T0 + timedelta(minutes=minutes)).isoformat(),
        "asset": asset,
        "llm_backed": llm_backed,
        "ttl_seconds": 900.0,
        "news_sentiment": news_sentiment,
        "news_confidence": news_confidence,
        "event_count": event_count,
        "regime_risk_on": 0.33,
        "regime_risk_off": 0.0,
        "regime_regulatory_fear": 0.0,
        "regime_neutral": 0.67,
        "event_severity": 0.4,
        "event_type_encoded": 2,
        "event_recency_hours": 1.5,
        "social_sentiment": 0.1,
        "social_momentum": 0.0,
    }
    if writer_id is not None:
        row["writer_id"] = writer_id
    if news_rate_limited is not None:
        row["news_rate_limited"] = news_rate_limited
    row.update(extra)
    return row


def _write(tmp_path: Path, rows: list[dict], *, garbage: bool = False) -> Path:
    p = tmp_path / "snapshots.jsonl"
    with open(p, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
        if garbage:
            f.write("{torn partial line\n")
            f.write("\n")
    return p


class TestLoadSnapshots:
    def test_filters_writer_llm_backed_and_rate_limited(self, tmp_path) -> None:
        rows = [
            _row(minutes=0),  # kept
            _row(minutes=5, writer_id="crypto_conservative"),  # wrong writer
            _row(minutes=10, writer_id=None, schema_version=1),  # v1: no writer_id
            _row(minutes=15, llm_backed=False),  # keyword fallback regime
            _row(minutes=20, news_rate_limited=True),  # 1442 marker
            _row(minutes=25, news_rate_limited=False),  # kept (explicit False)
            _row(minutes=30),  # kept (v2-style: no marker key → unknown → kept)
        ]
        kept = load_snapshots(_write(tmp_path, rows))
        assert [r["refreshed_at"] for r in kept] == [
            rows[0]["refreshed_at"],
            rows[5]["refreshed_at"],
            rows[6]["refreshed_at"],
        ]

    def test_torn_lines_skipped_not_fatal(self, tmp_path) -> None:
        kept = load_snapshots(_write(tmp_path, [_row()], garbage=True))
        assert len(kept) == 1

    def test_missing_file_returns_empty(self, tmp_path) -> None:
        assert load_snapshots(tmp_path / "nope.jsonl") == []

    def test_sorted_by_asset_then_time(self, tmp_path) -> None:
        rows = [_row(asset="ETH", minutes=10), _row(minutes=20), _row(minutes=0)]
        kept = load_snapshots(_write(tmp_path, rows))
        assert [(r["asset"], r["_ts"].minute) for r in kept] == [
            ("BTC", 0),
            ("BTC", 20),
            ("ETH", 10),
        ]


class TestLlmSignalLookup:
    def test_backward_asof_join_contract(self, tmp_path) -> None:
        # refreshed_at <= ts < next(refreshed_at): the snapshot-log contract.
        rows = [
            _row(minutes=0, news_sentiment=0.1),
            _row(minutes=10, news_sentiment=0.2),
        ]
        lookup = LlmSignalLookup(load_snapshots(_write(tmp_path, rows)))
        assert lookup("BTC", T0 + timedelta(minutes=5)).news_sentiment == 0.1
        assert lookup("BTC", T0 + timedelta(minutes=10)).news_sentiment == 0.2
        # Within the 900s serve-TTL default the last row still serves...
        assert lookup("BTC", T0 + timedelta(minutes=24)).news_sentiment == 0.2
        # ...past it, serving would have degraded to neutral → None (parity).
        assert lookup("BTC", T0 + timedelta(minutes=26)) is None
        # Before the first row: nothing was being served → None.
        assert lookup("BTC", T0 - timedelta(minutes=1)) is None

    def test_staleness_bound_returns_none(self, tmp_path) -> None:
        # Past the staleness ceiling, serving would have handed the extractor
        # an expired snapshot — training must degrade identically (None).
        lookup = LlmSignalLookup(
            load_snapshots(_write(tmp_path, [_row(minutes=0)])),
            max_staleness_seconds=1800.0,
        )
        assert lookup("BTC", T0 + timedelta(minutes=29)) is not None
        assert lookup("BTC", T0 + timedelta(minutes=31)) is None

    def test_reconstructs_snapshot_objects(self, tmp_path) -> None:
        # The lookup returns LLMSignalSnapshot instances so training rows flow
        # through the SAME extractor path (getattr access) as serving.
        lookup = LlmSignalLookup(load_snapshots(_write(tmp_path, [_row()])))
        snap = lookup("BTC", T0)
        assert isinstance(snap, LLMSignalSnapshot)
        assert snap.news_confidence == 0.7
        assert snap.event_type_encoded == 2

    def test_unknown_asset_and_case_insensitivity(self, tmp_path) -> None:
        lookup = LlmSignalLookup(load_snapshots(_write(tmp_path, [_row()])))
        assert lookup("SOL", T0) is None
        assert lookup("btc", T0) is not None

    def test_null_fields_fall_back_to_neutral_defaults(self, tmp_path) -> None:
        # _json_safe writes non-finite floats as null; reconstruction must use
        # the snapshot's neutral defaults, not crash.
        row = _row()
        row["news_sentiment"] = None
        lookup = LlmSignalLookup(load_snapshots(_write(tmp_path, [row])))
        assert lookup("BTC", T0).news_sentiment == 0.0


class TestAccrualStatus:
    def test_not_ready_on_thin_accrual(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("SIBYL_LLM_JOIN_MIN_SPAN_DAYS", raising=False)
        monkeypatch.delenv("SIBYL_LLM_JOIN_MIN_DIFF_ROWS", raising=False)
        # ~1.4 days of rows — today's real accrual shape → NOT_READY.
        rows = [_row(minutes=i * 30) for i in range(68)]
        status = accrual_status(_write(tmp_path, rows))
        assert isinstance(status, AccrualStatus)
        assert not status.ready
        assert status.span_days < 2.0
        assert "NOT_READY" in status.summary()

    def test_ready_when_prereg_thresholds_met(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_LLM_JOIN_MIN_SPAN_DAYS", "1")
        monkeypatch.setenv("SIBYL_LLM_JOIN_MIN_DIFF_ROWS", "10")
        rows = [_row(minutes=i * 180) for i in range(12)]  # 1.375d span, 12 diff
        status = accrual_status(_write(tmp_path, rows))
        assert status.ready
        assert "READY" in status.summary()

    def test_quiet_rows_kept_but_not_differentiated(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setenv("SIBYL_LLM_JOIN_MIN_SPAN_DAYS", "1")
        monkeypatch.setenv("SIBYL_LLM_JOIN_MIN_DIFF_ROWS", "5")
        # All-neutral rows: legitimate serving states, zero maturity credit —
        # a pure-constant set is what the #1430 degenerate bug produced.
        rows = [
            _row(
                minutes=i * 720,
                news_sentiment=0.0,
                news_confidence=0.0,
                event_count=0,
                event_severity=0.0,
            )
            for i in range(4)
        ]
        status = accrual_status(_write(tmp_path, rows))
        assert status.n_rows_kept == 4
        assert status.n_rows_differentiated == 0
        assert not status.ready

    def test_rate_limited_rows_counted_and_excluded(self, tmp_path, monkeypatch) -> None:
        monkeypatch.delenv("SIBYL_LLM_JOIN_MIN_SPAN_DAYS", raising=False)
        monkeypatch.delenv("SIBYL_LLM_JOIN_MIN_DIFF_ROWS", raising=False)
        rows = [_row(minutes=0), _row(minutes=5, news_rate_limited=True)]
        status = accrual_status(_write(tmp_path, rows))
        assert status.n_rows_total == 2
        assert status.n_rows_kept == 1
        assert status.n_rows_rate_limited == 1

    def test_missing_file_not_ready(self, tmp_path) -> None:
        status = accrual_status(tmp_path / "nope.jsonl")
        assert not status.ready
        assert status.n_rows_total == 0
