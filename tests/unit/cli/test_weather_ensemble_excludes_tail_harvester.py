"""The weather-ensemble book does not run tail_harvester (2026-10-01 letter-parse audit).

``EnsembleTailHarvester`` reads ``registry.parse_contract`` -- the ticker-LETTER parse
(``geometry_source == "ticker_heuristic"``) -- and prices every daily_high leg as an
exceedance tail at the letter's threshold. The venue's geometry says otherwise: a ``B`` leg
is a 1F-wide ``between`` cell, so a cheap cell reads as a 10-25% tail and is bought YES. The
legs below are real TRAIN legs of KXHIGHAUS-26JUL01, with the venue's own fields:

    B93.5  between  floor 93, cap 94
    T93    less     cap 93   ("less than 93")

The standalone strategy is refused too (fail closed; the follow-up is #2466). The class and
its own tests stay.

The CONTROLS pass on the code before the fix and after it: the same fixture still makes the
harvester CLASS fire (so a quiet book is the wiring, not a dead fixture), and the book's other
four children are untouched. Their individual outputs do not change; the AGGREGATE does: the
book now votes over 4, so a lone child's signal carries agreement 1/4 (it was 1/5).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sibyl.domains.weather.parser import WeatherContractParser
from sibyl.markets.base import MarketData, Side
from sibyl.trading.signal import Signal

pytestmark = pytest.mark.anyio

OTHER_CHILDREN = ["cycle_sniper", "hrrr_override", "pair_trader", "precip_timing"]


class _Registry:
    """The two calls the harvester makes, answered the way production answers them."""

    def __init__(self, ensemble: SimpleNamespace) -> None:
        self._parser = WeatherContractParser()
        self._plugin = SimpleNamespace(get_prediction_context=lambda _meta: {"ensemble": ensemble})

    def parse_contract(self, contract_id: str, *, require_healthy: bool = False):
        return self._parser.parse(contract_id)  # the letter parse, as DomainRegistry does

    def get_plugin_by_name(self, name: str):
        return self._plugin if name == "weather" else None


def _ensemble(p10: float, p25: float, p75: float, p90: float) -> SimpleNamespace:
    return SimpleNamespace(
        temp_high_p10=p10,
        temp_high_p25=p25,
        temp_high_p75=p75,
        temp_high_p90=p90,
        temp_high_skew=0.0,
    )


def _md(contract_id: str, ask: int = 10) -> MarketData:
    return MarketData(
        contract_id=contract_id,
        last_price_cents=ask,
        yes_bid_cents=ask - 2,
        yes_ask_cents=ask,
        volume_24h=1000,
        open_interest=1000,
    )


# (ticker, ensemble, the harvester's tail): each fires the harvester at a 10c ask.
CASES = [
    # B93.5 (between 93-94) above p75: read as a right tail, P(high > 93.5) ~ 0.22.
    ("KXHIGHAUS-26JUL01-B93.5", _ensemble(80.0, 84.0, 92.0, 100.0), "right"),
    # B93.5 below p25: read as a left tail, ~0.24, for a 1F cell.
    ("KXHIGHAUS-26JUL01-B93.5", _ensemble(88.0, 94.0, 100.0, 108.0), "left"),
    # T93 (less than 93) below p25: the left tail, always signalled YES (tail_harvester.py:253).
    ("KXHIGHAUS-26JUL01-T93", _ensemble(88.0, 94.0, 100.0, 108.0), "left"),
]


def _build(name: str, ensemble: SimpleNamespace):
    from sibyl.cli.factory import create_strategy
    from sibyl.config.schema import SibylConfig

    return create_strategy(name, SibylConfig(), registry=_Registry(ensemble))


@pytest.mark.parametrize(("ticker", "ensemble", "tail"), CASES)
async def test_the_book_emits_no_tail_harvester_signal(ticker, ensemble, tail) -> None:
    book = _build("weather_ensemble", ensemble)
    signals = await book.on_market_data(ticker, _md(ticker))
    contributors = [s for sig in signals for s in sig.metadata.get("contributing_strategies", [])]
    assert "tail_harvester" not in contributors, (ticker, tail, signals)


def test_the_book_is_built_without_tail_harvester() -> None:
    book = _build("weather_ensemble", _ensemble(80.0, 84.0, 92.0, 100.0))
    assert [s.name for s in book.strategies] == OTHER_CHILDREN


def test_the_standalone_strategy_is_refused() -> None:
    with pytest.raises(ValueError, match="#2466") as err:
        _build("tail_harvester", _ensemble(80.0, 84.0, 92.0, 100.0))
    assert "strike_type" in str(err.value)


async def test_the_book_votes_over_four_children() -> None:
    """One child signals and the other children stay silent: the aggregate's agreement is
    1/4 and its confidence is the child's x 1/4 (signal_ensemble._combine_signals)."""
    ticker = "KXHIGHAUS-26JUL01-B93.5"
    book = _build("weather_ensemble", _ensemble(80.0, 84.0, 92.0, 100.0))
    lone = Signal(
        contract_id=ticker,
        side=Side.YES,
        quantity=10,
        price_cents=40,
        edge_cents=8,
        model_prob=0.48,
        confidence=0.8,
        strategy="cycle_sniper",
        domain="weather",
    )

    async def speaks(*_args, **_kwargs):
        return [lone]

    async def silent(*_args, **_kwargs):
        return []

    for child in book.strategies:
        child.on_market_data = speaks if child.name == "cycle_sniper" else silent

    signals = await book.on_market_data(ticker, _md(ticker))
    assert len(signals) == 1
    assert signals[0].metadata["vote_agreement"] == pytest.approx(0.25)
    assert signals[0].confidence == pytest.approx(0.8 * 0.25)
    assert signals[0].metadata["contributing_strategies"] == ["cycle_sniper"]


# ---------------------------------------------------------------- controls (pass before AND after)


@pytest.mark.parametrize(("ticker", "ensemble", "tail"), CASES)
async def test_control_the_fixture_fires_the_harvester_class(ticker, ensemble, tail) -> None:
    from sibyl.domains.weather.tail_harvester import EnsembleTailHarvester, TailHarvesterConfig

    harvester = EnsembleTailHarvester(config=TailHarvesterConfig(), registry=_Registry(ensemble))
    signals = await harvester.on_market_data(ticker, _md(ticker))
    assert len(signals) == 1
    assert signals[0].side == Side.YES
    assert signals[0].metadata["tail_type"] == tail


def test_control_the_other_children_are_unchanged() -> None:
    from sibyl.domains.weather.cycle_sniper import CycleSniperConfig, CycleSniperStrategy
    from sibyl.domains.weather.hrrr_override import HRRROverrideConfig, HRRROverrideStrategy
    from sibyl.domains.weather.pair_trader import CrossCityPairConfig, CrossCityPairTrader
    from sibyl.domains.weather.precip_timing import PrecipTimingConfig, PrecipTimingScanner

    book = _build("weather_ensemble", _ensemble(80.0, 84.0, 92.0, 100.0))
    others = [s for s in book.strategies if s.name != "tail_harvester"]
    expected = [
        (CycleSniperStrategy, CycleSniperConfig()),
        (HRRROverrideStrategy, HRRROverrideConfig()),
        (CrossCityPairTrader, CrossCityPairConfig()),
        (PrecipTimingScanner, PrecipTimingConfig()),
    ]
    assert [s.name for s in others] == OTHER_CHILDREN
    assert [type(s) for s in others] == [cls for cls, _ in expected]
    assert [s.config for s in others] == [cfg for _, cfg in expected]
