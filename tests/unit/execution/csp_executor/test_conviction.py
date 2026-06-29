"""Tests for the conviction read-model: pure filter + freshness guard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.execution.csp_executor.conviction import (
    Conviction,
    PgConvictionSource,
    StaleConvictionError,
    build_conviction,
    is_stale,
)


def test_only_hold_watch_above_composite():
    verdicts = {"AAPL": "HOLD", "MSFT": "HOLD", "XOM": "WATCH", "GE": "TRIM"}
    scores = {
        "AAPL": {"composite": 0.80},
        "MSFT": {"composite": 0.50},  # below 0.60 → dropped
        "XOM": {"composite": 0.65},
        "GE": {"composite": 0.95},  # TRIM → dropped regardless of composite
    }
    out = build_conviction(verdicts, None, scores, min_composite=0.60)
    tickers = {c.ticker for c in out}
    assert tickers == {"AAPL", "XOM"}
    assert all(isinstance(c, Conviction) for c in out)


def test_operator_override_precedence():
    # Engine says HOLD, operator overrides to EXIT → dropped.
    verdicts = {"AAPL": "HOLD"}
    scores = {"AAPL": {"composite": 0.90}}
    out = build_conviction(verdicts, {"AAPL": "EXIT"}, scores)
    assert out == []
    # Override can also promote a name absent from engine verdicts.
    out2 = build_conviction({}, {"NVDA": "HOLD"}, {"NVDA": {"composite": 0.7}})
    assert [c.ticker for c in out2] == ["NVDA"]


def test_missing_composite_treated_as_zero_and_dropped():
    out = build_conviction({"AAPL": "HOLD"}, None, {})  # no scores at all
    assert out == []


def test_is_stale_boundary():
    now = datetime(2026, 6, 29, tzinfo=UTC)
    fresh = now - timedelta(days=3)
    stale = now - timedelta(days=9)
    assert not is_stale(fresh, now, 8.0)
    assert is_stale(stale, now, 8.0)
    # naive run_at is treated as UTC
    assert is_stale(datetime(2026, 6, 19), now, 8.0)


class _FakeRepo:
    def __init__(self, run, verdicts):
        self._run = run
        self._verdicts = verdicts

    def get_latest(self):
        return self._run

    def get_verdicts(self, run_id):
        return self._verdicts


def test_pg_source_happy_path():
    now = datetime(2026, 6, 29, tzinfo=UTC)
    repo = _FakeRepo(
        run={
            "run_id": 90,
            "run_at": now - timedelta(days=2),
            "operator_override": None,
            "scores": {"AAPL": {"composite": 0.8}, "MSFT": {"composite": 0.5}},
        },
        verdicts={"AAPL": "HOLD", "MSFT": "HOLD"},
    )
    snap = PgConvictionSource(repo).latest(now=now)
    assert snap.run_id == 90
    assert [c.ticker for c in snap.lines] == ["AAPL"]  # MSFT below 0.60


def test_pg_source_stale_raises():
    now = datetime(2026, 6, 29, tzinfo=UTC)
    repo = _FakeRepo(
        run={
            "run_id": 90,
            "run_at": now - timedelta(days=20),
            "operator_override": None,
            "scores": {},
        },
        verdicts={},
    )
    with pytest.raises(StaleConvictionError):
        PgConvictionSource(repo).latest(now=now)


def test_pg_source_no_runs_raises():
    repo = _FakeRepo(run=None, verdicts={})
    with pytest.raises(StaleConvictionError):
        PgConvictionSource(repo).latest(now=datetime(2026, 6, 29, tzinfo=UTC))
