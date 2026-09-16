"""Tests for economics contract parser."""

from __future__ import annotations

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
        meta = parser.parse("KXCPI-26FEB-T0.3")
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
        assert meta.extra["target_error"] == "unsupported_contract"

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
            meta = parser.parse(f"KXCPI-26{month}-T0.3")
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

    def test_cut_25bp(self, parser):
        meta = parser.parse("KXFEDDECISION-26MAR-C25")
        assert meta is not None
        assert meta.extra["action"] == "cut"
        assert meta.extra["basis_points"] == 25

    def test_cut_greater_than_25bp(self, parser):
        meta = parser.parse("KXFEDDECISION-26JUN-C26")
        assert meta is not None
        assert meta.extra["action"] == "cut"
        assert meta.extra["basis_points"] == 25
        assert meta.extra["comparison"] == "greater"

    def test_hike(self, parser):
        meta = parser.parse("KXFEDDECISION-26SEP-H25")
        assert meta is not None
        assert meta.extra["action"] == "hike"
        assert meta.extra["basis_points"] == 25

    def test_case_insensitive(self, parser):
        meta = parser.parse("kxfeddecision-26mar-h0")
        assert meta is not None
        assert meta.extra["action"] == "hold"

    def test_can_handle(self, parser):
        assert parser.can_handle("KXFEDDECISION-26MAR-H0")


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
