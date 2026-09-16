"""Venue target meanings, independent of ticker suffix conventions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.domains.weather.contract_geometry import (
    WeatherTarget,
    clear_targets,
    get_target,
    register_market,
)

FIXTURE = Path(__file__).parents[3] / "fixtures/weather/kalshi_chicago_20260616.json"


@pytest.fixture
def markets():
    clear_targets()
    yield json.loads(FIXTURE.read_text())["markets"]
    clear_targets()


def test_actual_venue_interval_is_not_a_below_threshold(markets):
    market = next(m for m in markets if m["ticker"].endswith("B75.5"))
    target = WeatherTarget.from_market(market)
    assert target.station == "KMDW"
    assert target.product == "nws_daily_climate"
    assert [target.contains(v) for v in [50, 74, 75, 76, 77]] == [False, False, True, True, False]
    assert target.cutpoints == (74.5, 76.5)
    assert target.normal_probability(50, 3.5) < 1e-10
    assert target.normal_probability(75.5, 1) == pytest.approx(0.682689492)


def test_actual_venue_t_suffix_does_not_determine_tail(markets):
    lower = WeatherTarget.from_market(next(m for m in markets if m["ticker"].endswith("T71")))
    upper = WeatherTarget.from_market(next(m for m in markets if m["ticker"].endswith("T78")))
    assert lower.strike_type == "less"
    assert [lower.contains(v) for v in [70, 71]] == [True, False]
    assert [upper.contains(v) for v in [78, 79]] == [False, True]
    assert lower.cutpoints == (None, 70.5)
    assert upper.cutpoints == (78.5, None)


def test_full_partition_has_exactly_one_yes_and_probability_mass_one(markets):
    targets = [WeatherTarget.from_market(m) for m in markets]
    for temp in range(-20, 121):
        assert sum(t.contains(temp) for t in targets) == 1
    for mean in (50, 70, 75.5, 79, 110):
        assert sum(t.normal_probability(mean, 3.5) for t in targets) == pytest.approx(1)


@pytest.mark.parametrize(
    "field,value",
    [
        ("floor_strike", 74),
        ("floor_strike", float("nan")),
        ("strike_type", "greater"),
        ("rules_primary", ""),
        ("event_ticker", "KXHIGHCHI-26JUN17"),
    ],
)
def test_missing_or_conflicting_venue_fields_refuse(markets, field, value):
    market = dict(next(m for m in markets if m["ticker"].endswith("B75.5")))
    market[field] = value
    with pytest.raises(ValueError):
        WeatherTarget.from_market(market)


@pytest.mark.parametrize(
    "old,new",
    [
        ("Chicago Midway, IL", "Chicago O Hare, IL"),
        ("June 16, 2026", "June 17, 2026"),
        ("Climatological Report (Daily)", "METAR observations"),
    ],
)
def test_station_date_and_product_must_match_verified_basis(markets, old, new):
    market = dict(markets[0])
    market["rules_primary"] = market["rules_primary"].replace(old, new)
    with pytest.raises(ValueError):
        WeatherTarget.from_market(market)


def test_snapshot_roundtrip_is_immutable_and_registry_refuses_rule_change(markets):
    market = markets[0]
    first = register_market(market)
    assert first is not None
    assert WeatherTarget.from_snapshot(first.to_dict()) == first
    assert register_market(dict(market)) == first
    changed = dict(market, rules_secondary="Updated rounding terms")
    assert register_market(changed) is None
    assert get_target(market["ticker"]) is None
    assert first.station == "KMDW"


def test_unknown_geometry_keeps_structural_parse_and_risk_group(markets):
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id
    from sibyl.domains.weather.parser import WeatherContractParser

    cid = "KXHIGHCHI-26JUN16-B75.5"
    meta = WeatherContractParser().parse(cid)
    assert meta is not None
    assert meta.extra["geometry_status"] == "unverified"
    assert scalar_bracket_event_id(cid) == "WX:DAILY_HIGH:2026-06-16:CHI"
    register_market(next(m for m in markets if m["ticker"] == cid))
    verified = WeatherContractParser().parse(cid)
    assert verified.extra["weather_target"]["station"] == "KMDW"


def test_current_rules_keep_weather_company_separate_from_historical_nws(markets):
    fixture = json.loads((FIXTURE.parent / "kalshi_current_20260916.json").read_text())
    expected = ["KMDW", "KNYC", "KLAX", "KMIA", "KDEN"]
    for series, station in zip(fixture["series"], expected, strict=True):
        targets = [WeatherTarget.from_market(m) for m in series["markets"]]
        assert all(t.product == "weather_company_daily" and t.station == station for t in targets)
        assert all(t.contains(75) in (True, False) for t in targets)
    historical = WeatherTarget.from_market(markets[0])
    current = WeatherTarget.from_market(fixture["series"][0]["markets"][0])
    assert historical.product != current.product
    assert historical.measurement_cohort != current.measurement_cohort


def test_short_city_target_keeps_structural_risk_identity(markets):
    from sibyl.domains.shared.scalar_bracket import scalar_bracket_event_id

    fixture = json.loads((FIXTURE.parent / "kalshi_current_20260916.json").read_text())
    market = fixture["series"][1]["markets"][0]
    before = scalar_bracket_event_id(market["ticker"])
    assert before.endswith(":NY")
    target = register_market(market)
    assert target.city == "NYC"
    assert scalar_bracket_event_id(market["ticker"]) == before
