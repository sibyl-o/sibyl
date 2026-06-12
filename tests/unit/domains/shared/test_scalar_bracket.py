"""Tests for the shared scalar-bracket classifier (crypto + weather)."""

from __future__ import annotations

import pytest

from sibyl.domains.shared.scalar_bracket import (
    is_scalar_bracket,
    scalar_bracket_event_id,
)


class TestIsScalarBracket:
    @pytest.mark.parametrize(
        "contract_id",
        [
            # crypto price-event legs (mutually-exclusive partition)
            "KXBTC-26JUN0508-B62050",
            "KXBTC-26JUN0508-T54200",
            "KXETH-26JUN0511-B1600",
            "KXBTCD-26JUN05-B62050",
            # weather threshold ladders (cumulative, same-print)
            "KXHIGHNY-26JUN12-T75",
            "KXHIGHDEN-26MAY09-B72.5",
            "KXLOWNY-26JUN12-T45",
            "KXHIGH-26JAN15-CHI-T35",  # legacy city-as-segment form
            "KXSNOW-26JAN15-CHI-S6",
            "KXRAIN-26JAN15-CHI-R1",
            "KXWIND-26JAN15-CHI-W25",
            "FX-KXHIGHNY-26JUN12-T75",  # ForecastEx-routed weather
        ],
    )
    def test_scalar_bracket_contracts(self, contract_id):
        assert is_scalar_bracket(contract_id)
        assert scalar_bracket_event_id(contract_id) is not None

    @pytest.mark.parametrize(
        "contract_id",
        [
            "KXGDP-26Q1",  # economics multi-period (independent events)
            "KXGDPY-26",
            "AAPL",  # equities
            "NVDA",
            "KXNHLGAME-26MAY01BUFBOS-BUF",  # sports binary 2-sided
            "KXNFLGAME-26SEP08KCBAL-KC",
            "ESM26",  # futures
            "MESM26",
            "",  # empty / malformed
        ],
    )
    def test_non_scalar_bracket_contracts(self, contract_id):
        assert not is_scalar_bracket(contract_id)
        assert scalar_bracket_event_id(contract_id) is None


class TestScalarBracketEventId:
    def test_crypto_legs_share_one_event(self):
        assert (
            scalar_bracket_event_id("KXBTC-26JUN0508-B62050")
            == scalar_bracket_event_id("KXBTC-26JUN0508-T54200")
            == "KXBTC-26JUN0508"
        )

    def test_weather_legs_share_one_event(self):
        # Weather keys are built from the parser's clean (type, date, city)
        # fields, not the raw ticker (see WS1 below).
        assert (
            scalar_bracket_event_id("KXHIGHNY-26JUN12-T75")
            == scalar_bracket_event_id("KXHIGHNY-26JUN12-T80")
            == "WX:DAILY_HIGH:2026-06-12:NY"
        )

    def test_distinct_city_date_metric_are_separate_events(self):
        keys = {
            scalar_bracket_event_id("KXHIGHNY-26JUN12-T75"),
            scalar_bracket_event_id("KXHIGHCHI-26JUN12-T75"),  # different city
            scalar_bracket_event_id("KXHIGHNY-26JUN13-T75"),  # different date
            scalar_bracket_event_id("KXLOWNY-26JUN12-T45"),  # different metric
        }
        assert len(keys) == 4  # none collapse into another

    def test_legacy_form_retains_city_in_key(self):
        assert scalar_bracket_event_id("KXHIGH-26JAN15-CHI-T35") == "WX:DAILY_HIGH:2026-01-15:CHI"

    def test_negative_temperature_legs_share_one_event(self):
        """WS1: sub-zero strikes (…-T-5) must NOT split the event.

        The leading minus of a negative strike would fool a trailing-segment
        strip, so the weather key is built from parser fields instead. Routine
        for winter daily-lows in cold cities (CHI/NYC/DEN/BOS).
        """
        keys = {
            scalar_bracket_event_id(f"KXLOWCHI-26JAN15-T{t}") for t in ("-10", "-5", "0", "5", "10")
        }
        assert keys == {"WX:DAILY_LOW:2026-01-15:CHI"}

    def test_forecastex_and_kalshi_weather_share_one_event(self):
        """CT2: FX- (ForecastEx) and bare Kalshi route the SAME print → one unit."""
        assert scalar_bracket_event_id("FX-KXHIGHNY-26JUN12-T75") == scalar_bracket_event_id(
            "KXHIGHNY-26JUN12-T75"
        )

    def test_crypto_event_key_is_uppercased(self):
        # can_handle is case-insensitive, but the grouping key is normalized so a
        # case-mismatched held leg cannot split the partition and bypass the cap.
        assert scalar_bracket_event_id("kxbtc-26jun0508-b62050") == "KXBTC-26JUN0508"

    def test_non_string_input_is_safe(self):
        assert is_scalar_bracket(None) is False
        assert is_scalar_bracket(123) is False
        assert scalar_bracket_event_id(None) is None
