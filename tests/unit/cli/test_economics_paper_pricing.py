"""Test that economics contracts get realistic initial prices."""

import pytest

from sibyl.execution.price_feed import ECONOMICS_BASE_RATES, get_economics_init_price


class TestEconomicsBaseRates:
    def test_rate_cut_base_rate_exists(self):
        """Rate cut contracts have a base rate."""
        assert "KXRATECUTCOUNT" in ECONOMICS_BASE_RATES
        assert 30 <= ECONOMICS_BASE_RATES["KXRATECUTCOUNT"] <= 70

    def test_cpi_base_rate_exists(self):
        """CPI contracts have a base rate."""
        assert "KXCPI" in ECONOMICS_BASE_RATES
        assert 30 <= ECONOMICS_BASE_RATES["KXCPI"] <= 70

    def test_gdp_base_rate_exists(self):
        """GDP contracts have a base rate."""
        assert "KXGDP" in ECONOMICS_BASE_RATES

    def test_payrolls_base_rate_exists(self):
        """Payrolls contracts have a base rate."""
        assert "KXPAYROLLS" in ECONOMICS_BASE_RATES


class TestGetEconomicsInitPrice:
    def test_rate_cut_contract(self):
        """Rate cut contracts get base rate price."""
        price = get_economics_init_price("KXRATECUTCOUNT-26DEC31")
        assert price == ECONOMICS_BASE_RATES["KXRATECUTCOUNT"]

    def test_cpi_contract(self):
        """CPI contracts get base rate price."""
        price = get_economics_init_price("KXCPI-26FEB")
        assert price == ECONOMICS_BASE_RATES["KXCPI"]

    def test_gdp_contract(self):
        """GDP contracts get base rate price."""
        price = get_economics_init_price("KXGDP-26Q1")
        assert price == ECONOMICS_BASE_RATES["KXGDP"]

    def test_payrolls_contract(self):
        price = get_economics_init_price("KXPAYROLLS-26FEB")
        assert price == ECONOMICS_BASE_RATES["KXPAYROLLS"]

    def test_unknown_contract_returns_50(self):
        """Unknown contract types default to 50."""
        assert get_economics_init_price("KXUNKNOWN-26") == 50

    def test_non_economics_contract_returns_50(self):
        """Non-economics contracts get 50."""
        assert get_economics_init_price("KXHIGH-26JAN15-CHI-T35") == 50

    def test_case_insensitive(self):
        """Matching is case-insensitive."""
        price = get_economics_init_price("kxcpi-26feb")
        assert price == ECONOMICS_BASE_RATES["KXCPI"]
