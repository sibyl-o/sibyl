"""Tests for the shared scalar-bracket classifier (crypto + weather + economics)."""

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
            # economics same-release strike ladders (866-FU-3)
            "KXCPI-26JUL-T0.3",
            "KXGDP-26JUL30-T1.5",  # release-date-keyed form (#1380)
            "KXGDP-26Q1",  # legacy quarter-keyed form — a release event too
            "KXPAYROLLS-26JUL-T30000",
            "KXRATECUTCOUNT-26DEC31-T3",
            "KXFEDDECISION-26JUL-C25",  # FOMC partition leg
            "KXPCE-26JUL-T2.5",
            "KXLCPIMAXYOY-27-P3",
        ],
    )
    def test_scalar_bracket_contracts(self, contract_id):
        assert is_scalar_bracket(contract_id)
        assert scalar_bracket_event_id(contract_id) is not None

    @pytest.mark.parametrize(
        "contract_id",
        [
            "KXGDPY-26",  # KXGDP-prefixed but unparseable → fail open, no key
            "FX-KXHIGHNY-26JUN12-T75",  # unsupported venue alias
            "FORECASTEX-KXHIGHNY-26JUN12-T75",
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

    def test_unsupported_forecastex_alias_cannot_claim_kalshi_event(self):
        """Native ForecastEx source/product identity is not a Kalshi alias."""
        assert scalar_bracket_event_id("FX-KXHIGHNY-26JUN12-T75") is None
        assert scalar_bracket_event_id("KXHIGHNY-26JUN12-T75") == "WX:DAILY_HIGH:2026-06-12:NY"

    def test_crypto_event_key_is_uppercased(self):
        # can_handle is case-insensitive, but the grouping key is normalized so a
        # case-mismatched held leg cannot split the partition and bypass the cap.
        assert scalar_bracket_event_id("kxbtc-26jun0508-b62050") == "KXBTC-26JUN0508"

    def test_non_string_input_is_safe(self):
        assert is_scalar_bracket(None) is False
        assert is_scalar_bracket(123) is False
        assert scalar_bracket_event_id(None) is None


class TestEconomicsEventId:
    """866-FU-3: same-release economics strike ladders group into ONE event key.

    An economics release (a CPI print, a GDP estimate, an FOMC announcement)
    lists many strikes of ONE underlying print — the identical correlated-leg
    trap as crypto/weather. Distinct *periods* (releases) stay separate keys,
    unlike crypto/weather economics mixes both shapes.
    """

    def test_cpi_same_release_strikes_share_one_event(self):
        assert (
            scalar_bracket_event_id("KXCPI-26JUL-T0.1")
            == scalar_bracket_event_id("KXCPI-26JUL-T0.2")
            == scalar_bracket_event_id("KXCPI-26JUL-B0.3")
            == "ECON:CPI:2026-07"
        )

    def test_cpi_different_months_are_separate_events(self):
        assert scalar_bracket_event_id("KXCPI-26JUL-T0.1") != scalar_bracket_event_id(
            "KXCPI-26AUG-T0.1"
        )

    def test_gdp_release_form_strikes_share_one_event(self):
        """The current release-date-keyed form (#1380): one BEA release = one key."""
        assert (
            scalar_bracket_event_id("KXGDP-26JUL30-T1.0")
            == scalar_bracket_event_id("KXGDP-26JUL30-T1.5")
            == scalar_bracket_event_id("KXGDP-26JUL30-T2.5")
            == "ECON:GDP:2026Q2"
        )

    def test_gdp_different_releases_are_separate_events(self):
        """KXGDP-26JUL30 (Q2 advance) vs KXGDP-26OCT29 (Q3) must NOT collapse."""
        assert scalar_bracket_event_id("KXGDP-26JUL30-T1.5") != scalar_bracket_event_id(
            "KXGDP-26OCT29-T1.5"
        )

    def test_gdp_legacy_and_release_forms_share_one_event(self):
        """Form-migration unification: legacy ``KXGDP-26Q2`` legs already in the
        paper book (configs/paper_economics.toml) and the new release-date-keyed
        ``KXGDP-26JUL30`` legs settle off the SAME quarter's print → one unit."""
        assert scalar_bracket_event_id("KXGDP-26Q2-T2.0") == scalar_bracket_event_id(
            "KXGDP-26JUL30-T2.0"
        )

    def test_legacy_gdp_quarters_are_separate_events(self):
        keys = {scalar_bracket_event_id(f"KXGDP-26Q{q}") for q in (1, 2, 3, 4)}
        assert len(keys) == 4  # independent releases never collapse

    def test_fed_decision_partition_groups_per_meeting(self):
        """H0/H25/H26/C25/C26 are a mutually-exclusive partition of ONE
        FOMC announcement → one key per (year, month) meeting."""
        keys = {
            scalar_bracket_event_id(f"KXFEDDECISION-26JUL-{leg}")
            for leg in ("H0", "H25", "H26", "C25", "C26")
        }
        assert keys == {"ECON:FED_DECISION:2026-07"}

    def test_fed_decision_different_meetings_are_separate_events(self):
        assert scalar_bracket_event_id("KXFEDDECISION-26JUL-H0") != scalar_bracket_event_id(
            "KXFEDDECISION-26SEP-H0"
        )

    def test_fed_decision_and_fed_combo_are_separate_series(self):
        """Deliberate scope: the two Fed series are NOT merged (per-series keys),
        even though they settle off the same announcement."""
        assert scalar_bracket_event_id("KXFEDDECISION-26MAR-H0") != scalar_bracket_event_id(
            "KXFEDCOMBO-26MAR-0-T0"
        )

    def test_ratecut_ladder_groups_per_deadline(self):
        assert (
            scalar_bracket_event_id("KXRATECUTCOUNT-26DEC31-T2")
            == scalar_bracket_event_id("KXRATECUTCOUNT-26DEC31-T3")
            == "ECON:RATE_CUTS:2026-12-31"
        )

    def test_payrolls_ladder_groups_per_month(self):
        assert (
            scalar_bracket_event_id("KXPAYROLLS-26JUL-T30000")
            == scalar_bracket_event_id("KXPAYROLLS-26JUL-T100000")
            == "ECON:PAYROLLS:2026-07"
        )

    def test_cpi_max_yoy_ladder_groups_per_year(self):
        assert (
            scalar_bracket_event_id("KXLCPIMAXYOY-27-P3")
            == scalar_bracket_event_id("KXLCPIMAXYOY-27-P3.5")
            == "ECON:CPI_MAX_YOY:2027"
        )

    def test_indicator_families_never_pool(self):
        """Same period, different series → different prints → different keys."""
        keys = {
            scalar_bracket_event_id("KXCPI-26JUL-T0.1"),
            scalar_bracket_event_id("KXPCE-26JUL-T2.5"),
            scalar_bracket_event_id("KXUNEMPLOYMENT-26JUL-T4.0"),
            scalar_bracket_event_id("KXRETAIL-26JUL-T0.5"),
            scalar_bracket_event_id("KXPAYROLLS-26JUL-T30000"),
        }
        assert len(keys) == 5

    def test_economics_key_is_case_insensitive(self):
        assert scalar_bracket_event_id("kxcpi-26jul-t0.1") == "ECON:CPI:2026-07"

    def test_unparseable_economics_ticker_fails_open(self):
        """An economics-prefixed id the parser can't period-key gets NO event id
        (uncapped, as before) rather than a guessed bucket."""
        assert scalar_bracket_event_id("KXGDPY-26") is None
        assert scalar_bracket_event_id("KXCPI-GARBAGE") is None

    def test_known_economics_but_unkeyable_warns_loudly(self, caplog):
        """A ticker the parser CLAIMS (can_handle True) but can't period-key
        must WARN — the cap silently switching off for a live economics form
        (e.g. a changed Kalshi ticker) should never be invisible."""
        import logging

        import sibyl.domains.shared.scalar_bracket as sb

        sb._uncappable_warned.clear()  # reset the per-process rate-limit set
        # KXCPI-GARBAGE: can_handle True (KXCPI prefix), but no parseable period.
        with caplog.at_level(logging.WARNING):
            assert scalar_bracket_event_id("KXCPI-GARBAGE") is None
        assert any(
            "leg-cap OFF for economics" in r.message and "KXCPI-GARBAGE" in r.message
            for r in caplog.records
        )
        # Rate-limited: a second call for the SAME ticker does not re-warn.
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert scalar_bracket_event_id("KXCPI-GARBAGE") is None
        assert not any("leg-cap OFF" in r.message for r in caplog.records)

    def test_non_economics_ticker_is_silent(self, caplog):
        """A ticker the parser does NOT claim (not economics) must NOT warn —
        that's just a non-economics contract, not a cap hole."""
        import logging

        import sibyl.domains.shared.scalar_bracket as sb

        sb._uncappable_warned.clear()
        with caplog.at_level(logging.WARNING):
            assert scalar_bracket_event_id("AAPL") is None
        assert not any("leg-cap OFF" in r.message for r in caplog.records)
