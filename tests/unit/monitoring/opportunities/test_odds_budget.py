"""Tests for the shared Odds API monthly-budget pacer.

The pacer's job is to make a small monthly allowance (free tier = 500) LAST
the whole month across two independent processes (dashboard + NFL ingester),
instead of being exhausted in the first few days. It enforces two limits:

  1. Reserve floor  — never spend below ``reserve`` remaining.
  2. Pro-rated pace — spread what's left across the days remaining in the
     UTC month.

All time is injected via ``now=`` so the math is deterministic.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.monitoring.opportunities.odds_budget import (
    DEFAULT_MONTHLY_LIMIT,
    OddsBudget,
    odds_request_cost,
)


def _budget(tmp_path: Path, **kw) -> OddsBudget:
    return OddsBudget(persist_path=tmp_path / "odds_budget.json", **kw)


# ── cost model ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("regions", "markets", "expected"),
    [
        ("us", "h2h", 1),
        ("us", "h2h,spreads,totals", 3),
        ("us,uk", "h2h,spreads,totals", 6),
        ("us", "", 1),  # never bills < 1
        ("", "h2h", 1),
    ],
)
def test_odds_request_cost(regions: str, markets: str, expected: int) -> None:
    assert odds_request_cost(regions, markets) == expected


# ── cold start: fail-open ─────────────────────────────────────────────────


def test_cold_start_allows(tmp_path: Path) -> None:
    """No state file yet → allow (so the first call can learn `remaining`)."""
    b = _budget(tmp_path)
    allowed, _ = b.can_spend(3, now=datetime(2026, 6, 20, tzinfo=UTC))
    assert allowed is True
    assert b.remaining(now=datetime(2026, 6, 20, tzinfo=UTC)) == DEFAULT_MONTHLY_LIMIT


# ── reserve floor ─────────────────────────────────────────────────────────


def test_reserve_floor_blocks(tmp_path: Path) -> None:
    b = _budget(tmp_path, reserve=25)
    now = datetime(2026, 6, 20, tzinfo=UTC)
    b.record(remaining=30, used=470, cost_spent=0, now=now)
    # 30 - 10 = 20 < reserve(25) → blocked
    allowed, reason = b.can_spend(10, now=now)
    assert allowed is False
    assert "reserve" in reason.lower()


def test_reserve_floor_allows_above(tmp_path: Path) -> None:
    b = _budget(tmp_path, reserve=25)
    now = datetime(2026, 6, 1, tzinfo=UTC)  # full month ahead → generous pace
    b.record(remaining=400, used=100, cost_spent=0, now=now)
    allowed, _ = b.can_spend(3, now=now)
    assert allowed is True


# ── pro-rated daily pace ──────────────────────────────────────────────────


def test_daily_pace_blocks_when_today_is_spent(tmp_path: Path) -> None:
    b = _budget(tmp_path, reserve=25)
    # June 20: days_left = 30 - 20 + 1 = 11. (300-25)/11 ≈ 25/day.
    now = datetime(2026, 6, 20, 12, 0, tzinfo=UTC)
    b.record(remaining=300, used=200, cost_spent=0, now=now)
    # Spend the day's allowance, then the next call must be blocked.
    spent = 0
    while True:
        ok, reason = b.can_spend(3, now=now)
        if not ok:
            break
        b.record(remaining=300 - spent - 3, used=200, cost_spent=3, now=now)
        spent += 3
        assert spent < 300, "pace never engaged"
    assert "pace" in reason.lower()
    # Roughly one day's pro-rated share, not the whole pile.
    assert spent <= 30


def test_pace_resets_next_day(tmp_path: Path) -> None:
    b = _budget(tmp_path, reserve=25)
    day1 = datetime(2026, 6, 20, 23, 0, tzinfo=UTC)
    b.record(remaining=300, used=200, cost_spent=28, now=day1)  # heavy today
    blocked, _ = b.can_spend(3, now=day1)
    assert blocked is False  # today exhausted
    day2 = datetime(2026, 6, 21, 1, 0, tzinfo=UTC)
    ok, _ = b.can_spend(3, now=day2)
    assert ok is True  # new day → fresh pace


# ── monthly reset ─────────────────────────────────────────────────────────


def test_monthly_reset(tmp_path: Path) -> None:
    b = _budget(tmp_path, reserve=25)
    may = datetime(2026, 5, 31, 12, 0, tzinfo=UTC)
    b.record(remaining=0, used=500, cost_spent=0, now=may)  # exhausted in May
    assert b.can_spend(3, now=may)[0] is False
    june = datetime(2026, 6, 1, 0, 30, tzinfo=UTC)
    # New UTC month → allowance assumed reset to the monthly limit.
    assert b.remaining(now=june) == DEFAULT_MONTHLY_LIMIT
    assert b.can_spend(3, now=june)[0] is True


# ── exhaustion latch (429 / 401) ──────────────────────────────────────────


def test_mark_exhausted_latches(tmp_path: Path) -> None:
    b = _budget(tmp_path, reserve=25)
    now = datetime(2026, 6, 10, tzinfo=UTC)
    b.mark_exhausted(now=now)
    assert b.can_spend(1, now=now)[0] is False


# ── persistence across instances (cross-process) ──────────────────────────


def test_persists_across_instances(tmp_path: Path) -> None:
    now = datetime(2026, 6, 20, tzinfo=UTC)
    a = _budget(tmp_path, reserve=25)
    a.record(remaining=27, used=473, cost_spent=3, now=now)
    # A second instance (simulating the other process) reads the same file.
    b = _budget(tmp_path, reserve=25)
    assert b.remaining(now=now) == 27
    assert b.can_spend(5, now=now)[0] is False  # 27-5=22 < 25


# ── env config ────────────────────────────────────────────────────────────


def test_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ODDS_API_MONTHLY_LIMIT", "20000")
    monkeypatch.setenv("ODDS_API_RESERVE", "100")
    b = OddsBudget.from_env()
    assert b.monthly_limit == 20000
    assert b.reserve == 100
