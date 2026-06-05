"""Compact Kalshi city codes must normalize to OpenMeteo CITY_COORDS keys."""

from __future__ import annotations

from sibyl.domains.weather.city_codes import normalize_city
from sibyl.domains.weather.data.openmeteo_fetcher import CITY_COORDS


def test_canonical_codes_pass_through():
    for code in CITY_COORDS:
        assert normalize_city(code) == code


def test_compact_codes_map_into_city_coords():
    # Compact Kalshi forms (KXHIGHNY -> "NY", KXHIGHCH -> "CH")
    assert normalize_city("NY") == "NYC"
    assert normalize_city("CH") == "CHI"
    assert normalize_city("LA") == "LAX"
    # case-insensitive
    assert normalize_city("ny") == "NYC"


def test_every_known_compact_code_resolves():
    from sibyl.domains.weather.city_codes import _COMPACT_TO_COORDS

    for code, canon in _COMPACT_TO_COORDS.items():
        assert canon in CITY_COORDS, f"{code}->{canon} not a CITY_COORDS key"


def test_unknown_city_returns_none():
    assert normalize_city("ZZ") is None


def test_none_and_empty_return_none():
    assert normalize_city(None) is None
    assert normalize_city("") is None
