"""persist_strategy_series_point — the per-(strategy, params_version) writer
(ADR-015/021, migration 048).

Honesty gates: an empty series, an n below the caller's canonical floor, or a
NULL headline value must all REFUSE (return None, write nothing) — a refused
point is a missing point, never a fabricated one. A good series writes exactly
one upsert row with the strategy columns populated and the forecast columns
(rank_ic/brier/…) absent from the INSERT entirely.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime

import pytest

from sibyl.monitoring.scoreboard import (
    STRATEGY_SIM_SUFFIX,
    persist_strategy_series_point,
)

ANCHOR = datetime(2026, 6, 30, tzinfo=UTC)


class FakeDb:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple]] = []

    def execute(self, query: str, params=None) -> None:
        self.executed.append((query, params))

    def fetch_all_dicts(self, query: str, params=None) -> list[dict]:
        return []


def _persist(db, **overrides):
    kwargs = dict(
        model_id="tsmom_es",
        model_version=1,
        domain="futures",
        metric_kind="psr",
        n_observations=40,
        min_observations=30,
        window_anchor=ANCHOR,
        window_days=40,
        sim=True,
        psr=0.91,
    )
    kwargs.update(overrides)
    return persist_strategy_series_point(db, **kwargs)


class TestHonestyGates:
    def test_empty_series_refused(self) -> None:
        db = FakeDb()
        assert _persist(db, n_observations=0) is None
        assert db.executed == []

    def test_below_floor_refused(self) -> None:
        db = FakeDb()
        assert _persist(db, n_observations=29) is None
        assert db.executed == []

    def test_null_headline_refused(self) -> None:
        """metric_kind='psr' with psr=None is a fake-zero point — refused."""
        db = FakeDb()
        assert _persist(db, psr=None) is None
        assert db.executed == []

    def test_null_headline_refused_per_kind(self) -> None:
        """Each metric_kind gates on ITS OWN headline (an expectancy point with
        a psr but no expectancy_cents is still refused)."""
        db = FakeDb()
        out = _persist(
            db, domain="options", metric_kind="expectancy", psr=0.9, expectancy_cents=None
        )
        assert out is None
        assert db.executed == []

    def test_unknown_metric_kind_raises(self) -> None:
        with pytest.raises(ValueError):
            _persist(FakeDb(), metric_kind="brier")

    def test_unknown_domain_raises(self) -> None:
        with pytest.raises(ValueError):
            _persist(FakeDb(), domain="nfl")


class TestGoodSeries:
    def test_psr_point_row_shape(self) -> None:
        db = FakeDb()
        record = _persist(db, psr_ci_low=0.85, psr_ci_high=0.95)
        assert record is not None
        assert len(db.executed) == 1
        query, params = db.executed[0]
        assert "INSERT INTO model_performance_series" in query
        assert "ON CONFLICT ON CONSTRAINT model_performance_series_natural_key" in query
        # Column order in _STRATEGY_SERIES_INSERT: model_id, model_version,
        # domain, horizon_bucket, window_days, regime_id, metric, n_observations,
        # metric_kind, psr, psr_ci_low, psr_ci_high, dsr, expectancy_cents,
        # profit_factor, cvar5_cents, cvar_reduction, low_sample, window_anchor,
        # computed_at.
        assert params[0] == "tsmom_es" + STRATEGY_SIM_SUFFIX  # sim discriminator
        assert params[1] == 1
        assert params[2] == "futures"
        assert params[6] == "psr"  # metric natural-key discriminator
        assert params[7] == 40
        assert params[8] == "psr"  # metric_kind
        assert params[9] == 0.91
        assert params[10] == 0.85
        assert params[11] == 0.95
        assert params[18] == ANCHOR
        assert record["model_id"].endswith(STRATEGY_SIM_SUFFIX)
        assert record["psr"] == 0.91
        assert record["rank_ic"] is None  # never mislabelled as an IC

    def test_non_sim_keeps_model_id(self) -> None:
        db = FakeDb()
        record = _persist(db, sim=False)
        assert record is not None
        assert db.executed[0][1][0] == "tsmom_es"
        assert record["sim"] is False

    def test_sim_suffix_not_doubled(self) -> None:
        db = FakeDb()
        _persist(db, model_id="tsmom_es" + STRATEGY_SIM_SUFFIX)
        assert db.executed[0][1][0] == "tsmom_es" + STRATEGY_SIM_SUFFIX

    def test_expectancy_point_with_infinite_pf(self, tmp_path) -> None:
        """profit_factor=inf (no losing trades yet) reaches the PG row but is
        dropped from the JSONL mirror ('Infinity' is not strict JSON)."""
        db = FakeDb()
        record = _persist(
            db,
            domain="options",
            metric_kind="expectancy",
            psr=None,
            expectancy_cents=1200.0,
            profit_factor=math.inf,
            cvar5_cents=-500.0,
            min_observations=8,
            n_observations=9,
            data_root=tmp_path,
        )
        assert record is not None
        _query, params = db.executed[0]
        assert params[13] == 1200.0  # expectancy_cents
        assert math.isinf(params[14])  # profit_factor kept in PG
        assert params[15] == -500.0  # cvar5_cents
        assert "profit_factor" not in record
        line = (tmp_path / "options" / "rolling_ic.jsonl").read_text().splitlines()[-1]
        parsed = json.loads(line)  # strict-parseable — no Infinity leaked
        assert parsed["expectancy_cents"] == 1200.0
        assert parsed["metric_kind"] == "expectancy"
        assert parsed["sim"] is True

    def test_sidecar_appends(self, tmp_path) -> None:
        db = FakeDb()
        _persist(db, data_root=tmp_path)
        _persist(db, data_root=tmp_path, n_observations=41)
        lines = (tmp_path / "futures" / "rolling_ic.jsonl").read_text().splitlines()
        assert len(lines) == 2
        assert all(json.loads(ln)["metric_kind"] == "psr" for ln in lines)
