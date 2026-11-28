"""Tests for economics contract parser."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from sibyl.domains.economics.parser import EconomicsContractParser


@pytest.fixture
def parser():
    return EconomicsContractParser()


class TestCanHandle:
    def test_cpi_contract(self, parser):
        assert parser.can_handle("KXCPI-26FEB")

    def test_gdp_contract(self, parser):
        assert parser.can_handle("KXGDP-26Q1")

    def test_ratecut_contract(self, parser):
        assert parser.can_handle("KXRATECUTCOUNT-26DEC31")

    def test_payrolls_contract(self, parser):
        assert parser.can_handle("KXPAYROLLS-26FEB")

    def test_crypto_rejected(self, parser):
        assert not parser.can_handle("KXBTC-260215-T95000")

    def test_nfl_rejected(self, parser):
        assert not parser.can_handle("KXNFL-GAME-123")

    def test_case_insensitive(self, parser):
        assert parser.can_handle("kxcpi-26feb")

    def test_empty_string(self, parser):
        assert not parser.can_handle("")


class TestParseCPI:
    def test_basic_cpi(self, parser):
        meta = parser.parse("KXCPI-26FEB")
        assert meta is not None
        assert meta.domain == "economics"
        assert meta.contract_type == "cpi"
        assert meta.extra["indicator"] == "CPI"
        assert meta.extra["year"] == 2026
        assert meta.extra["month"] == 2

    def test_cpi_with_threshold(self, parser):
        meta = parser.parse("KXCPI-26FEB-T3.5")
        assert meta is not None
        assert meta.extra["threshold"] == 3.5
        assert meta.extra["direction"] == "above"

    def test_cpi_below_threshold(self, parser):
        meta = parser.parse("KXCPI-26MAR-B2.0")
        assert meta is not None
        assert meta.extra["threshold"] == 2.0
        assert meta.extra["direction"] == "below"

    def test_payrolls_threshold_scaled_to_thousands(self, parser):
        # Kalshi encodes the NFP strike in raw jobs (T20000 = 20,000); the model
        # predicts NFP in thousands (~150 = 150K). The parser must scale raw→K so
        # P(150 > 20) is sane (~99%) instead of P(150 > 20000) ≈ 0 (the phantom
        # 50-60¢ KXPAYROLLS edge bug).
        meta = parser.parse("KXPAYROLLS-26NOV-T20000")
        assert meta is not None
        assert meta.extra["threshold"] == 20.0  # 20000 raw jobs / 1000
        assert meta.extra["direction"] == "above"

    def test_payrolls_zero_threshold(self, parser):
        meta = parser.parse("KXPAYROLLS-26NOV-T0")
        assert meta is not None
        assert meta.extra["threshold"] == 0.0

    def test_cpi_threshold_not_scaled(self, parser):
        # Only PAYROLLS is in raw jobs; CPI strikes are already percent and must
        # NOT be divided by 1000.
        meta = parser.parse("KXCPI-26FEB-T3.5")
        assert meta.extra["threshold"] == 3.5

    def test_cpi_all_months(self, parser):
        months = [
            "JAN",
            "FEB",
            "MAR",
            "APR",
            "MAY",
            "JUN",
            "JUL",
            "AUG",
            "SEP",
            "OCT",
            "NOV",
            "DEC",
        ]
        for i, month in enumerate(months, 1):
            meta = parser.parse(f"KXCPI-26{month}")
            assert meta is not None
            assert meta.extra["month"] == i


class TestParseGDP:
    def test_basic_gdp(self, parser):
        meta = parser.parse("KXGDP-26Q1")
        assert meta is not None
        assert meta.domain == "economics"
        assert meta.contract_type == "gdp"
        assert meta.extra["indicator"] == "GDP"
        assert meta.extra["year"] == 2026
        assert meta.extra["quarter"] == 1
        assert meta.extra["month"] == 3  # Q1 ends March

    def test_gdp_q4(self, parser):
        meta = parser.parse("KXGDP-25Q4")
        assert meta is not None
        assert meta.extra["quarter"] == 4
        assert meta.extra["month"] == 12
        assert meta.extra["year"] == 2025

    def test_gdp_with_threshold(self, parser):
        meta = parser.parse("KXGDP-26Q2-T2.0")
        assert meta is not None
        assert meta.extra["threshold"] == 2.0
        assert meta.extra["direction"] == "above"

    def test_gdp_release_date_form_maps_to_data_quarter(self, parser):
        # Kalshi's CURRENT ticker form (live-probed 2026-07-16): keyed by the
        # BEA RELEASE date. KXGDP-26JUL30 = the Q2-2026 advance estimate.
        meta = parser.parse("KXGDP-26JUL30-T1.5")
        assert meta is not None
        assert meta.contract_type == "gdp"
        assert meta.extra["year"] == 2026
        assert meta.extra["quarter"] == 2
        assert meta.extra["month"] == 6  # quarter END, legacy-form convention
        assert meta.extra["threshold"] == 1.5
        assert meta.extra["direction"] == "above"

    def test_gdp_release_date_form_q3(self, parser):
        meta = parser.parse("KXGDP-26OCT30-T1.0")
        assert meta is not None
        assert meta.extra["year"] == 2026
        assert meta.extra["quarter"] == 3

    def test_gdp_release_date_january_wraps_to_prior_year_q4(self, parser):
        # A January release reports the PRIOR year's Q4.
        meta = parser.parse("KXGDP-27JAN29-T2.0")
        assert meta is not None
        assert meta.extra["year"] == 2026
        assert meta.extra["quarter"] == 4
        assert meta.extra["month"] == 12


class TestParseRateCuts:
    def test_basic_ratecut(self, parser):
        meta = parser.parse("KXRATECUTCOUNT-26DEC31")
        assert meta is not None
        assert meta.domain == "economics"
        assert meta.contract_type == "rate_cuts"
        assert meta.extra["indicator"] == "RATE_CUTS"
        assert meta.extra["year"] == 2026
        assert meta.extra["month"] == 12
        assert meta.extra["day"] == 31

    def test_ratecut_with_threshold(self, parser):
        meta = parser.parse("KXRATECUTCOUNT-26DEC31-T3")
        assert meta is not None
        assert meta.extra["threshold"] == 3.0
        assert meta.extra["direction"] == "above"

    def test_ratecut_mid_year(self, parser):
        meta = parser.parse("KXRATECUTCOUNT-26JUN30")
        assert meta is not None
        assert meta.extra["month"] == 6
        assert meta.extra["day"] == 30


class TestParsePayrolls:
    def test_basic_payrolls(self, parser):
        meta = parser.parse("KXPAYROLLS-26FEB")
        assert meta is not None
        assert meta.domain == "economics"
        assert meta.contract_type == "payrolls"
        assert meta.extra["indicator"] == "PAYROLLS"
        assert meta.extra["year"] == 2026
        assert meta.extra["month"] == 2

    def test_payrolls_with_threshold(self, parser):
        # Real Kalshi strikes encode raw jobs (T200000 = 200,000); the parser
        # scales to the model's K-units (200K → 200).
        meta = parser.parse("KXPAYROLLS-26MAR-T200000")
        assert meta is not None
        assert meta.extra["threshold"] == 200.0
        assert meta.extra["direction"] == "above"


class TestParseGenericFallback:
    def test_unknown_suffix(self, parser):
        """Unknown format should fall back to generic."""
        meta = parser.parse("KXCPI-SPECIAL-FORMAT")
        assert meta is not None
        assert meta.contract_type == "generic"
        assert meta.extra["indicator"] == "CPI"

    def test_unknown_gdp_suffix(self, parser):
        meta = parser.parse("KXGDP-SOMETHING")
        assert meta is not None
        assert meta.contract_type == "generic"
        assert meta.extra["indicator"] == "GDP"


class TestParseFedDecision:
    def test_hold(self, parser):
        meta = parser.parse("KXFEDDECISION-26MAR-H0")
        assert meta is not None
        assert meta.domain == "economics"
        assert meta.contract_type == "fed_decision"
        assert meta.extra["indicator"] == "FED_DECISION"
        assert meta.extra["year"] == 2026
        assert meta.extra["month"] == 3
        assert meta.extra["action"] == "hold"
        assert meta.extra["basis_points"] == 0
        assert meta.extra["more_than"] is False

    def test_cut_25bp(self, parser):
        meta = parser.parse("KXFEDDECISION-26MAR-C25")
        assert meta is not None
        assert (meta.extra["action"], meta.extra["basis_points"]) == ("cut", 25)
        assert meta.extra["more_than"] is False

    def test_cut_more_than_25bp(self, parser):
        meta = parser.parse("KXFEDDECISION-26JUN-C26")
        assert meta is not None
        assert (meta.extra["action"], meta.extra["basis_points"]) == ("cut", 25)
        assert meta.extra["more_than"] is True

    def test_h25_is_a_hike_not_a_hold(self, parser):
        """#2594: the venue's H25 is "a Hike of 25bps"; this parser read it as a hold."""
        meta = parser.parse("KXFEDDECISION-26SEP-H25")
        assert meta is not None
        assert (meta.extra["action"], meta.extra["basis_points"]) == ("hike", 25)
        assert meta.extra["more_than"] is False

    def test_hike_more_than_25bp(self, parser):
        meta = parser.parse("KXFEDDECISION-26SEP-H26")
        assert meta is not None
        assert (meta.extra["action"], meta.extra["basis_points"]) == ("hike", 25)
        assert meta.extra["more_than"] is True

    def test_case_insensitive(self, parser):
        meta = parser.parse("kxfeddecision-26mar-h0")
        assert meta is not None
        assert meta.extra["action"] == "hold"

    def test_can_handle(self, parser):
        assert parser.can_handle("KXFEDDECISION-26MAR-H0")


_FED_FIXTURES = Path(__file__).resolve().parents[4] / "tests" / "fixtures" / "kalshi"
_FED_VENUE = _FED_FIXTURES / "venue_20261128_kxfeddecision"
_FED_SHA256 = {
    "markets_settled_kxfeddecision.json": (
        "a52f1d28dfbdc0c019fce8d72a2dffdcb8cdd5bed09b5da2ca60179721975399"
    ),
    "historical_markets_kxfeddecision_26sep.json": (
        "ce86134ed829d397f11b21ab809391a93ffb66434a6804df72ef75783a5d4e98"
    ),
    "historical_markets_kxfeddecision_26jul.json": (
        "6a0c2355f319c6f77e9b86f1d044b2263f6a802cde50e191c0e236ab44926a5d"
    ),
}


def _venue_fed_markets() -> list[dict]:
    out: list[dict] = []
    for name in _FED_SHA256:
        out.extend(json.loads((_FED_VENUE / name).read_text())["markets"])
    return out


class TestParseFedDecisionOnVenueBytes:
    """ADR-031: the venue's own record, not our reading of a ticker (#2594). Fixture
    provenance: ``tests/fixtures/kalshi/PROVENANCE.md``."""

    def test_the_fixtures_are_the_captured_bytes(self):
        got = {n: hashlib.sha256((_FED_VENUE / n).read_bytes()).hexdigest() for n in _FED_SHA256}
        assert got == _FED_SHA256
        provenance = (_FED_FIXTURES / "PROVENANCE.md").read_text()
        assert all(digest in provenance for digest in _FED_SHA256.values())

    def test_every_settled_market_parses_as_its_custom_strike_says(self, parser):
        venue_action = {"Hike": "hike", "Cut": "cut"}
        markets = _venue_fed_markets()
        assert len(markets) == 15  # three meetings x five codes
        for m in markets:
            ((verb, amount),) = m["custom_strike"].items()
            extra = parser.parse(m["ticker"]).extra
            more_than = amount.startswith(">")
            bps = int(amount.lstrip(">"))
            want = "hold" if (verb == "Hike" and bps == 0 and not more_than) else venue_action[verb]
            assert (extra["action"], extra["basis_points"], extra["more_than"]) == (
                want,
                bps,
                more_than,
            ), m["ticker"]

    def test_the_september_hike_settled_on_the_code_the_parser_now_reads_as_a_hike(self, parser):
        sep = [m for m in _venue_fed_markets() if m["event_ticker"] == "KXFEDDECISION-26SEP"]
        assert {m["expiration_value"] for m in sep} == {"Hike 25bps"}
        (yes,) = [m for m in sep if m["result"] == "yes"]
        assert yes["ticker"] == "KXFEDDECISION-26SEP-H25"
        extra = parser.parse(yes["ticker"]).extra
        assert (extra["action"], extra["basis_points"], extra["more_than"]) == ("hike", 25, False)


class TestParseFedCombo:
    def test_hold_zero_dissents(self, parser):
        meta = parser.parse("KXFEDCOMBO-26MAR-0-T0")
        assert meta is not None
        assert meta.domain == "economics"
        assert meta.contract_type == "fed_combo"
        assert meta.extra["indicator"] == "FED_COMBO"
        assert meta.extra["year"] == 2026
        assert meta.extra["month"] == 3
        assert meta.extra["rate_change"] == 0
        assert meta.extra["dissent_threshold"] == 0

    def test_cut_with_dissents(self, parser):
        meta = parser.parse("KXFEDCOMBO-26JUN--1-T2")
        assert meta is not None
        assert meta.extra["rate_change"] == -25
        assert meta.extra["dissent_threshold"] == 2

    def test_hike_positive_change(self, parser):
        meta = parser.parse("KXFEDCOMBO-26DEC-+1-T1")
        assert meta is not None
        assert meta.extra["rate_change"] == 25
        assert meta.extra["dissent_threshold"] == 1

    def test_can_handle(self, parser):
        assert parser.can_handle("KXFEDCOMBO-26MAR-0-T0")

    def test_case_insensitive(self, parser):
        meta = parser.parse("kxfedcombo-26mar-0-t0")
        assert meta is not None


class TestParseCPIMaxYoY:
    def test_integer_threshold(self, parser):
        meta = parser.parse("KXLCPIMAXYOY-27-P3")
        assert meta is not None
        assert meta.domain == "economics"
        assert meta.contract_type == "cpi_max_yoy"
        assert meta.extra["indicator"] == "CPI_MAX_YOY"
        assert meta.extra["year"] == 2027
        assert meta.extra["threshold"] == 3.0
        assert meta.extra["direction"] == "above"

    def test_decimal_threshold(self, parser):
        meta = parser.parse("KXLCPIMAXYOY-27-P3.5")
        assert meta is not None
        assert meta.extra["threshold"] == 3.5

    def test_high_threshold(self, parser):
        meta = parser.parse("KXLCPIMAXYOY-28-P5")
        assert meta is not None
        assert meta.extra["year"] == 2028
        assert meta.extra["threshold"] == 5.0

    def test_can_handle(self, parser):
        assert parser.can_handle("KXLCPIMAXYOY-27-P3")

    def test_case_insensitive(self, parser):
        meta = parser.parse("kxlcpimaxyoy-27-p3")
        assert meta is not None


class TestParseInvalid:
    def test_totally_invalid(self, parser):
        assert parser.parse("INVALID-CONTRACT") is None

    def test_empty(self, parser):
        assert parser.parse("") is None
