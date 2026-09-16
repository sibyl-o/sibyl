"""Corrected interval cohorts require frozen rules, a partition and scalar truth."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.domains.weather.contract_geometry import WeatherTarget
from sibyl.monitoring.weather_partition_scoreboard import compute_verified_weather_scoreboard

NOW = datetime(2026, 6, 17, 18, tzinfo=UTC)


def rows():
    markets = json.loads(
        (Path(__file__).parents[2] / "fixtures/weather/kalshi_chicago_20260616.json").read_text()
    )["markets"]
    result = []
    for m in markets:
        t = WeatherTarget.from_market(m)
        result.append(
            {
                "contract_id": t.contract_id,
                "weather_target": t.to_dict(),
                "predicted_prob": t.normal_probability(75.5, 3.5),
                "outcome": m["result"] == "yes",
                "realized_value": 77.0,
                "realized_source": {
                    "kind": "kalshi_final_expiration_value",
                    "source": t.source,
                    "retrieved_at": NOW.isoformat(),
                    "target_id": t.target_id,
                    "station": t.station,
                    "product": t.product,
                    "target_date": t.target_date,
                    "units": t.units,
                },
                "predicted_at": datetime(2026, 6, 15, 18, tzinfo=UTC),
                "settled_at": NOW,
                "scalar_bracket_event_id": "WX:DAILY_HIGH:2026-06-16:CHI",
                "record_only": True,
            }
        )
    return result


def compute(data, *, record_only=True):
    return compute_verified_weather_scoreboard(
        data,
        model_id="wx",
        model_version=1,
        domain="weather",
        metric="daily_high",
        product="nws_daily_climate",
        record_only=record_only,
        bootstrap_n=10,
        computed_at=NOW,
    )


def test_verified_full_partition_scores_in_separate_cohort():
    result = compute(rows())
    assert result.n_events == 1
    assert result.crps is not None and result.crps > 0
    assert result.metric == "daily_high@kalshi_daily_integer_v1:nws_daily_climate:baseline"
    assert result.health["n_fallback_y"] == 0
    assert result.health["geometry_version"] == "kalshi_daily_integer_v1"


def test_old_null_targets_never_reinterpreted_or_mixed():
    data = rows()
    legacy = [{**r, "weather_target": None, "predicted_prob": 0.99} for r in data]
    assert compute(legacy).n_events == 0
    assert compute(data + legacy).crps == compute(data).crps


@pytest.mark.parametrize(
    "field,value",
    [
        ("realized_source", None),
        ("realized_value", None),
        ("realized_value", 76),
        ("outcome", None),
    ],
)
def test_missing_or_conflicting_scalar_evidence_cannot_create_crps(field, value):
    data = rows()
    data[0][field] = value
    assert compute(data).n_events == 0


def test_final_value_requires_exact_target_and_product_match():
    data = rows()
    data[0]["realized_source"] = {**data[0]["realized_source"], "station": "KORD"}
    assert compute(data).n_events == 0


def test_partial_partition_and_non_unit_mass_refuse():
    data = rows()
    assert compute(data[:-1]).n_events == 0
    data[0]["predicted_prob"] += 0.1
    assert compute(data).n_events == 0


def test_decision_and_baseline_rows_are_never_unioned():
    data = rows()
    data[0]["record_only"] = False
    assert compute(data).n_events == 0
    assert compute(data, record_only=False).n_events == 0


def test_baseline_snapshot_cannot_mix_forecast_times():
    data = rows()
    data[0]["predicted_at"] = datetime(2026, 6, 16, 18, tzinfo=UTC)
    assert compute(data).n_events == 0


def test_corrupt_target_hash_rejected_without_ticker_fallback():
    data = rows()
    data[0]["weather_target"] = {**data[0]["weather_target"], "cap_strike": 99}
    assert compute(data).n_events == 0


def test_subscriber_scores_complete_baseline_but_not_incomplete_decisions(tmp_path):
    from unittest.mock import MagicMock

    from sibyl.learning.settlement_bus import SettlementEvent
    from sibyl.monitoring.scoreboard import ScoreboardConfig, ScoreboardSubscriber

    data = rows()
    decisions = [{**r, "record_only": False} for r in data[:2]]
    db = MagicMock()
    db.fetch_all_dicts.return_value = data + decisions
    sub = ScoreboardSubscriber(db, config=ScoreboardConfig(min_observations=1, bootstrap_n=10))
    sub._append_sidecar = MagicMock()
    event = SettlementEvent(
        contract_id=data[0]["contract_id"],
        predicted_prob=0.5,
        outcome=False,
        realized_pnl_cents=0,
        side="yes",
        domain="weather",
        model_id="wx",
        model_version=1,
        settled_at=NOW,
        weather_target=data[0]["weather_target"],
    )
    sub.on_settlement(event)
    assert db.execute.call_count == 1
    metric = db.execute.call_args.args[1][6]
    assert metric.endswith(":baseline")
    assert "@kalshi_daily_integer_v1:nws_daily_climate" in metric
    record = sub._append_sidecar.call_args.args[1]
    assert record["health"]["record_only"] is True
    assert record["health"]["baseline_is_strategy_skill"] is False


def test_baseline_cannot_be_selected_as_primary_measurement_or_live_gate():
    from sibyl.autopilot.live_confirmation import LIVE_GATE_DOMAINS
    from sibyl.monitoring.measurement_health import _LATEST_SERIES_SELECT

    assert "weather" not in LIVE_GATE_DOMAINS
    assert "baseline" in _LATEST_SERIES_SELECT


@pytest.mark.parametrize("field,value", [("station", "KORD"), ("product", "weather_company_daily")])
def test_one_partition_cannot_mix_verified_station_or_product(field, value):
    from dataclasses import replace

    data = rows()
    target = replace(WeatherTarget.from_snapshot(data[0]["weather_target"]), **{field: value})
    data[0]["weather_target"] = target.to_dict()
    data[0]["realized_source"] = {
        **data[0]["realized_source"],
        field: value,
        "target_id": target.target_id,
    }
    assert compute(data).n_events == 0


class ReceiptDb:
    """Persistence port that can fail after an earlier cohort has landed."""

    def __init__(self, data):
        self.data = data
        self.persisted = []
        self.attempts = 0
        self.fail_on_attempt = None

    def fetch_all_dicts(self, query, params):
        return self.data

    def execute(self, query, params):
        self.attempts += 1
        if self.attempts == self.fail_on_attempt:
            raise RuntimeError("series write unavailable")
        self.persisted.append(params)


def receipt_subscriber(data, tmp_path):
    from sibyl.learning.settlement_bus import SettlementEvent
    from sibyl.monitoring.scoreboard import ScoreboardConfig, ScoreboardSubscriber

    db = ReceiptDb(data)
    sub = ScoreboardSubscriber(
        db,
        config=ScoreboardConfig(min_observations=1, bootstrap_n=10, data_root=tmp_path),
    )
    event = SettlementEvent(
        contract_id="KXHIGHCHI-26JUN16-B75.5",
        predicted_prob=0.2,
        outcome=False,
        realized_pnl_cents=0,
        side="yes",
        domain="weather",
        model_id="wx",
        model_version=1,
        settled_at=NOW,
    )
    return db, sub, event


@pytest.mark.parametrize("n_rows,written", [(0, False), (5, False), (6, True)])
def test_compact_crps_receipt_reports_actual_persistence(tmp_path, n_rows, written):
    db, sub, event = receipt_subscriber(rows()[:n_rows], tmp_path)
    assert sub._on_settlement_crps(event, db, "weather", "wx", 1) is written
    assert len(db.persisted) == int(written)
    assert sub.computed == int(written)
    # A complete event is already scored, while an incomplete event still has
    # nothing to write. Neither should acknowledge a new persistence on replay.
    assert sub._on_settlement_crps(event, db, "weather", "wx", 1) is False
    assert len(db.persisted) == int(written)


@pytest.mark.parametrize("fail_on_attempt", [1, 2])
def test_compact_crps_failed_cohort_remains_retryable(tmp_path, fail_on_attempt):
    data = rows()
    data += [{**r, "record_only": False} for r in data]
    db, sub, event = receipt_subscriber(data, tmp_path)
    db.fail_on_attempt = fail_on_attempt
    with pytest.raises(RuntimeError, match="series write unavailable"):
        sub._on_settlement_crps(event, db, "weather", "wx", 1)
    assert len(db.persisted) == fail_on_attempt - 1
    assert sub.computed == fail_on_attempt - 1
    assert sub._on_settlement_crps(event, db, "weather", "wx", 1) is True
    assert sub._on_settlement_crps(event, db, "weather", "wx", 1) is False
    assert sub.computed == 2
    assert {p[6] for p in db.persisted} == {
        "daily_high@kalshi_daily_integer_v1:nws_daily_climate:decision",
        "daily_high@kalshi_daily_integer_v1:nws_daily_climate:baseline",
    }
