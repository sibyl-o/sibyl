"""Tests for the static ticker-prefix domain resolver."""

from __future__ import annotations

import pytest

from sibyl.learning.ticker_domain_resolver import (
    known_prefixes,
    resolve_domain_from_ticker,
)


class TestEconomicsTickers:
    @pytest.mark.parametrize(
        "ticker",
        [
            "KXFEDDECISION-26APR-H26",
            "KXFEDDECISION-26MAR-C25",
            "KXFEDCOMBO-26APR",
            "KXRATECUTCOUNT-26MAY27-T3",
            "KXPAYROLLS-26APR-T200",
            "KXUNEMPLOYMENT-26MAY-T4.5",
            "KXCPI-26APR-T3.5",
            "KXGDP-26Q2-T2.0",
            "KXPCE-26MAY-T2.5",
            "KXRETAIL-26APR-T0.5",
            "KXLCPIMAXYOY-26-T3",
        ],
    )
    def test_resolves_to_economics(self, ticker: str) -> None:
        assert resolve_domain_from_ticker(ticker) == "economics"


class TestCryptoTickers:
    @pytest.mark.parametrize(
        "ticker",
        ["KXBTC-26MAY10-T60000", "KXETH-26MAY10-T3000", "KXSOL-26MAY-T150", "KXAVAX-26-T40"],
    )
    def test_resolves_to_crypto(self, ticker: str) -> None:
        assert resolve_domain_from_ticker(ticker) == "crypto"


class TestSportsTickers:
    def test_nfl_basic(self) -> None:
        assert resolve_domain_from_ticker("KXNFL-26-AFC-KC") == "nfl"

    def test_nfl_game(self) -> None:
        assert resolve_domain_from_ticker("KXNFLGAME-26SEP05-KCNYG-KC") == "nfl"

    def test_mlb_game(self) -> None:
        assert resolve_domain_from_ticker("KXMLBGAME-26MAY10-NYLA-NYY") == "mlb"

    def test_nhl_game(self) -> None:
        assert resolve_domain_from_ticker("KXNHLGAME-26APR23CAROTT-CAR") == "nhl"


class TestWeatherTickers:
    @pytest.mark.parametrize(
        "ticker",
        [
            "KXHIGH-26JAN15-CHI-T35",  # legacy form
            "KXHIGHNY-26MAY10-T79",  # compact form
            "KXHIGHDEN-26MAY09-B72.5",  # compact + decimal
            "KXLOW-26JAN15-NYC-T20",
            "KXLOWNY-26MAY10-T45",
            "KXSNOW-26JAN15-CHI-S6",
            "KXRAIN-26JAN15-NYC-R0.5",
            "KXWIND-26JAN15-CHI-W25",
        ],
    )
    def test_resolves_to_weather(self, ticker: str) -> None:
        assert resolve_domain_from_ticker(ticker) == "weather"

    def test_forecastex_prefix_stripped(self) -> None:
        """IBKR routes weather contracts as FX-KX... — the resolver should strip."""
        assert resolve_domain_from_ticker("FX-KXHIGH-26MAY10-NY-T79") == "weather"
        assert resolve_domain_from_ticker("FX-KXHIGHNY-26MAY10-T79") == "weather"


class TestFuturesRoots:
    """ADR-013: bare CME futures roots (MESM26 → MES) resolve to ``futures``
    via the canonical registry, so legit futures fills never tag ``unknown``."""

    @pytest.mark.parametrize(
        "ticker",
        ["MESM26", "ESM26", "ZNM26", "ZBM26", "VXM26"],
    )
    def test_known_futures_roots_resolve_to_futures(self, ticker: str) -> None:
        assert resolve_domain_from_ticker(ticker) == "futures"

    def test_lowercase_futures_resolves(self) -> None:
        assert resolve_domain_from_ticker("mesm26") == "futures"

    def test_unknown_futures_like_root_returns_none(self) -> None:
        # XYZ is not a registered family — must not be claimed as futures.
        assert resolve_domain_from_ticker("XYZM26") is None

    def test_kalshi_ticker_not_misread_as_futures(self) -> None:
        # A Kalshi economics ticker must still resolve via the prefix path,
        # not be mistaken for a futures root.
        assert resolve_domain_from_ticker("KXFEDDECISION-26APR-H26") == "economics"


class TestUnknownAndEdges:
    def test_unknown_prefix_returns_none(self) -> None:
        assert resolve_domain_from_ticker("UNKNOWN-12345") is None

    def test_empty_returns_none(self) -> None:
        assert resolve_domain_from_ticker("") is None

    def test_lowercase_resolves(self) -> None:
        assert resolve_domain_from_ticker("kxfeddecision-26apr-h26") == "economics"

    def test_unknown_kx_prefix_still_returns_none(self) -> None:
        """Don't claim ownership of every KX* ticker — only known prefixes."""
        assert resolve_domain_from_ticker("KXFICTIONAL-26-X") is None


class TestLongestPrefixWins:
    """Belt-and-suspenders: if a longer prefix is added that overlaps a
    shorter one, the longer wins. Currently no overlaps in the map, but
    this verifies the ``_PREFIXES_LONGEST_FIRST`` sort order is sound.
    """

    def test_kxfeddecision_beats_kxfed_prefix(self) -> None:
        # KXFEDDECISION is in the map; KXFED is not. Sanity check
        # that the longer specific prefix resolves correctly.
        assert resolve_domain_from_ticker("KXFEDDECISION-26APR-H26") == "economics"

    def test_kxratecutcount_beats_kxrate_prefix(self) -> None:
        # Both KXRATECUTCOUNT and KXRATE are in the map.
        # KXRATECUTCOUNT is the longer prefix; it must win.
        assert resolve_domain_from_ticker("KXRATECUTCOUNT-26MAY27-T3") == "economics"


class TestKnownPrefixesView:
    def test_returns_tuple(self) -> None:
        prefixes = known_prefixes()
        assert isinstance(prefixes, tuple)
        assert len(prefixes) > 0

    def test_includes_core_economics_prefixes(self) -> None:
        prefixes = known_prefixes()
        assert "KXFEDDECISION" in prefixes
        assert "KXCPI" in prefixes

    def test_no_duplicates(self) -> None:
        prefixes = known_prefixes()
        assert len(prefixes) == len(set(prefixes))
