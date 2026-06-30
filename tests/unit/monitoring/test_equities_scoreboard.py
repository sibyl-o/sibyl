"""Unit tests for the ADR-021 PR-A equities rank-IC writer (Option A).

Equities is folded into the unified ``model_performance_series`` as ONE
``metric_kind='composite_rank_ic'`` row per (model, version, weekly rebalance): the
COMPOSITE's cross-sectional IC vs realized forward returns (the 7-source blend, NOT
the model's standalone IC — ADR-021 #20), n=names within a row,
n=rebalances over the series. These tests pin the row shape + the longitudinal
idempotency (re-persist upserts on the window_anchor natural key, no duplicate),
DB-free via a fake that records + simulates the ON CONFLICT upsert.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sibyl.monitoring.scoreboard import (
    _EQUITIES_SERIES_INSERT,
    persist_equities_rank_ic_point,
)
from sibyl.monitoring.scoreboard_metrics import EQUITIES_COMPOSITE_METRIC_KIND

# Column order of _EQUITIES_SERIES_INSERT (mirrors the writer); used to map a
# params tuple to a dict and to extract the natural key for the upsert sim.
_COLS = [
    "model_id",
    "model_version",
    "domain",
    "horizon_bucket",
    "window_days",
    "regime_id",
    "n_observations",
    "rank_ic",
    "rank_ic_ci_low",
    "rank_ic_ci_high",
    "hit_rate",
    "metric_kind",
    "universe_hash",
    "low_sample",
    "window_anchor",
    "computed_at",
]
# (model_id, model_version, domain, horizon_bucket, window_days, regime_id, window_anchor)
_NATURAL_KEY_IDX = (0, 1, 2, 3, 4, 5, 14)


class FakeUpsertDb:
    """Records execute() calls and simulates the model_performance_series upsert.

    A model_performance_series INSERT ... ON CONFLICT collapses onto the natural
    key (so a re-persist of the same rebalance updates in place — no duplicate);
    every other execute() is just recorded (e.g. the festina_composite_stats path).
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...] | None]] = []
        # natural-key -> row dict (simulated table)
        self.mps_rows: dict[tuple[Any, ...], dict[str, Any]] = {}

    def execute(self, query: str, params: tuple[Any, ...] | None = None) -> None:
        self.calls.append((query, params))
        if "model_performance_series" in query and params is not None:
            key = tuple(params[i] for i in _NATURAL_KEY_IDX)
            self.mps_rows[key] = dict(zip(_COLS, params, strict=True))

    def fetch_all_dicts(self, *_a: Any, **_k: Any) -> list[dict[str, Any]]:  # pragma: no cover
        return []


def test_writes_rank_ic_row_with_expected_shape():
    db = FakeUpsertDb()
    anchor = datetime(2026, 3, 6, tzinfo=UTC)
    persist_equities_rank_ic_point(
        db,
        model_id="equities_v7",
        model_version=7,
        rank_ic=0.137,
        n_observations=482,
        window_anchor=anchor,
        horizon_bucket="252d",
        window_days=252,
        universe_hash="deadbeefcafe0001",
        hit_rate=0.58,
    )
    assert len(db.mps_rows) == 1
    row = next(iter(db.mps_rows.values()))
    # The COMPOSITE rank-IC kind (ADR-021 #20) — self-documenting that this is the
    # 7-source blend's IC, NOT model_id's standalone IC; distinct from generic 'rank_ic'.
    assert row["metric_kind"] == EQUITIES_COMPOSITE_METRIC_KIND
    assert row["domain"] == "equities"
    assert row["rank_ic"] == 0.137
    # n_observations = number of names in the scored universe (Option A).
    assert row["n_observations"] == 482
    # window_anchor is the REBALANCE DATE (not the compute time).
    assert row["window_anchor"] == anchor
    assert row["universe_hash"] == "deadbeefcafe0001"
    assert row["hit_rate"] == 0.58
    assert row["regime_id"] is None
    # Per-rebalance CI is NULL on purpose (across-rebalance CI is the gate's job).
    assert row["rank_ic_ci_low"] is None
    assert row["rank_ic_ci_high"] is None


def test_constant_references_universe_hash_and_rank_ic_metric():
    # Guard against drift: the equities INSERT must carry the migration-042 column
    # and write the rank_ic discriminator (it shares the rank_ic COLUMN with NFL,
    # so domain+metric_kind are the discriminators).
    assert "universe_hash" in _EQUITIES_SERIES_INSERT
    assert "model_performance_series_natural_key" in _EQUITIES_SERIES_INSERT
    assert "ON CONFLICT" in _EQUITIES_SERIES_INSERT


def test_idempotent_repersist_same_rebalance_upserts_no_duplicate():
    db = FakeUpsertDb()
    anchor = datetime(2026, 3, 6, tzinfo=UTC)
    kwargs = dict(
        model_id="equities_v7",
        model_version=7,
        n_observations=482,
        window_anchor=anchor,
        horizon_bucket="252d",
        window_days=252,
        universe_hash="hash_v1",
    )
    persist_equities_rank_ic_point(db, rank_ic=0.10, **kwargs)
    # Re-persist the SAME rebalance with a refreshed IC — upsert, not a new row.
    persist_equities_rank_ic_point(db, rank_ic=0.14, **kwargs)
    assert len(db.mps_rows) == 1  # collapsed on the natural key (no duplicate point)
    assert next(iter(db.mps_rows.values()))["rank_ic"] == 0.14  # refreshed in place
    # Two execute() calls fired (both INSERTs) — the upsert is the DB's job.
    assert sum("model_performance_series" in q for q, _ in db.calls) == 2


def test_distinct_rebalances_create_distinct_points():
    db = FakeUpsertDb()
    for day, ic, uhash in [(6, 0.10, "h1"), (13, 0.12, "h2"), (20, 0.09, "h3")]:
        persist_equities_rank_ic_point(
            db,
            model_id="equities_v7",
            model_version=7,
            rank_ic=ic,
            n_observations=480,
            window_anchor=datetime(2026, 3, day, tzinfo=UTC),
            horizon_bucket="252d",
            window_days=252,
            universe_hash=uhash,
        )
    # Three distinct rebalance dates → three distinct longitudinal points.
    assert len(db.mps_rows) == 3
