"""Independent weather probability paths cannot guess compact market meanings."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from sibyl.domains.weather.contract_geometry import clear_targets, get_target, register_market
from sibyl.domains.weather.hrrr_override import HRRROverrideConfig, HRRROverrideStrategy
from sibyl.domains.weather.market_scanner import WeatherMarketScanner
from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.domains.weather.threshold_arb import ThresholdArbScanner
from sibyl.domains.weather.weather_mm import WeatherFairValueBridge, create_weather_market_maker

CID = "KXHIGHCHI-26JUN16-B75.5"


@pytest.fixture(autouse=True)
def clean_targets():
    clear_targets()
    yield
    clear_targets()


def fixture():
    return json.loads(
        (Path(__file__).parents[3] / "fixtures/weather/kalshi_chicago_20260616.json").read_text()
    )["markets"]


def registry(prob=0.5, confidence=0.0):
    r = MagicMock()
    r.parse_contract.side_effect = WeatherContractParser().parse
    r.get_model_for_contract.return_value.predict_full.return_value = {
        "probability": prob,
        "confidence": confidence,
        "lead_days": 0,
    }
    r.get_plugin_by_name.return_value.get_prediction_context.return_value = {
        "forecast_high_f": 40,
        "hrrr": SimpleNamespace(forecast_high_f=50, forecast_low_f=30),
    }
    return r


def market():
    return SimpleNamespace(yes_bid_cents=40, yes_ask_cents=44, last_price_cents=42)


@pytest.mark.anyio
async def test_hrrr_cannot_override_unknown_geometry_neutral_stub():
    strategy = HRRROverrideStrategy(
        registry=registry(), config=HRRROverrideConfig(bankroll_cents=100000)
    )
    assert await strategy.on_market_data(CID, market()) == []


@pytest.mark.anyio
async def test_hrrr_projects_interval_and_preserves_yes_probability():
    for m in fixture():
        register_market(m)
    r = registry(0.2, 0.7)
    strategy = HRRROverrideStrategy(registry=r, config=HRRROverrideConfig(bankroll_cents=100000))
    signals = await strategy.on_market_data(CID, market())
    assert len(signals) == 1
    signal = signals[0]
    target = get_target(CID)
    expected = 0.8 * target.normal_probability(50, 3.5) + 0.2 * 0.2
    assert signal.metadata["forecast_prob"] == pytest.approx(expected)
    assert signal.side.value == "no"
    assert signal.model_prob == pytest.approx(1 - expected)
    assert signal.domain == "weather"


def test_unknown_geometry_clears_existing_mm_fair_value():
    mm = create_weather_market_maker()
    mm.set_fair_value(CID, 80, 0.8)
    WeatherFairValueBridge().refresh_fair_value(mm, registry(0.9, 0.8), CID)
    assert CID not in mm._fair_values


def test_intervals_cannot_generate_monotonic_threshold_arbitrage():
    scanner = WeatherMarketScanner(MagicMock())
    rows = []
    for cid, bid, ask in [("B75.5", 10, 12), ("B77.5", 30, 32)]:
        m = dict(next(m for m in fixture() if m["ticker"].endswith(cid)), yes_bid=bid, yes_ask=ask)
        rows.append(scanner._parse_market(m))
    assert ThresholdArbScanner().scan(rows) == []


def test_unknown_geometry_cannot_generate_monotonic_threshold_arbitrage():
    from sibyl.domains.weather.market_scanner import WeatherScanResult

    rows = [
        WeatherScanResult(
            ticker=f"KXHIGHCHI-26JUN16-B{t}",
            title="",
            city="CHI",
            target_date="2026-06-16",
            threshold=t,
            contract_type="daily_high",
            yes_bid=p,
            yes_ask=p + 2,
        )
        for t, p in [(75.5, 10), (77.5, 30)]
    ]
    assert ThresholdArbScanner().scan(rows) == []


@pytest.mark.anyio
@pytest.mark.parametrize("strategy_class", ["cycle", "pair", "tail", "precip"])
async def test_independent_strategies_reject_unknown_geometry_before_model(strategy_class):
    from sibyl.domains.weather.cycle_sniper import CycleSniperStrategy
    from sibyl.domains.weather.pair_trader import CrossCityPairTrader
    from sibyl.domains.weather.precip_timing import PrecipTimingScanner
    from sibyl.domains.weather.tail_harvester import EnsembleTailHarvester

    r = registry(0.9, 0.9)
    cls = {
        "cycle": CycleSniperStrategy,
        "pair": CrossCityPairTrader,
        "tail": EnsembleTailHarvester,
        "precip": PrecipTimingScanner,
    }[strategy_class]
    assert await cls(registry=r).on_market_data(CID, market()) == []
    r.get_model_for_contract.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("strategy_class", ["pair", "tail"])
async def test_heuristic_without_interval_distribution_abstains(strategy_class):
    from sibyl.domains.weather.pair_trader import CrossCityPairTrader
    from sibyl.domains.weather.tail_harvester import EnsembleTailHarvester

    for m in fixture():
        register_market(m)
    r = registry(0.9, 0.9)
    cls = CrossCityPairTrader if strategy_class == "pair" else EnsembleTailHarvester
    assert await cls(registry=r).on_market_data(CID, market()) == []
    r.get_model_for_contract.assert_not_called()


def test_synthetic_quote_uses_interval_and_cannot_seed_unknown_geometry():
    from sibyl.execution.price_feed import WeatherPaperPriceFeed

    paper = MagicMock()
    forecasts = MagicMock()
    forecasts.get_forecast.return_value = SimpleNamespace(forecast_high_f=50)
    feed = WeatherPaperPriceFeed(paper, forecasts, registry(0.9, 0.9))
    feed.update_prices([CID])
    paper.set_price.assert_not_called()
    for m in fixture():
        register_market(m)
    feed.update_prices([CID])
    paper.set_price.assert_called_once_with(CID, 1)
