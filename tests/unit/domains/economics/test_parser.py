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

    def test_cpi_all_months(self, parser):
        months = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
                   "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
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
        meta = parser.parse("KXPAYROLLS-26MAR-T200")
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


class TestParseInvalid:
    def test_totally_invalid(self, parser):
        assert parser.parse("INVALID-CONTRACT") is None

    def test_empty(self, parser):
        assert parser.parse("") is None
