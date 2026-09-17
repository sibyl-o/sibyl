"""Executable weather producers must not manufacture unsupported venue opinions."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from sibyl.domains.weather.contract_geometry import clear_targets, register_market
from sibyl.domains.weather.data.ensemble_fetcher import EnsembleForecast
from sibyl.domains.weather.data.forecast_service import WeatherForecastService
from sibyl.domains.weather.data.openmeteo_fetcher import ForecastData, forecast_location_basis
from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.domains.weather.plugin import WeatherDomainPlugin
from sibyl.domains.weather.tail_harvester import EnsembleTailHarvester, TailHarvesterConfig

FIXTURES = Path(__file__).parents[3] / "fixtures" / "weather"


@pytest.fixture
def venue(tmp_path):
    capture = json.loads(
        (
            FIXTURES
            / "corpus_sources"
            / "7c5df91a0371d06dc1005c9b3346fca57d4495b8b90f1381736006eedd195dac.json"
        ).read_text()
    )
    market = json.loads(base64.b64decode(capture["body_base64"]))["market"]
    clear_targets()
    target = register_market(market)
    svc = WeatherForecastService(cache_dir=tmp_path / "cache")
    key = f"{target.city}_{target.target_date}"
    location = forecast_location_basis(target.city)
    svc._forecasts[key] = ForecastData(
        city=target.city,
        target_date=target.target_date,
        forecast_high_f=80,
        location_basis=location,
    )
    svc._ensembles[key] = EnsembleForecast(
        city=target.city,
        target_date=target.target_date,
        n_members=31,
        temp_high_p10=65,
        temp_high_p25=70,
        temp_high_p75=85,
        temp_high_p90=100,
        temp_high_std=10,
        temp_high_skew=0,
        location_basis=location,
    )
    plugin = WeatherDomainPlugin(forecast_service=svc)
    parser = plugin.get_parser()
    registry = SimpleNamespace(
        parse_contract=parser.parse,
        get_plugin_by_name=lambda _: plugin,
        get_model_for_contract=lambda _: plugin.get_model(),
    )
    yield target, plugin, registry
    clear_targets()


@pytest.mark.asyncio
async def test_tail_refuses_real_twc_market_when_model_refuses(venue):
    target, plugin, registry = venue
    meta = plugin.get_parser().parse(target.contract_id)
    prediction = plugin.get_model().predict_full(
        target.contract_id, meta, **plugin.get_prediction_context(meta)
    )
    assert prediction["skip_reason"] == "incompatible_weather_artifact_basis"
    strategy = EnsembleTailHarvester(TailHarvesterConfig(bankroll_cents=100000), registry=registry)
    assert (
        await strategy.on_market_data(
            target.contract_id,
            SimpleNamespace(yes_bid_cents=8, yes_ask_cents=10, last_price_cents=9),
        )
        == []
    )


@pytest.mark.parametrize(
    "cid", ["FX-KXHIGH-26JAN15-CHI-T35", "FX-KXLOW-26JAN15-NYC-T20", "FORECASTEX-UHCHI", "FX-UHCHI"]
)
def test_forecastex_is_not_a_kalshi_alias(cid):
    terms = json.loads((FIXTURES / "source_admission" / "forecastex_u_notice.json").read_text())
    assert terms["source_agency"] == "Weather Underground"
    assert terms["product_code"] == "U[H/L/A][region]"
    parser = WeatherContractParser()
    assert not parser.can_handle(cid)
    assert parser.parse(cid) is None


@pytest.mark.asyncio
async def test_forecastex_scanner_refuses_before_qualifying_synthetic_aliases(
    tmp_path, monkeypatch
):
    from sibyl.domains.weather.forecastex_scanner import ForecastExWeatherScanner

    monkeypatch.chdir(tmp_path)

    class Client:
        async def get_market_data(self, ticker):
            pytest.fail("synthetic Kalshi alias must never reach broker qualification")

    scanner = ForecastExWeatherScanner(ibkr_client=Client(), cities=["CHI"])
    result = await scanner.scan(horizon_days=1)
    assert result.markets == []
    assert result.live_validated == 0
    assert result.unsupported_reason
    assert not (tmp_path / "data").exists()


def test_unsupported_forecastex_settlement_stays_pending(monkeypatch):
    from datetime import UTC, datetime

    from sibyl.cli.factory import _make_weather_settler

    async def observation(*args):
        return SimpleNamespace(
            observed_high_f=35.0, observed_low_f=20.0, precipitation_in=0.0, snowfall_in=0.0
        )

    monkeypatch.setattr(
        "sibyl.domains.weather.data.nws_fetcher.NWSFetcher.fetch_observation", observation
    )
    cid = "FX-KXHIGH-26JAN15-CHI-T35"
    batch = _make_weather_settler(
        now_fn=lambda: datetime(2026, 1, 17, tzinfo=UTC), market_fetcher=lambda ids: {}
    )({cid})
    assert list(batch) == []
    assert cid in batch.pending


@pytest.mark.asyncio
async def test_source_bias_mm_ignores_unadmitted_ensemble_and_retains_features(
    tmp_path, monkeypatch
):
    from datetime import UTC, datetime

    from sibyl.domains.weather import corpus
    from sibyl.domains.weather import model as model_module
    from sibyl.domains.weather.bias_trainer import train_bias_from_corpus
    from sibyl.domains.weather.weather_mm import WeatherFairValueBridge, create_weather_market_maker
    from tests.unit.domains.weather.test_corpus import sources

    path = tmp_path / "corpus.json"
    path.write_text(
        json.dumps({"version": corpus.VERSION, "pairs": [sources(i) for i in range(1, 11)]})
    )
    train_bias_from_corpus(path, tmp_path / "model")

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 6, 10, 5, tzinfo=UTC)

    monkeypatch.setattr(model_module, "datetime", Clock)
    pair = sources(11)
    clear_targets()
    target = register_market(json.loads(base64.b64decode(pair["venue"]["body_base64"]))["market"])
    model = model_module.WeatherPredictionModel(model_dir=str(tmp_path / "model"))
    parser = WeatherContractParser()
    context = {"weather_forecast_capture": pair["forecast"]}
    registry = SimpleNamespace(
        parse_contract=parser.parse,
        get_model_for_contract=lambda _: model,
        get_plugin_by_name=lambda _: SimpleNamespace(get_prediction_context=lambda _: context),
    )
    expected = model.predict_full(target.contract_id, parser.parse(target.contract_id), **context)
    assert expected["confidence"] > 0
    bridge = WeatherFairValueBridge()
    mm = create_weather_market_maker()
    bridge.refresh_fair_value(mm, registry, target.contract_id)
    original = mm._fair_values[target.contract_id]
    bridge.refresh_fair_value(
        mm, registry, target.contract_id, ensemble=SimpleNamespace(temp_high_std=10000)
    )
    assert mm._fair_values[target.contract_id] == original
    signals = await mm.on_market_data(
        target.contract_id, SimpleNamespace(yes_bid_cents=40, yes_ask_cents=50)
    )
    assert signals
    for signal in signals:
        assert signal.metadata["forecast_prob"] == expected["probability"]
        assert signal.model_prob == (
            expected["probability"] if signal.side.value == "yes" else 1 - expected["probability"]
        )
        assert signal.metadata["prediction_features"] == expected["features"]
    mm.set_fair_value(target.contract_id, 99, 1.0)
    assert (
        await mm.on_market_data(
            target.contract_id, SimpleNamespace(yes_bid_cents=40, yes_ask_cents=50)
        )
        == []
    )
    # A compatible baseline does not authorize an independent cached-ensemble CDF.
    context["ensemble"] = EnsembleForecast(
        city="CHI",
        target_date="2026-06-11",
        temp_high_p10=55,
        temp_high_p25=60,
        temp_high_p75=75,
        temp_high_p90=95,
        temp_high_skew=0,
    )
    tail = EnsembleTailHarvester(TailHarvesterConfig(bankroll_cents=100000), registry=registry)
    assert (
        await tail.on_market_data(
            target.contract_id,
            SimpleNamespace(yes_bid_cents=1, yes_ask_cents=2, last_price_cents=1),
        )
        == []
    )
    clear_targets()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prediction",
    [
        None,
        {},
        {"probability": 0.9},
        {"probability": 0.9, "confidence": 0},
        {"probability": 0.9, "confidence": float("nan")},
        {"probability": float("inf"), "confidence": 0.8},
        {"probability": 1.1, "confidence": 0.8},
    ],
)
async def test_tail_never_recovers_malformed_prediction_from_cached_ensemble(
    venue, monkeypatch, prediction
):
    _, plugin, registry = venue
    monkeypatch.setattr(plugin.get_model(), "predict_full", lambda *args, **kwargs: prediction)
    strategy = EnsembleTailHarvester(TailHarvesterConfig(bankroll_cents=100000), registry=registry)
    cid = "KXHIGH-26SEP15-CHI-T87"
    assert (
        await strategy.on_market_data(
            cid, SimpleNamespace(yes_bid_cents=8, yes_ask_cents=10, last_price_cents=9)
        )
        == []
    )
