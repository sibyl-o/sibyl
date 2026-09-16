"""Offline reproductions for the weather market-meaning audit.

Run with PYTHONPATH=src and the existing project Python interpreter. Only the
observation/API boundary is replaced; model, parser, settler, strategy and
threshold-arbitrage implementations are real. No artifact, ledger or service
is changed. Expected market meaning comes from the official rule linked in
the adjacent audit, not from the parser under investigation.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from sibyl.cli.factory import _make_weather_settler
from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id
from sibyl.domains.weather.data.nws_fetcher import CITY_STATIONS, NWSFetcher, ObservationData
from sibyl.domains.weather.hrrr_override import HRRROverrideConfig, HRRROverrideStrategy
from sibyl.domains.weather.market_scanner import WeatherScanResult
from sibyl.domains.weather.model import WeatherPredictionModel
from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.domains.weather.threshold_arb import ThresholdArbScanner
from sibyl.markets.base import MarketData

CONTRACT = "KXHIGHCHI-26JUN16-B75.5"


async def _observation(self, city, target_date):
    return ObservationData(
        city=city,
        target_date=target_date,
        observed_high_f=50.0,
        observed_low_f=40.0,
        precipitation_in=0.0,
        snowfall_in=0.0,
    )


async def _hrrr_after_model_abstention() -> int:
    """Demonstrate why a zero-confidence model stub is not a complete guard."""
    parser = WeatherContractParser()
    model = SimpleNamespace(
        predict_full=lambda *args, **kwargs: {
            "probability": 0.5,
            "confidence": 0.0,
            "reason": "missing_authoritative_geometry",
        }
    )
    plugin = SimpleNamespace(
        get_prediction_context=lambda _: {
            "forecast_high_f": 60.0,
            "hrrr": SimpleNamespace(forecast_high_f=90.0),
        }
    )
    registry = SimpleNamespace(
        parse_contract=parser.parse,
        get_model_for_contract=lambda _: model,
        get_plugin_by_name=lambda _: plugin,
    )
    strategy = HRRROverrideStrategy(
        config=HRRROverrideConfig(bankroll_cents=100_000), registry=registry
    )
    market = MarketData(
        contract_id=CONTRACT,
        last_price_cents=50,
        yes_bid_cents=48,
        yes_ask_cents=52,
        volume_24h=0,
        open_interest=0,
    )
    return len(await strategy.on_market_data(CONTRACT, market))


def main() -> None:
    metadata = WeatherContractParser().parse(CONTRACT)
    assert metadata is not None
    prediction = WeatherPredictionModel().predict_full(CONTRACT, metadata, forecast_high_f=50.0)
    with patch.object(NWSFetcher, "fetch_observation", _observation):
        settlements = _make_weather_settler(now_fn=lambda: datetime(2026, 6, 18, 12, tzinfo=UTC))(
            {CONTRACT}
        )

    interval_quotes = [
        WeatherScanResult(
            ticker=f"KXHIGHCHI-26JUN16-B{threshold}",
            title=title,
            city="CHI",
            target_date="2026-06-16",
            threshold=threshold,
            contract_type="daily_high",
            yes_bid=bid,
            yes_ask=bid + 2,
        )
        for threshold, title, bid in [(75.5, "75 to 76", 10), (77.5, "77 to 78", 30)]
    ]
    false_arbs = ThresholdArbScanner().scan(interval_quotes)
    print(
        json.dumps(
            {
                "contract_id": CONTRACT,
                "official_rule": "Reported Chicago Midway daily high is 75 to 76 degrees F",
                "source": "https://kalshi.com/markets/KXHIGHCHI",
                "parser_direction": metadata.extra["direction"],
                "prediction_at_50f": prediction["probability"],
                "settlements_at_50f": settlements,
                "required_yes_at_50f": False,
                "configured_chicago_station": CITY_STATIONS["CHI"],
                "event_risk_group_depends_on_structural_parser": scalar_bracket_event_id(CONTRACT),
                "false_cumulative_arbitrage_opportunities": len(false_arbs),
                "hrrr_signals_after_zero_confidence_model_stub": asyncio.run(
                    _hrrr_after_model_abstention()
                ),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
