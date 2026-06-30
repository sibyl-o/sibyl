"""Real-PG end-to-end for the ADR-021 PR-A equities rank-IC writer.

Exercises ``persist_equities_rank_ic_point`` against real PostgreSQL: the row
lands with ``metric_kind='composite_rank_ic'`` (the composite blend's IC, #20), the
universe_hash + per-rebalance NULL CI,
and — the load-bearing part — the migration-041 ``window_anchor`` natural key
(``NULLS NOT DISTINCT`` on the NULL regime_id) makes a re-persist of the SAME
rebalance UPSERT in place (no duplicate longitudinal point), while a DIFFERENT
rebalance date appends a new point.

Seeds a temporary ``model_registry`` row (provenance parity with the live path)
and cleans up everything it writes. Skips unless devdb is at migration 042
(``universe_hash`` column present — run ``sibyl db migrate``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.monitoring.scoreboard import persist_equities_rank_ic_point
from sibyl.monitoring.scoreboard_metrics import EQUITIES_COMPOSITE_METRIC_KIND

pytestmark = [pytest.mark.integration, pytest.mark.db]

_MODEL_ID = "equities_pra_integ"
_VERSION = 7


@pytest.fixture
def db():
    try:
        from sibyl.db import SibylDatabase
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"sibyl.db import failed: {e}")
    try:
        instance = SibylDatabase.from_env()
        instance.fetch_one("SELECT 1")
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"devdb unavailable: {e}")
    if (
        instance.fetch_one(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'model_performance_series' AND column_name = 'universe_hash'"
        )
        is None
    ):
        pytest.skip(
            "model_performance_series.universe_hash missing — run `sibyl db migrate` to 042"
        )
    return instance


def test_equities_rank_ic_point_and_idempotent_upsert(db):
    anchor = datetime(2026, 3, 6, tzinfo=UTC)

    def _count() -> int:
        return db.fetch_one(
            "SELECT count(*) FROM model_performance_series WHERE model_id = %s", (_MODEL_ID,)
        )[0]

    try:
        db.execute(
            "INSERT INTO model_registry (model_id, domain, version, path, status) "
            "VALUES (%s, 'equities', %s, '/tmp/pra-integ', 'production') "
            "ON CONFLICT (model_id) DO NOTHING",
            (_MODEL_ID, _VERSION),
        )

        persist_equities_rank_ic_point(
            db,
            model_id=_MODEL_ID,
            model_version=_VERSION,
            rank_ic=0.131,
            n_observations=482,
            window_anchor=anchor,
            horizon_bucket="252d",
            window_days=252,
            universe_hash="abc123def4560001",
            hit_rate=0.58,
        )

        row = db.fetch_one_dict(
            "SELECT n_observations, rank_ic, rank_ic_ci_low, rank_ic_ci_high, metric_kind, "
            "domain, universe_hash, window_anchor, hit_rate, regime_id "
            "FROM model_performance_series WHERE model_id = %s "
            "ORDER BY computed_at DESC LIMIT 1",
            (_MODEL_ID,),
        )
        assert row is not None
        # ADR-021 #20: the composite metric_kind (the 7-source blend's IC), not the
        # generic 'rank_ic' — the QUANTITY is honest while model_id stays the comparison key.
        assert row["metric_kind"] == EQUITIES_COMPOSITE_METRIC_KIND
        assert row["domain"] == "equities"
        assert row["n_observations"] == 482
        assert row["rank_ic"] == pytest.approx(0.131)
        assert row["universe_hash"] == "abc123def4560001"
        assert row["hit_rate"] == pytest.approx(0.58)
        # Per-rebalance CI is NULL on purpose (across-rebalance CI is the gate's job).
        assert row["rank_ic_ci_low"] is None
        assert row["rank_ic_ci_high"] is None
        assert row["regime_id"] is None
        assert _count() == 1

        # Re-persist the SAME rebalance (same window_anchor) with a refreshed IC →
        # the window_anchor natural key (NULLS NOT DISTINCT) upserts in place.
        persist_equities_rank_ic_point(
            db,
            model_id=_MODEL_ID,
            model_version=_VERSION,
            rank_ic=0.140,
            n_observations=482,
            window_anchor=anchor,
            horizon_bucket="252d",
            window_days=252,
            universe_hash="abc123def4560001",
        )
        assert _count() == 1, "re-persisting the same rebalance duplicated the series point"
        refreshed = db.fetch_one(
            "SELECT rank_ic FROM model_performance_series WHERE model_id = %s "
            "AND window_anchor = %s",
            (_MODEL_ID, anchor),
        )
        assert refreshed[0] == pytest.approx(0.140)

        # A DIFFERENT rebalance date appends a NEW longitudinal point.
        persist_equities_rank_ic_point(
            db,
            model_id=_MODEL_ID,
            model_version=_VERSION,
            rank_ic=0.118,
            n_observations=479,
            window_anchor=anchor + timedelta(days=7),
            horizon_bucket="252d",
            window_days=252,
            universe_hash="abc123def4560002",
        )
        assert _count() == 2
    finally:
        db.execute("DELETE FROM model_performance_series WHERE model_id = %s", (_MODEL_ID,))
        db.execute("DELETE FROM model_registry WHERE model_id = %s", (_MODEL_ID,))
