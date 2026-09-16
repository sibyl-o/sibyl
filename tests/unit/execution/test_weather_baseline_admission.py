"""Verified observations must inherit an admitted compact forecast, never a legacy memo."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from sibyl.domains.weather import ladder_cache
from sibyl.domains.weather.contract_geometry import clear_targets, register_market
from sibyl.domains.weather.data.bias_correction import BiasCorrector
from sibyl.domains.weather.data.openmeteo_fetcher import forecast_location_basis
from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.domains.weather.plugin import WeatherDomainPlugin
from sibyl.domains.weather.settlement import resolve_markets
from sibyl.execution.live_trader import LiveTrader
from sibyl.learning.alpha_event_ledger import AlphaEventLedger
from sibyl.monitoring.weather_partition_scoreboard import compute_verified_weather_scoreboard

REPO = Path(__file__).resolve().parents[3]
LEGACY = "KXHIGH-26JUN16-CHI-T75"


class CapturingDb:
    def __init__(self):
        self.rows = []

    def execute(self, sql, args):
        self.rows.append(dict(zip(AlphaEventLedger._INSERT_COLUMNS, args, strict=True)))


@pytest.fixture
def markets():
    clear_targets()
    ladder_cache.clear()
    markets = json.loads(
        (REPO / "tests/fixtures/weather/kalshi_chicago_20260616.json").read_text()
    )["markets"]
    for market in markets:
        assert register_market(market) is not None
    ladder_cache.build_from_contracts([*[m["ticker"] for m in markets], LEGACY])
    yield markets
    clear_targets()
    ladder_cache.clear()


def compatible_artifact(path):
    BiasCorrector().save(path / "bias_corrections.json")
    (path / "weather_target_basis.json").write_text(
        json.dumps(
            {
                "version": "weather_artifact_basis_v1",
                "target_bases": [
                    {
                        "station": "KMDW",
                        "product": "nws_daily_climate",
                        "metric": "daily_high",
                        "units": "F_integer",
                        "geometry_version": "kalshi_daily_integer_v1",
                        "forecast_location_basis": forecast_location_basis("CHI"),
                    }
                ],
                "artifact_sha256": {
                    "bias_corrections.json": hashlib.sha256(
                        (path / "bias_corrections.json").read_bytes()
                    ).hexdigest()
                },
            }
        )
    )


def record_and_score(model, markets):
    contracts = [m["ticker"] for m in markets]
    trader = LiveTrader.__new__(LiveTrader)
    trader._config = SimpleNamespace(
        contract_ids=contracts,
        tournament_variant=None,
        tournament_model_id=None,
        model_dir="",
        domains={},
        production_model_id="weather_fixture",
        mode="paper",
    )
    trader._domain_registry = SimpleNamespace(
        get_model=lambda _: model, registered_domains=["weather"]
    )
    trader._quote_quality_info = lambda _: dict(
        source="kalshi_live",
        bid_cents=40,
        ask_cents=45,
        updated_at=datetime.now(UTC),
        age_s=0.1,
        fresh=True,
    )
    trader._weather_observed = None
    trader._weather_snapshots = None
    trader._forecast_seen = set()
    trader._signal_registry = {}
    trader._alpha_model_cache = {}
    trader._get_regime_state = lambda: 0
    trader._resolve_alpha_model_identity = lambda _: (2, "")
    db = CapturingDb()
    trader._alpha_ledger = AlphaEventLedger(db=db)
    trader._record_weather_baseline_observations()

    resolved = resolve_markets(set(contracts), lambda _: {m["ticker"]: m for m in markets})
    truth = {cid: (outcome, value) for cid, outcome, value in resolved.items}
    for row in db.rows:
        cid = row["contract_id"]
        row["weather_target"] = json.loads(row["weather_target"])
        row["scalar_bracket_event_id"] = row["event_ticker"]
        row["outcome"], row["realized_value"] = truth[cid]
        row["realized_source"] = resolved.provenance[cid]["realized_source"]
        row["settled_at"] = datetime.now(UTC)
    scored = compute_verified_weather_scoreboard(
        db.rows,
        model_id="weather_fixture",
        model_version=2,
        domain="weather",
        metric="daily_high",
        product="nws_daily_climate",
        record_only=True,
        bootstrap_n=10,
    )
    return db.rows, scored


@pytest.mark.parametrize("admitted_artifact", [False, True])
def test_legacy_memo_cannot_record_refused_compact_forecast(tmp_path, markets, admitted_artifact):
    if admitted_artifact:
        compatible_artifact(tmp_path)
    plugin = WeatherDomainPlugin(
        model_dir=str(tmp_path if admitted_artifact else REPO / "models/weather_v2"),
        config={"forecast_high_f": 75.5},
    )
    model, parser = plugin.get_model(), WeatherContractParser()
    cid = markets[0]["ticker"]
    meta = parser.parse(cid)
    denied = model.predict_full(cid, meta, **plugin.get_prediction_context(meta))
    assert denied["confidence"] == 0
    assert denied["skip_reason"] == (
        "no_forecast_data" if admitted_artifact else "incompatible_weather_artifact_basis"
    )
    legacy_meta = parser.parse(LEGACY)
    old = model.predict_full(LEGACY, legacy_meta, **plugin.get_prediction_context(legacy_meta))
    assert old["confidence"] > 0

    rows, scored = record_and_score(model, markets)
    assert rows == []
    assert scored.n_events == 0


def test_accepted_compact_memo_survives_later_legacy_forecast(tmp_path, markets):
    compatible_artifact(tmp_path)
    plugin = WeatherDomainPlugin(model_dir=str(tmp_path))
    model, parser = plugin.get_model(), WeatherContractParser()
    expected = {}
    for market in markets:
        cid = market["ticker"]
        result = model.predict_full(cid, parser.parse(cid), forecast_high_f=75.5)
        assert result["confidence"] > 0
        expected[cid] = result["probability"]
    # Most recent memo for the same city/day is deliberately a different,
    # unverified forecast; it cannot replace the compact distribution.
    assert model.predict_full(LEGACY, parser.parse(LEGACY), forecast_high_f=89.5)["confidence"] > 0
    rows, scored = record_and_score(model, markets)
    assert len(rows) == 6
    assert {r["contract_id"]: r["predicted_prob"] for r in rows} == pytest.approx(expected)
    assert sum(r["predicted_prob"] for r in rows) == pytest.approx(1.0)
    assert scored.n_events == 1
