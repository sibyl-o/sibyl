"""Tests for EquitiesContractParser."""

from __future__ import annotations

import pytest

from sibyl.domains.equities.parser import EquitiesContractParser


@pytest.fixture
def parser() -> EquitiesContractParser:
    return EquitiesContractParser()


# ------------------------------------------------------------------ #
#  can_handle — valid tickers                                         #
# ------------------------------------------------------------------ #


class TestCanHandleValid:
    def test_single_letter_ticker(self, parser: EquitiesContractParser) -> None:
        assert parser.can_handle("A")

    def test_two_letter_ticker(self, parser: EquitiesContractParser) -> None:
        assert parser.can_handle("GE")

    def test_three_letter_ticker(self, parser: EquitiesContractParser) -> None:
        assert parser.can_handle("AMD")

    def test_four_letter_ticker(self, parser: EquitiesContractParser) -> None:
        assert parser.can_handle("AAPL")

    def test_five_letter_ticker(self, parser: EquitiesContractParser) -> None:
        assert parser.can_handle("GOOGL")

    def test_msft(self, parser: EquitiesContractParser) -> None:
        assert parser.can_handle("MSFT")

    def test_meta(self, parser: EquitiesContractParser) -> None:
        assert parser.can_handle("META")

    def test_goog(self, parser: EquitiesContractParser) -> None:
        assert parser.can_handle("GOOG")

    def test_share_class_brk_b(self, parser: EquitiesContractParser) -> None:
        assert parser.can_handle("BRK.B")

    def test_share_class_brk_a(self, parser: EquitiesContractParser) -> None:
        assert parser.can_handle("BRK.A")


# ------------------------------------------------------------------ #
#  can_handle — rejected inputs                                       #
# ------------------------------------------------------------------ #


class TestCanHandleInvalid:
    def test_empty_string(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("")

    def test_whitespace_only(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("   ")

    def test_pure_numbers(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("12345")

    def test_lowercase_rejected(self, parser: EquitiesContractParser) -> None:
        # can_handle uppercases internally, so lowercase should match pattern
        # This tests that the pattern check works after .upper()
        assert parser.can_handle("aapl")

    def test_too_long_ticker(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("ABCDEF")  # 6 letters, max is 5

    def test_special_chars(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("A@PL")

    def test_numeric_prefix(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("1ABC")

    def test_hyphenated(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("BRK-B")

    def test_kalshi_btc_prefix(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("KXBTC-26FEB2017-B69000")

    def test_kalshi_nfl_prefix(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("KXNFL-26-AFC-KC")

    def test_kalshi_kx_prefix(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("KXECON-FOMC-26MAR")

    def test_kalshi_mlb_prefix(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("KXMLB-26-NYY")

    def test_kalshi_nhl_prefix(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("KXNHL-26-BOS")

    def test_kalshi_weather_prefix(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("KXWX-26JAN-CHI")

    def test_inx_prefix(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("INXD-SPX-26FEB28")

    def test_mixed_alphanumeric(self, parser: EquitiesContractParser) -> None:
        assert not parser.can_handle("ABC1")


# ------------------------------------------------------------------ #
#  parse — valid tickers                                              #
# ------------------------------------------------------------------ #


class TestParse:
    def test_aapl_domain(self, parser: EquitiesContractParser) -> None:
        meta = parser.parse("AAPL")
        assert meta is not None
        assert meta.domain == "equities"

    def test_aapl_contract_type(self, parser: EquitiesContractParser) -> None:
        meta = parser.parse("AAPL")
        assert meta is not None
        assert meta.contract_type == "outperformance"

    def test_aapl_raw_id(self, parser: EquitiesContractParser) -> None:
        meta = parser.parse("AAPL")
        assert meta is not None
        assert meta.raw_id == "AAPL"

    def test_aapl_extra_ticker(self, parser: EquitiesContractParser) -> None:
        meta = parser.parse("AAPL")
        assert meta is not None
        assert meta.extra["ticker"] == "AAPL"

    def test_aapl_extra_asset_class(self, parser: EquitiesContractParser) -> None:
        meta = parser.parse("AAPL")
        assert meta is not None
        assert meta.extra["asset_class"] == "equity"

    def test_aapl_extra_cache_key(self, parser: EquitiesContractParser) -> None:
        meta = parser.parse("AAPL")
        assert meta is not None
        assert meta.extra["cache_key"] == "equities:AAPL"

    def test_brk_b_ticker(self, parser: EquitiesContractParser) -> None:
        meta = parser.parse("BRK.B")
        assert meta is not None
        assert meta.extra["ticker"] == "BRK.B"

    def test_lowercase_normalised(self, parser: EquitiesContractParser) -> None:
        meta = parser.parse("msft")
        assert meta is not None
        assert meta.extra["ticker"] == "MSFT"

    def test_parse_invalid_returns_none(self, parser: EquitiesContractParser) -> None:
        assert parser.parse("12345") is None

    def test_parse_too_long_returns_none(self, parser: EquitiesContractParser) -> None:
        assert parser.parse("ABCDEF") is None
