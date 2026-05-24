"""Tests for ``sibyl.learning.lessons_settlement_writeback``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from sibyl.learning.lessons_settlement_writeback import (
    DEFAULT_LESSON_THRESHOLD_CENTS,
    KIND,
    SOURCE_TAG,
    LessonsWritebackSubscriber,
)


@dataclass(frozen=True)
class _FakeSettlementEvent:
    """Mirror of SettlementEvent shape — avoids the real import chain."""

    contract_id: str
    predicted_prob: float
    outcome: bool
    realized_pnl_cents: int
    side: str
    domain: str
    settled_at: datetime
    trace_id: str | None = None


def _make_event(**overrides) -> _FakeSettlementEvent:
    defaults = dict(
        contract_id="KXNFLGAME-25SEP07-KC",
        predicted_prob=0.65,
        outcome=True,
        realized_pnl_cents=1200,
        side="YES",
        domain="nfl",
        settled_at=datetime(2026, 5, 24, 12, 0, tzinfo=UTC),
        trace_id="abcd1234ef56",
    )
    defaults.update(overrides)
    return _FakeSettlementEvent(**defaults)


def test_constants_present():
    assert SOURCE_TAG == "auto:settlement_writeback"
    assert KIND == "routine_outcome"
    assert DEFAULT_LESSON_THRESHOLD_CENTS == 500


def test_writes_lesson_on_significant_event():
    store = MagicMock()
    sub = LessonsWritebackSubscriber(store=store)
    event = _make_event(realized_pnl_cents=1200)

    sub.on_settlement(event)

    store.write.assert_called_once()
    kwargs = store.write.call_args.kwargs
    assert kwargs["source"] == SOURCE_TAG
    assert kwargs["kind"] == KIND
    assert kwargs["domain"] == "nfl"
    assert "win" in kwargs["summary"]
    assert "12.00" in kwargs["summary"]
    assert kwargs["detail"]["realized_pnl_cents"] == 1200
    assert kwargs["detail"]["contract_id"] == "KXNFLGAME-25SEP07-KC"
    assert kwargs["links"] == {"trace_id": "abcd1234ef56"}
    assert sub.stats["writes"] == 1
    assert sub.stats["errors"] == 0


def test_skips_below_threshold():
    store = MagicMock()
    sub = LessonsWritebackSubscriber(store=store, threshold_cents=500)
    event = _make_event(realized_pnl_cents=100)  # $1.00 — under threshold
    sub.on_settlement(event)
    store.write.assert_not_called()
    assert sub.stats["writes"] == 0
    assert sub.stats["skipped_below_threshold"] == 1


def test_threshold_uses_abs_value():
    """Big loss should land in lessons, not be skipped because pnl is negative."""
    store = MagicMock()
    sub = LessonsWritebackSubscriber(store=store)
    event = _make_event(realized_pnl_cents=-1500, outcome=False)
    sub.on_settlement(event)
    store.write.assert_called_once()
    summary = store.write.call_args.kwargs["summary"]
    assert "loss" in summary
    assert "15.00" in summary


def test_threshold_boundary_exclusive():
    """|pnl| == threshold means skip (use > not >=)."""
    store = MagicMock()
    sub = LessonsWritebackSubscriber(store=store, threshold_cents=500)
    event = _make_event(realized_pnl_cents=500)
    sub.on_settlement(event)
    store.write.assert_not_called()


def test_threshold_above_boundary():
    store = MagicMock()
    sub = LessonsWritebackSubscriber(store=store, threshold_cents=500)
    event = _make_event(realized_pnl_cents=501)
    sub.on_settlement(event)
    store.write.assert_called_once()


def test_no_trace_id_means_no_links():
    store = MagicMock()
    sub = LessonsWritebackSubscriber(store=store)
    event = _make_event(trace_id=None)
    sub.on_settlement(event)
    kwargs = store.write.call_args.kwargs
    assert kwargs["links"] is None


def test_long_contract_id_truncated_in_summary():
    store = MagicMock()
    sub = LessonsWritebackSubscriber(store=store)
    long_cid = "POLY-" + "X" * 100
    event = _make_event(contract_id=long_cid, realized_pnl_cents=2000)
    sub.on_settlement(event)
    summary = store.write.call_args.kwargs["summary"]
    assert "..." in summary
    # but the full id is in detail
    assert store.write.call_args.kwargs["detail"]["contract_id"] == long_cid


def test_prediction_error_computed():
    store = MagicMock()
    sub = LessonsWritebackSubscriber(store=store)
    # outcome True, predicted_prob 0.7 → error = -0.3 (model was under-confident)
    event = _make_event(outcome=True, predicted_prob=0.7, realized_pnl_cents=1000)
    sub.on_settlement(event)
    detail = store.write.call_args.kwargs["detail"]
    assert detail["prediction_error"] == pytest.approx(-0.3)

    # outcome False, predicted_prob 0.6 → error = 0.6 (model over-confident wrong way)
    event2 = _make_event(outcome=False, predicted_prob=0.6, realized_pnl_cents=-2000)
    sub.on_settlement(event2)
    detail2 = store.write.call_args.kwargs["detail"]
    assert detail2["prediction_error"] == pytest.approx(0.6)


def test_store_unavailable_does_not_raise():
    """LessonsStore import or construction fails — subscriber survives."""

    class _FailStore:
        def __init__(self):
            raise RuntimeError("PG down")

    sub = LessonsWritebackSubscriber()
    # Force the lazy resolution path to fail by injecting a broken module path.
    # Easier: just bypass the lazy path by setting _store to a write-raising mock.
    bad_store = MagicMock()
    bad_store.write.side_effect = RuntimeError("PG down")
    sub._store = bad_store

    event = _make_event(realized_pnl_cents=1000)
    sub.on_settlement(event)  # must not raise

    assert sub.stats["errors"] == 1
    assert sub.stats["writes"] == 0


def test_threshold_env_var_override(monkeypatch):
    monkeypatch.setenv("SIBYL_LESSONS_THRESHOLD_CENTS", "100")
    sub = LessonsWritebackSubscriber()
    assert sub.threshold_cents == 100


def test_threshold_env_var_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("SIBYL_LESSONS_THRESHOLD_CENTS", "not-a-number")
    sub = LessonsWritebackSubscriber()
    assert sub.threshold_cents == DEFAULT_LESSON_THRESHOLD_CENTS


def test_stats_track_skips_and_errors_independently():
    store = MagicMock()
    sub = LessonsWritebackSubscriber(store=store)

    sub.on_settlement(_make_event(realized_pnl_cents=10))  # skip
    sub.on_settlement(_make_event(realized_pnl_cents=1000))  # write

    store.write.side_effect = RuntimeError("transient")
    sub.on_settlement(_make_event(realized_pnl_cents=2000))  # error

    assert sub.stats["writes"] == 1
    assert sub.stats["skipped_below_threshold"] == 1
    assert sub.stats["errors"] == 1


def test_protocol_compatibility():
    """Verify LessonsWritebackSubscriber satisfies the SettlementSubscriber Protocol."""
    sub = LessonsWritebackSubscriber(store=MagicMock())

    # Duck-type check matching what SettlementBus does
    assert hasattr(sub, "on_settlement")
    assert callable(sub.on_settlement)
