"""Real-PG end-to-end for the ADR-021 PR-B paired read-path + low_sample guard.

Persists equities rank-IC points for a challenger and an incumbent at the SAME
rebalances (some same-universe, some mismatched), reads them back through
``paired_comparison``, and asserts the same-universe ENFORCEMENT (mismatched
rebalances dropped + counted), the matched-window (frozen-incumbent) delta, and that
the migration-043 ``low_sample`` column round-trips. Cleans up everything it writes.

Skips unless devdb is at migration 043 (``low_sample`` column present — run
``sibyl db migrate``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sibyl.monitoring.scoreboard import persist_equities_rank_ic_point
from sibyl.monitoring.scoreboard_metrics import EQUITIES_GATE_HORIZON_BUCKET
from sibyl.monitoring.scoreboard_pairs import paired_comparison

# ADR-021 #22: the gate reads ONLY the production horizon, so the fixture must persist
# at that horizon (a 252d/proxy row would now be filtered out → n_matched 0).
_GATE_WINDOW_DAYS = int(EQUITIES_GATE_HORIZON_BUCKET.rstrip("d"))

pytestmark = [pytest.mark.integration, pytest.mark.db]

_CHAL = "equities_prb_chal"
_INC = "equities_prb_inc"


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
            "WHERE table_name = 'model_performance_series' AND column_name = 'low_sample'"
        )
        is None
    ):
        pytest.skip("model_performance_series.low_sample missing — run `sibyl db migrate` to 043")
    return instance


def _seed_model(db, model_id: str, version: int) -> None:
    # status='candidate' (NOT 'production') — model_registry has a partial UNIQUE
    # index allowing only one production model per domain, and this test seeds TWO
    # equities models (challenger + incumbent). Only the FK existence matters here.
    db.execute(
        "INSERT INTO model_registry (model_id, domain, version, path, status) "
        "VALUES (%s, 'equities', %s, '/tmp/prb-integ', 'candidate') "
        "ON CONFLICT (model_id) DO NOTHING",
        (model_id, version),
    )


def test_paired_comparison_enforces_universe_and_low_sample(db):
    anchors = [datetime(2026, 3, 6, tzinfo=UTC) + timedelta(days=7 * i) for i in range(3)]
    try:
        _seed_model(db, _CHAL, 1)
        _seed_model(db, _INC, 7)

        # A0, A1 same-universe (paired); A2 mismatched (dropped).
        chal = [(anchors[0], 0.15, "u_a"), (anchors[1], 0.12, "u_b"), (anchors[2], 0.20, "u_c")]
        inc = [(anchors[0], 0.10, "u_a"), (anchors[1], 0.14, "u_b"), (anchors[2], 0.05, "u_X")]
        for mid, ver, rows in ((_CHAL, 1, chal), (_INC, 7, inc)):
            for anchor, ic, uh in rows:
                persist_equities_rank_ic_point(
                    db,
                    model_id=mid,
                    model_version=ver,
                    rank_ic=ic,
                    n_observations=480,
                    window_anchor=anchor,
                    horizon_bucket=EQUITIES_GATE_HORIZON_BUCKET,
                    window_days=_GATE_WINDOW_DAYS,
                    universe_hash=uh,
                    min_n_for_ci=30,
                )

        # A thin-universe row to prove low_sample persists as TRUE.
        persist_equities_rank_ic_point(
            db,
            model_id=_CHAL,
            model_version=1,
            rank_ic=0.30,
            n_observations=9,  # < 30 → low_sample TRUE
            window_anchor=anchors[0] + timedelta(days=70),
            horizon_bucket="252d",
            window_days=252,
            universe_hash="u_thin",
            min_n_for_ci=30,
        )
        thin = db.fetch_one(
            "SELECT low_sample FROM model_performance_series "
            "WHERE model_id = %s AND n_observations = 9",
            (_CHAL,),
        )
        assert thin is not None and thin[0] is True

        res = paired_comparison(
            db,
            domain="equities",
            challenger_id=_CHAL,
            challenger_version=1,
            incumbent_id=_INC,
            incumbent_version=7,
            min_n=2,
        )
        assert res.n_matched == 2  # A0, A1
        assert res.n_dropped_universe_mismatch == 1  # A2 universe differs
        assert res.sufficient is True
        assert res.mean_delta == pytest.approx((0.05 + -0.02) / 2)
    finally:
        db.execute("DELETE FROM model_performance_series WHERE model_id IN (%s, %s)", (_CHAL, _INC))
        db.execute("DELETE FROM model_registry WHERE model_id IN (%s, %s)", (_CHAL, _INC))
