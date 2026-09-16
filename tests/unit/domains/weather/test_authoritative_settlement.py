"""Money truth and scalar scoring truth have distinct evidence requirements."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.domains.weather.contract_geometry import WeatherTarget
from sibyl.domains.weather.settlement import resolve_markets


@pytest.fixture
def market():
    return next(
        m
        for m in json.loads(
            (
                Path(__file__).parents[3] / "fixtures/weather/kalshi_chicago_20260616.json"
            ).read_text()
        )["markets"]
        if m["ticker"].endswith("B75.5")
    )


def test_actual_market_77_settles_interval_no_with_source(market):
    resolved = resolve_markets({market["ticker"]}, lambda _: {market["ticker"]: market})
    assert resolved.items == [(market["ticker"], False, 77.0)]
    proof = resolved.provenance[market["ticker"]]
    assert proof["weather_target"]["station"] == "KMDW"
    assert proof["realized_source"]["product"] == "nws_daily_climate"
    assert proof["realized_source"]["target_id"] == WeatherTarget.from_market(market).target_id
    assert proof["realized_source"]["kind"] == "kalshi_final_expiration_value"


@pytest.mark.parametrize("bad", ["", None, "NaN", "77.2", "75.00"])
def test_authoritative_binary_can_settle_without_verified_scalar(market, bad):
    m = dict(market, expiration_value=bad)
    resolved = resolve_markets({m["ticker"]}, lambda _: {m["ticker"]: m})
    assert resolved.items == [(m["ticker"], False, None)]
    assert resolved.provenance[m["ticker"]]["realized_source"] is None


def test_unknown_product_can_resolve_binary_but_never_scalar(market):
    m = dict(market, rules_primary="Unknown future product")
    resolved = resolve_markets({m["ticker"]}, lambda _: {m["ticker"]: m})
    assert resolved.items == [(m["ticker"], False, None)]
    assert resolved.provenance[m["ticker"]]["weather_target"] is None


@pytest.mark.parametrize("changed", [{"result": ""}, {"status": "open"}, {"result": "scalar"}])
def test_pending_result_never_invents_binary_truth(market, changed):
    m = {**market, **changed}
    resolved = resolve_markets({m["ticker"]}, lambda _: {m["ticker"]: m})
    assert resolved.items == []
    assert resolved.pending == {m["ticker"]}


def test_fetch_outage_remains_retryable(market):
    def outage(_):
        raise OSError("unavailable")

    resolved = resolve_markets({market["ticker"]}, outage)
    assert resolved.items == []
    assert resolved.pending == {market["ticker"]}


def test_factory_compact_path_never_uses_metar_extrema(market, monkeypatch):
    from sibyl.cli.factory import _make_weather_settler
    from sibyl.domains.weather.data.nws_fetcher import NWSFetcher

    def forbidden(*a, **k):
        raise AssertionError("METAR is not the final contract product")

    monkeypatch.setattr(NWSFetcher, "fetch_observation", forbidden)
    settle = _make_weather_settler(
        now_fn=lambda: datetime(2026, 6, 17, 18, tzinfo=UTC),
        market_fetcher=lambda _: {market["ticker"]: market},
    )
    batch = settle({market["ticker"]})
    assert batch == [(market["ticker"], False, 77.0)]
    assert batch.provenance[market["ticker"]]["weather_target"]["station"] == "KMDW"
