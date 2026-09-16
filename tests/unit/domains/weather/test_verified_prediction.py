"""The real venue partition must survive discovery, projection and baselines."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather import ladder_cache
from sibyl.domains.weather.contract_geometry import clear_targets, get_target, register_market
from sibyl.domains.weather.market_scanner import WeatherMarketScanner
from sibyl.domains.weather.model import WeatherPredictionModel
from sibyl.domains.weather.parser import WeatherContractParser


@pytest.fixture
def markets():
    clear_targets()
    ladder_cache.clear()
    data = json.loads(
        (Path(__file__).parents[3] / "fixtures/weather/kalshi_chicago_20260616.json").read_text()
    )
    yield data["markets"]
    clear_targets()
    ladder_cache.clear()


def compatible_model(tmp_path):
    from sibyl.domains.weather.data.bias_correction import BiasCorrector
    from sibyl.domains.weather.data.openmeteo_fetcher import forecast_location_basis

    BiasCorrector().save(tmp_path / "bias_corrections.json")
    manifest = {
        "version": "weather_artifact_basis_v1",
        "target_bases": [
            {
                "station": "KMDW",
                "metric": "daily_high",
                "product": "nws_daily_climate",
                "units": "F_integer",
                "geometry_version": "kalshi_daily_integer_v1",
                "forecast_location_basis": forecast_location_basis("CHI"),
            }
        ],
        "artifact_sha256": {
            "bias_corrections.json": hashlib.sha256(
                (tmp_path / "bias_corrections.json").read_bytes()
            ).hexdigest()
        },
    }
    (tmp_path / "weather_target_basis.json").write_text(json.dumps(manifest))
    return WeatherPredictionModel(model_dir=str(tmp_path))


def test_unknown_compact_target_has_no_actionable_prediction(markets, tmp_path):
    cid = markets[0]["ticker"]
    out = compatible_model(tmp_path).predict_full(
        cid, WeatherContractParser().parse(cid), forecast_high_f=50
    )
    assert out["confidence"] == 0
    assert out["skip_reason"] == "unverified_weather_target"


def test_discovery_preserves_authoritative_metadata(markets):
    scanner = WeatherMarketScanner(MagicMock())
    from sibyl.exchanges.kalshi.schemas import parse_market_listing

    row = scanner._parse_market(
        parse_market_listing(next(m for m in markets if m["ticker"].endswith("B75.5")))
    )
    assert row is not None
    assert row.parsed.extra["weather_target"]["floor_strike"] == 75
    assert get_target(row.ticker).station == "KMDW"


def test_registered_ladder_uses_endpoints_and_interval_mass(markets, tmp_path):
    for market in markets:
        register_market(market)
    cids = [m["ticker"] for m in markets]
    ladder_cache.build_from_contracts(cids)
    assert ladder_cache.get("CHI", "2026-06-16", "daily_high") == [70.5, 72.5, 74.5, 76.5, 78.5]
    model = compatible_model(tmp_path)
    outputs = [
        model.predict_full(cid, WeatherContractParser().parse(cid), forecast_high_f=75.5)
        for cid in cids
    ]
    assert sum(p["probability"] for p in outputs) == pytest.approx(1)
    interval = outputs[cids.index("KXHIGHCHI-26JUN16-B75.5")]
    assert interval["probability"] == pytest.approx(
        get_target("KXHIGHCHI-26JUN16-B75.5").normal_probability(75.5, 3.5)
    )
    assert interval["weather_target"]["station"] == "KMDW"
    model = compatible_model(tmp_path)
    out = model.predict_full(
        "KXHIGHCHI-26JUN16-B75.5",
        WeatherContractParser().parse("KXHIGHCHI-26JUN16-B75.5"),
        forecast_high_f=50,
    )
    assert out["probability"] < 0.001


def test_unknown_contract_does_not_populate_executable_ladder(markets):
    assert ladder_cache.build_from_contracts([m["ticker"] for m in markets]) == 0


def test_forecast_grid_and_chicago_observations_use_rule_stations(markets):
    from sibyl.domains.weather.data.metar_fetcher import CITY_STATIONS as METAR_STATIONS
    from sibyl.domains.weather.data.nws_fetcher import CITY_STATIONS
    from sibyl.domains.weather.data.openmeteo_fetcher import CITY_COORDS

    fixture = json.loads(
        (
            Path(__file__).parents[3] / "fixtures/weather/nws_station_locations_20260916.json"
        ).read_text()
    )
    for city, station in [
        ("CHI", "KMDW"),
        ("NYC", "KNYC"),
        ("LAX", "KLAX"),
        ("MIA", "KMIA"),
        ("DEN", "KDEN"),
    ]:
        lon, lat = fixture["stations"][station]["coordinates"]
        assert CITY_COORDS[city] == (lat, lon)
    assert CITY_STATIONS["CHI"] == METAR_STATIONS["CHI"] == "KMDW"


def test_metadata_for_another_contract_cannot_bypass_unknown_target(markets, tmp_path):
    meta = WeatherContractParser().parse("KXHIGH-26JUN16-CHI-T75")
    out = compatible_model(tmp_path).predict_full(markets[0]["ticker"], meta, forecast_high_f=50)
    assert out["confidence"] == 0
    assert out["skip_reason"] == "unverified_weather_target"


@pytest.mark.anyio
async def test_quote_capture_keeps_source_payload_immutable(markets):
    import copy
    from unittest.mock import AsyncMock

    import httpx

    from sibyl.execution.quote_feed import _fetch_public_quote

    payload = dict(markets[0], yes_bid=40, yes_ask=42)
    original = copy.deepcopy(payload)
    response = httpx.Response(
        200, json={"market": payload}, request=httpx.Request("GET", "https://venue.example/market")
    )
    client = AsyncMock()
    client.get.return_value = response
    cid = payload["ticker"]
    assert await _fetch_public_quote(client, cid) == (40, 42)
    target = get_target(cid)
    assert target is not None
    assert target.source == str(response.url)
    assert payload == original
    payload["cap_strike"] = 100
    assert target.to_dict() != payload
    assert target.target_id == get_target(cid).target_id


@pytest.mark.anyio
async def test_quote_response_for_another_ticker_is_rejected(markets):
    from unittest.mock import AsyncMock

    import httpx

    from sibyl.execution.quote_feed import _fetch_public_quote

    payload = dict(markets[0], yes_bid=40, yes_ask=42)
    client = AsyncMock()
    client.get.return_value = httpx.Response(
        200, json={"market": payload}, request=httpx.Request("GET", "https://venue.example/market")
    )
    assert await _fetch_public_quote(client, markets[1]["ticker"]) is None
    assert get_target(payload["ticker"]) is None
