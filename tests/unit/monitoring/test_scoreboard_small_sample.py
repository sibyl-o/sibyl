"""Small-sample CI guards (ADR-021 Phase-2 PR-B).

A confidence interval on too few observations is ABSENT, not tentative: the
persisted CI columns are NULL and a ``low_sample`` flag is set so a downstream
promotion gate can never read a decisive-looking interval off an underpowered row.
A CI wider than ``max_ci_halfwidth`` (even at n>=min) is ALSO flagged. These tests
pin the guard function plus its wiring into the binary, scalar-bracket (crypto), and
equities persist paths.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from sibyl.monitoring.scoreboard import (
    ScalarBracketResult,
    ScoreboardConfig,
    ScoreboardSubscriber,
    compute_scoreboard,
    persist_equities_rank_ic_point,
)
from sibyl.monitoring.scoreboard_metrics import SmallSampleConfig, guard_small_sample


class _CapturingDb:
    """Captures model_performance_series INSERTs as col->value dicts (parses the SQL)."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        if "model_performance_series" in query and params is not None:
            m = re.search(r"\((.*?)\)\s*VALUES", query, re.DOTALL)
            assert m is not None
            cols = [c.strip() for c in m.group(1).split(",")]
            self.rows.append(dict(zip(cols, params, strict=True)))

    def fetch_all_dicts(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:  # pragma: no cover
        return []


# ── The guard function itself ───────────────────────────────────────────────


def test_guard_below_min_n_nulls_ci_and_flags():
    lo, hi, low = guard_small_sample(8, 0.10, 0.30, SmallSampleConfig(min_n_for_ci=30))
    assert (lo, hi) == (None, None)  # CI ABSENT, not a wide band
    assert low is True


def test_guard_at_or_above_min_n_keeps_ci():
    lo, hi, low = guard_small_sample(50, 0.10, 0.30, SmallSampleConfig(min_n_for_ci=30))
    assert (lo, hi) == (0.10, 0.30)
    assert low is False


def test_guard_width_ceiling_flags_but_keeps_ci():
    # n clears the count floor, but the CI is too wide → flagged, CI kept.
    lo, hi, low = guard_small_sample(
        50, 0.0, 0.5, SmallSampleConfig(min_n_for_ci=30, max_ci_halfwidth=0.1)
    )
    assert (lo, hi) == (0.0, 0.5)  # half-width 0.25 > 0.1
    assert low is True


def test_guard_narrow_ci_not_flagged():
    lo, hi, low = guard_small_sample(
        50, 0.0, 0.1, SmallSampleConfig(min_n_for_ci=30, max_ci_halfwidth=0.1)
    )
    assert (lo, hi) == (0.0, 0.1)  # half-width 0.05 <= 0.1
    assert low is False


def test_guard_missing_ci_at_high_n_passes_through_unflagged():
    # The equities per-rebalance case: CI is NULL by design, only the count matters.
    lo, hi, low = guard_small_sample(
        400, None, None, SmallSampleConfig(min_n_for_ci=30, max_ci_halfwidth=0.1)
    )
    assert (lo, hi) == (None, None)
    assert low is False


# ── Binary (NFL) persist path ───────────────────────────────────────────────


def _binary_rows(n: int) -> list[dict[str, Any]]:
    sat = datetime(2026, 3, 1, tzinfo=UTC)
    return [
        {
            "predicted_prob": 0.6 if i % 2 else 0.4,
            "outcome": bool(i % 2),
            "side_known": True,
            "market_price_cents": 50,
            "gross_pnl_cents": 1,
            "cost_cents": None,
            "realized_pnl_cents": 1,
            "settled_at": sat,
        }
        for i in range(n)
    ]


def test_binary_persist_small_n_nulls_brier_ci_and_flags():
    cfg = ScoreboardConfig(bootstrap_n=50, min_n_for_ci=30)
    result = compute_scoreboard(
        _binary_rows(6), model_id="nfl_v3", model_version=3, domain="nfl", config=cfg
    )
    # The raw compute still produces a (small-n) Brier CI...
    assert result.signal.brier_ci_low is not None
    db = _CapturingDb()
    ScoreboardSubscriber(db=db, config=cfg)._persist_series(db, result)
    row = db.rows[-1]
    # ...but the persisted row nulls it and flags the row.
    assert row["brier_ci_low"] is None
    assert row["brier_ci_high"] is None
    assert row["rank_ic_ci_low"] is None  # directional cohort also < 30
    assert row["low_sample"] is True


def test_binary_persist_large_n_keeps_ci_unflagged():
    cfg = ScoreboardConfig(bootstrap_n=50, min_n_for_ci=30)
    result = compute_scoreboard(
        _binary_rows(40), model_id="nfl_v3", model_version=3, domain="nfl", config=cfg
    )
    db = _CapturingDb()
    ScoreboardSubscriber(db=db, config=cfg)._persist_series(db, result)
    row = db.rows[-1]
    assert row["brier_ci_low"] is not None and row["brier_ci_high"] is not None
    assert row["low_sample"] is False


# ── Scalar-bracket (crypto) persist path ────────────────────────────────────


def _scalar_result(n_events: int) -> ScalarBracketResult:
    return ScalarBracketResult(
        model_id="crypto_v16b",
        model_version=16,
        domain="crypto",
        horizon_bucket="all",
        window_days=365,
        computed_at=datetime(2026, 3, 1, tzinfo=UTC),
        window_anchor=datetime(2026, 3, 1, tzinfo=UTC),
        metric_kind="rps",
        n_events=n_events,
        n_brackets=n_events * 3,
        rps=0.2,
        rps_ci_low=0.1,
        rps_ci_high=0.3,
        top1_hit_rate=0.5,
        top1_baseline=0.33,
        brier=0.15,
        ece=0.05,
        health={},
    )


def test_scalar_persist_small_n_events_nulls_rps_ci_and_flags():
    cfg = ScoreboardConfig(min_n_for_ci=30)
    db = _CapturingDb()
    ScoreboardSubscriber(db=db, config=cfg)._persist_scalar_series(db, _scalar_result(5))
    row = db.rows[-1]
    assert row["rps_ci_low"] is None and row["rps_ci_high"] is None
    assert row["low_sample"] is True


def test_scalar_persist_large_n_events_keeps_rps_ci():
    cfg = ScoreboardConfig(min_n_for_ci=30)
    db = _CapturingDb()
    ScoreboardSubscriber(db=db, config=cfg)._persist_scalar_series(db, _scalar_result(60))
    row = db.rows[-1]
    assert row["rps_ci_low"] == 0.1 and row["rps_ci_high"] == 0.3
    assert row["low_sample"] is False


# ── Equities persist path ───────────────────────────────────────────────────


def test_equities_persist_thin_universe_flags_low_sample():
    db = _CapturingDb()
    persist_equities_rank_ic_point(
        db,
        model_id="equities_v7",
        model_version=7,
        rank_ic=0.13,
        n_observations=12,  # only 12 names — too thin
        window_anchor=datetime(2026, 3, 6, tzinfo=UTC),
        horizon_bucket="252d",
        window_days=252,
        universe_hash="h1",
        min_n_for_ci=30,
    )
    row = db.rows[-1]
    assert row["low_sample"] is True
    assert row["rank_ic_ci_low"] is None  # equities marginal CI is NULL by design


def test_equities_persist_full_universe_not_flagged():
    db = _CapturingDb()
    persist_equities_rank_ic_point(
        db,
        model_id="equities_v7",
        model_version=7,
        rank_ic=0.13,
        n_observations=482,
        window_anchor=datetime(2026, 3, 6, tzinfo=UTC),
        horizon_bucket="252d",
        window_days=252,
        universe_hash="h1",
        min_n_for_ci=30,
    )
    assert db.rows[-1]["low_sample"] is False
