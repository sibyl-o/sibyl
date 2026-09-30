"""Tests for WeatherContractParser."""

from __future__ import annotations

import pytest

from sibyl.domains.weather.parser import WeatherContractParser


@pytest.fixture
def parser() -> WeatherContractParser:
    return WeatherContractParser()


class TestCanHandle:
    def test_daily_high(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("KXHIGH-26JAN15-CHI-T35")

    def test_daily_low(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("KXLOW-26JAN15-NYC-T20")

    def test_snowfall(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("KXSNOW-26JAN15-CHI-S6")

    def test_precipitation(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("KXRAIN-26JAN15-NYC-R0.5")

    def test_non_weather(self, parser: WeatherContractParser) -> None:
        assert not parser.can_handle("KXNFL-26-AFC-KC")
        assert not parser.can_handle("KXBTC-26JAN15-B60000")

    def test_case_insensitive(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("kxhigh-26jan15-chi-t35")

    def test_compact_form_high_threshold(self, parser: WeatherContractParser) -> None:
        """Compact form: city merged into prefix, 'T' direction."""
        assert parser.can_handle("KXHIGHNY-26MAY10-T79")

    def test_compact_form_high_below_decimal(self, parser: WeatherContractParser) -> None:
        """Compact form with 'B' direction + decimal threshold (live Kalshi shape)."""
        assert parser.can_handle("KXHIGHDEN-26MAY09-B73.5")

    def test_compact_form_low_threshold(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("KXLOWNY-26MAY10-T45")

    def test_compact_form_low_below_decimal(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("KXLOWDEN-26MAY09-B38.5")

    def test_can_handle_rejects_lookalike_with_no_parsable_shape(
        self, parser: WeatherContractParser
    ) -> None:
        """Regression: prior to 2026-05-10, ``can_handle`` matched anything
        starting with KXHIGH, including totally non-parseable garbage.
        The fallback to ``parse`` means it now refuses to claim what it
        can't actually parse — guards the registry from log-spam warnings
        like "Parser 'weather' claimed can_handle but parse returned None".
        """
        assert not parser.can_handle("KXHIGH-not-a-real-shape")
        assert not parser.can_handle("KXHIGHNY-not-a-real-shape")


class TestParseDailyHigh:
    def test_basic(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXHIGH-26JAN15-CHI-T35")
        assert meta is not None
        assert meta.domain == "weather"
        assert meta.contract_type == "daily_high"
        assert meta.extra["city"] == "CHI"
        assert meta.extra["threshold"] == 35
        assert meta.extra["target_date"] == "2026-01-15"

    def test_negative_threshold(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXHIGH-26JAN15-MSP-T-10")
        assert meta is not None
        assert meta.extra["threshold"] == -10

    def test_compact_form_high_T(self, parser: WeatherContractParser) -> None:
        """Compact form: KXHIGHNY-26MAY10-T79."""
        meta = parser.parse("KXHIGHNY-26MAY10-T79")
        assert meta is not None
        assert meta.domain == "weather"
        assert meta.contract_type == "daily_high"
        assert meta.extra["city"] == "NY"
        assert meta.extra["threshold"] == 79
        assert meta.extra["direction"] == "T"
        assert meta.extra["target_date"] == "2026-05-10"

    def test_compact_form_high_B_decimal(self, parser: WeatherContractParser) -> None:
        """Compact form with 'B' direction + decimal — the shape that
        flooded the paper-weather journal with parser failures."""
        meta = parser.parse("KXHIGHDEN-26MAY09-B73.5")
        assert meta is not None
        assert meta.extra["city"] == "DEN"
        assert meta.extra["threshold"] == 73.5
        assert meta.extra["direction"] == "B"
        # game_key embeds the direction so threshold-arb can pair T+B sides
        assert meta.extra["game_key"] == "2026-05-09-DEN-daily_high-B73.5"

    def test_compact_form_low_T(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXLOWNY-26MAY10-T45")
        assert meta is not None
        assert meta.contract_type == "daily_low"
        assert meta.extra["city"] == "NY"
        assert meta.extra["threshold"] == 45

    def test_compact_form_integer_threshold_preserved_as_int(
        self, parser: WeatherContractParser
    ) -> None:
        """A B-form with no decimal point should still type-coerce to int
        (matches legacy parse_temp semantics for downstream consumers)."""
        meta = parser.parse("KXHIGHNY-26MAY10-B72")
        assert meta is not None
        assert isinstance(meta.extra["threshold"], int)
        assert meta.extra["threshold"] == 72

    def test_summer_date(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXHIGH-26JUL04-PHX-T115")
        assert meta is not None
        assert meta.extra["target_date"] == "2026-07-04"
        assert meta.extra["threshold"] == 115

    def test_game_key(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXHIGH-26FEB28-DEN-T50")
        assert meta is not None
        assert "2026-02-28-DEN-daily_high-T50" == meta.extra["game_key"]


class TestParseDailyLow:
    def test_basic(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXLOW-26JAN15-NYC-T20")
        assert meta is not None
        assert meta.domain == "weather"
        assert meta.contract_type == "daily_low"
        assert meta.extra["city"] == "NYC"
        assert meta.extra["threshold"] == 20

    def test_negative_threshold(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXLOW-26DEC25-CHI-T-5")
        assert meta is not None
        assert meta.extra["threshold"] == -5


class TestParseSnowfall:
    def test_basic(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXSNOW-26JAN15-CHI-S6")
        assert meta is not None
        assert meta.domain == "weather"
        assert meta.contract_type == "snowfall"
        assert meta.extra["city"] == "CHI"
        assert meta.extra["threshold"] == 6.0

    def test_fractional(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXSNOW-26FEB01-BOS-S2.5")
        assert meta is not None
        assert meta.extra["threshold"] == 2.5


class TestParsePrecipitation:
    def test_basic(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXRAIN-26JAN15-NYC-R1")
        assert meta is not None
        assert meta.domain == "weather"
        assert meta.contract_type == "precipitation"
        assert meta.extra["city"] == "NYC"
        assert meta.extra["threshold"] == 1.0

    def test_fractional(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXRAIN-26FEB01-CHI-R0.25")
        assert meta is not None
        assert meta.extra["threshold"] == 0.25

    def test_game_key(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("KXRAIN-26MAR10-DEN-R0.5")
        assert meta is not None
        assert meta.extra["game_key"] == "2026-03-10-DEN-precipitation-R0.5"


class TestParseInvalid:
    def test_non_weather_returns_none(self, parser: WeatherContractParser) -> None:
        assert parser.parse("KXNFL-26-AFC-KC") is None

    def test_malformed_high(self, parser: WeatherContractParser) -> None:
        assert parser.parse("KXHIGH-BAD") is None

    def test_missing_threshold(self, parser: WeatherContractParser) -> None:
        assert parser.parse("KXHIGH-26JAN15-CHI") is None


class TestForecastExPrefix:
    """Test FX- prefix support for ForecastEx weather contracts."""

    def test_can_handle_fx_high(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("FX-KXHIGH-26JAN15-CHI-T35")

    def test_can_handle_fx_low(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("FX-KXLOW-26JAN15-NYC-T20")

    def test_can_handle_fx_snow(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("FX-KXSNOW-26JAN15-CHI-S6")

    def test_can_handle_fx_rain(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("FX-KXRAIN-26JAN15-NYC-R0.5")

    def test_can_handle_fx_wind(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("FX-KXWIND-26JAN15-CHI-W25")

    def test_can_handle_fx_case_insensitive(self, parser: WeatherContractParser) -> None:
        assert parser.can_handle("fx-kxhigh-26jan15-chi-t35")

    def test_parse_fx_high(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("FX-KXHIGH-26JAN15-CHI-T35")
        assert meta is not None
        assert meta.domain == "weather"
        assert meta.contract_type == "daily_high"
        assert meta.extra["city"] == "CHI"
        assert meta.extra["threshold"] == 35
        assert meta.raw_id == "FX-KXHIGH-26JAN15-CHI-T35"
        assert meta.extra["exchange"] == "forecastex"

    def test_parse_fx_snow(self, parser: WeatherContractParser) -> None:
        meta = parser.parse("FX-KXSNOW-26FEB01-BOS-S2.5")
        assert meta is not None
        assert meta.contract_type == "snowfall"
        assert meta.extra["threshold"] == 2.5
        assert meta.extra["exchange"] == "forecastex"

    def test_kalshi_no_exchange_tag(self, parser: WeatherContractParser) -> None:
        """Regular Kalshi tickers should NOT have exchange tag."""
        meta = parser.parse("KXHIGH-26JAN15-CHI-T35")
        assert meta is not None
        assert "exchange" not in meta.extra


class TestAllMonths:
    """Verify all 12 month abbreviations parse correctly."""

    @pytest.mark.parametrize(
        "month,expected",
        [
            ("JAN", 1),
            ("FEB", 2),
            ("MAR", 3),
            ("APR", 4),
            ("MAY", 5),
            ("JUN", 6),
            ("JUL", 7),
            ("AUG", 8),
            ("SEP", 9),
            ("OCT", 10),
            ("NOV", 11),
            ("DEC", 12),
        ],
    )
    def test_month_parsing(
        self,
        parser: WeatherContractParser,
        month: str,
        expected: int,
    ) -> None:
        meta = parser.parse(f"KXHIGH-26{month}15-NYC-T50")
        assert meta is not None
        assert meta.extra["target_date"] == f"2026-{expected:02d}-15"


class TestTargetDayEnd:
    """The END (UTC) of the day a weather ticker names: the anchor of the settler's waits
    and of VENUE_SETTLEMENT_BOUND, shared with scripts/check_r3.py (#2395)."""

    def test_the_target_day_ends_at_the_next_utc_midnight(self) -> None:
        from datetime import UTC, datetime

        from sibyl.domains.weather.parser import target_day_end

        assert target_day_end("KXHIGHDEN-25AUG16-B89.5") == datetime(2025, 8, 17, tzinfo=UTC)
        assert target_day_end("KXLOWDEN-26AUG14-B38.5") == datetime(2026, 8, 15, tzinfo=UTC)

    def test_a_ticker_naming_no_day_has_no_end_and_no_bound(self) -> None:
        from datetime import UTC, datetime

        from sibyl.domains.weather.parser import target_day_end
        from sibyl.reality.determination_store import past_venue_settlement_bound

        assert target_day_end("KXNHLGAME-26JUN30SEADAL-SEA") is None
        assert past_venue_settlement_bound(target_day_end("KXNHLGAME-26JUN30SEADAL-SEA"),
                                           datetime.now(UTC)) is None  # fmt: skip

    def test_a_ticker_meets_the_bound_at_the_exact_instant(self) -> None:
        from datetime import UTC, datetime, timedelta

        from sibyl.domains.weather.parser import target_day_end
        from sibyl.reality.determination_store import (
            VENUE_SETTLEMENT_BOUND,
            past_venue_settlement_bound,
        )

        ticker = "KXHIGHDEN-25AUG16-B89.5"
        edge = datetime(2025, 8, 17, tzinfo=UTC) + VENUE_SETTLEMENT_BOUND
        tick = timedelta(microseconds=1)
        assert past_venue_settlement_bound(target_day_end(ticker), edge) is False
        assert past_venue_settlement_bound(target_day_end(ticker), edge + tick) is True
