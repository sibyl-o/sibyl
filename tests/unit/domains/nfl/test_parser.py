"""Tests for NFL contract ID parser."""

from __future__ import annotations

import pytest

from sibyl.domains.nfl.parser import NFLContractParser


@pytest.fixture
def parser():
    return NFLContractParser()


# ============================================================
# can_handle
# ============================================================


class TestCanHandle:
    def test_nfl_prefix(self, parser):
        assert parser.can_handle("KXNFL-26-WIN-KC")

    def test_case_insensitive(self, parser):
        assert parser.can_handle("kxnfl-26-win-kc")

    def test_non_nfl_prefix(self, parser):
        assert not parser.can_handle("KXNBA-26-FINALS")

    def test_empty_string(self, parser):
        assert not parser.can_handle("")

    def test_partial_prefix(self, parser):
        assert not parser.can_handle("KXNF")

    def test_super_bowl_prefix(self, parser):
        assert parser.can_handle("KXSB-25-KC")

    def test_afc_prefix(self, parser):
        assert parser.can_handle("KXAFC-25-BUF")

    def test_nfc_prefix(self, parser):
        assert parser.can_handle("KXNFC-25-PHI")

    def test_kxnflgame_prefix(self, parser):
        """KXNFLGAME game-ticker must be recognized (was silently dropped before)."""
        assert parser.can_handle("KXNFLGAME-26SEP08KCBAL-KC")

    def test_kxnflgame_prefix_case_insensitive(self, parser):
        assert parser.can_handle("kxnflgame-26sep08kcbal-kc")


# ============================================================
# KXNFLGAME moneyline contracts (current Kalshi game-ticker format)
# ============================================================


class TestGameMoneylineParsing:
    """Regression tests for KXNFLGAME-* game tickers (were silently dropped before fix)."""

    def test_basic_moneyline(self, parser):
        # KXNFLGAME-26SEP08KCBAL-KC: 2026-09-08, KC (away) @ BAL (home), YES on KC
        meta = parser.parse("KXNFLGAME-26SEP08KCBAL-KC")
        assert meta is not None
        assert meta.domain == "nfl"
        assert meta.contract_type == "moneyline"
        assert meta.extra["team"] == "KC"
        assert meta.extra["away_team"] == "KC"
        assert meta.extra["home_team"] == "BAL"
        assert meta.extra["season"] == 2026
        assert meta.extra["game_date"] == "2026-09-08"
        assert meta.extra["is_home"] is False

    def test_home_team_side(self, parser):
        # BAL contract from the same game — YES on BAL (home)
        meta = parser.parse("KXNFLGAME-26SEP08KCBAL-BAL")
        assert meta is not None
        assert meta.extra["team"] == "BAL"
        assert meta.extra["is_home"] is True
        assert meta.extra["away_team"] == "KC"
        assert meta.extra["home_team"] == "BAL"

    def test_game_key_format(self, parser):
        meta = parser.parse("KXNFLGAME-26SEP08KCBAL-KC")
        assert meta is not None
        assert meta.extra["game_key"] == "2026-SEP08-KCBAL"

    def test_three_letter_teams(self, parser):
        # BUF (away) @ PHI (home)
        meta = parser.parse("KXNFLGAME-26NOV27BUFPHI-BUF")
        assert meta is not None
        assert meta.extra["away_team"] == "BUF"
        assert meta.extra["home_team"] == "PHI"
        assert meta.extra["game_date"] == "2026-11-27"

    def test_month_parsing(self, parser):
        meta = parser.parse("KXNFLGAME-26OCT12SFDET-SF")
        assert meta is not None
        assert meta.extra["game_date"] == "2026-10-12"
        assert meta.extra["season"] == 2026

    def test_raw_id_preserved(self, parser):
        raw = "KXNFLGAME-26SEP08KCBAL-KC"
        meta = parser.parse(raw)
        assert meta is not None
        assert meta.raw_id == raw

    def test_cache_key(self, parser):
        meta = parser.parse("KXNFLGAME-26SEP08KCBAL-KC")
        assert meta is not None
        assert meta.cache_key == "nfl:KXNFLGAME-26SEP08KCBAL-KC"

    def test_case_insensitive(self, parser):
        meta = parser.parse("kxnflgame-26sep08kcbal-kc")
        assert meta is not None
        assert meta.extra["team"] == "KC"

    def test_three_two_team_split(self, parser):
        # 3+2 split: BUFKC → away=BUF (3), home=KC (2), YES on KC (home)
        meta = parser.parse("KXNFLGAME-26SEP14BUFKC-KC")
        assert meta is not None
        assert meta.extra["away_team"] == "BUF"
        assert meta.extra["home_team"] == "KC"
        assert meta.extra["is_home"] is True
        assert meta.extra["game_date"] == "2026-09-14"

    def test_unknown_month_returns_none(self, parser):
        # Bogus month abbreviation must fail closed rather than silently default to January.
        meta = parser.parse("KXNFLGAME-26XYZ14KCBAL-KC")
        assert meta is None, "Unparseable month must return None, not a silent January date"


# ============================================================
# Win contracts
# ============================================================


class TestWinParsing:
    def test_basic_win(self, parser):
        meta = parser.parse("KXNFL-26-WIN-KC")
        assert meta is not None
        assert meta.domain == "nfl"
        assert meta.contract_type == "win"
        assert meta.extra["team"] == "KC"
        assert meta.extra["season"] == 2026

    def test_three_letter_team(self, parser):
        meta = parser.parse("KXNFL-26-WIN-BUF")
        assert meta is not None
        assert meta.extra["team"] == "BUF"

    def test_win_game_key(self, parser):
        meta = parser.parse("KXNFL-25-WIN-SF")
        assert meta is not None
        assert meta.extra["game_key"] == "2025-SF"


# ============================================================
# Spread contracts
# ============================================================


class TestSpreadParsing:
    def test_basic_spread(self, parser):
        meta = parser.parse("KXNFL-26-SPREAD-KC-BUF-3.5")
        assert meta is not None
        assert meta.contract_type == "spread"
        assert meta.extra["home_team"] == "KC"
        assert meta.extra["away_team"] == "BUF"
        assert meta.extra["line"] == 3.5

    def test_negative_line(self, parser):
        meta = parser.parse("KXNFL-26-SPREAD-KC-BUF--3.5")
        assert meta is not None
        assert meta.extra["line"] == -3.5

    def test_spread_game_key(self, parser):
        meta = parser.parse("KXNFL-26-SPREAD-KC-BUF-3.5")
        assert meta is not None
        assert meta.extra["game_key"] == "2026-KC-BUF"


# ============================================================
# Total contracts
# ============================================================


class TestTotalParsing:
    def test_basic_total(self, parser):
        meta = parser.parse("KXNFL-26-TOTAL-KC-BUF-47.5")
        assert meta is not None
        assert meta.contract_type == "total"
        assert meta.extra["home_team"] == "KC"
        assert meta.extra["away_team"] == "BUF"
        assert meta.extra["line"] == 47.5


# ============================================================
# Win total contracts
# ============================================================


class TestWinTotalParsing:
    def test_over(self, parser):
        meta = parser.parse("KXNFL-26-WINTOTAL-KC-O11.5")
        assert meta is not None
        assert meta.contract_type == "win_total"
        assert meta.extra["team"] == "KC"
        assert meta.extra["direction"] == "over"
        assert meta.extra["line"] == 11.5
        assert meta.extra["season"] == 2026

    def test_under(self, parser):
        meta = parser.parse("KXNFL-26-WINTOTAL-NYJ-U6.5")
        assert meta is not None
        assert meta.contract_type == "win_total"
        assert meta.extra["team"] == "NYJ"
        assert meta.extra["direction"] == "under"
        assert meta.extra["line"] == 6.5

    def test_game_key(self, parser):
        meta = parser.parse("KXNFL-26-WINTOTAL-KC-O11.5")
        assert meta is not None
        assert meta.extra["game_key"] == "2026-WINTOTAL-KC-O11.5"


# ============================================================
# Super Bowl futures
# ============================================================


class TestSuperBowlParsing:
    def test_basic(self, parser):
        meta = parser.parse("KXSB-25-KC")
        assert meta is not None
        assert meta.domain == "nfl"
        assert meta.contract_type == "super_bowl"
        assert meta.extra["team"] == "KC"
        assert meta.extra["season"] == 2025

    def test_game_key(self, parser):
        meta = parser.parse("KXSB-26-PHI")
        assert meta is not None
        assert meta.extra["game_key"] == "2026-SB-PHI"

    def test_two_letter_team(self, parser):
        meta = parser.parse("KXSB-26-KC")
        assert meta is not None
        assert meta.extra["team"] == "KC"

    def test_three_letter_team(self, parser):
        meta = parser.parse("KXSB-26-BUF")
        assert meta is not None
        assert meta.extra["team"] == "BUF"


# ============================================================
# Conference championship futures
# ============================================================


class TestConferenceParsing:
    def test_afc(self, parser):
        meta = parser.parse("KXAFC-25-BUF")
        assert meta is not None
        assert meta.contract_type == "afc_championship"
        assert meta.extra["team"] == "BUF"
        assert meta.extra["conference"] == "AFC"
        assert meta.extra["season"] == 2025

    def test_nfc(self, parser):
        meta = parser.parse("KXNFC-25-DET")
        assert meta is not None
        assert meta.contract_type == "nfc_championship"
        assert meta.extra["team"] == "DET"
        assert meta.extra["conference"] == "NFC"

    def test_afc_game_key(self, parser):
        meta = parser.parse("KXAFC-26-KC")
        assert meta is not None
        assert meta.extra["game_key"] == "2026-AFC-KC"

    def test_nfc_game_key(self, parser):
        meta = parser.parse("KXNFC-26-SF")
        assert meta is not None
        assert meta.extra["game_key"] == "2026-NFC-SF"


# ============================================================
# Division futures
# ============================================================


class TestDivisionParsing:
    def test_basic(self, parser):
        meta = parser.parse("KXNFLDIV-26-AFCW-KC")
        assert meta is not None
        assert meta.contract_type == "division"
        assert meta.extra["team"] == "KC"
        assert meta.extra["division"] == "AFCW"
        assert meta.extra["season"] == 2026

    def test_game_key(self, parser):
        meta = parser.parse("KXNFLDIV-26-NFCN-DET")
        assert meta is not None
        assert meta.extra["game_key"] == "2026-DIV-NFCN-DET"


# ============================================================
# MVP futures
# ============================================================


class TestMVPParsing:
    def test_basic(self, parser):
        meta = parser.parse("KXNFLMVP-26-patrick-mahomes")
        assert meta is not None
        assert meta.contract_type == "mvp"
        assert meta.extra["player_slug"] == "patrick-mahomes"
        assert meta.extra["season"] == 2026

    def test_game_key(self, parser):
        meta = parser.parse("KXNFLMVP-26-josh-allen")
        assert meta is not None
        assert meta.extra["game_key"] == "2026-MVP-josh-allen"


# ============================================================
# Edge cases
# ============================================================


class TestEdgeCases:
    def test_unrecognized_nfl_pattern(self, parser):
        """NFL prefix but genuinely-unrecognized format returns None."""
        meta = parser.parse("KXNFL-26-SOMETHING-WEIRD")
        assert meta is None

    def test_kxnflgame_is_not_unrecognized(self, parser):
        """KXNFLGAME tickers must NOT return None (regression guard for ST7 fix)."""
        meta = parser.parse("KXNFLGAME-26SEP08KCBAL-KC")
        assert meta is not None, (
            "KXNFLGAME game tickers were silently dropped before the ST7 fix; "
            "this asserts the regression does not recur"
        )

    def test_cache_key(self, parser):
        meta = parser.parse("KXNFL-26-WIN-KC")
        assert meta is not None
        assert meta.cache_key == "nfl:KXNFL-26-WIN-KC"

    def test_sb_cache_key(self, parser):
        meta = parser.parse("KXSB-26-KC")
        assert meta is not None
        assert meta.cache_key == "nfl:KXSB-26-KC"

    def test_raw_id_preserved(self, parser):
        meta = parser.parse("KXSB-26-KC")
        assert meta is not None
        assert meta.raw_id == "KXSB-26-KC"


# ============================================================
# SEASON_SCOPED_CONTRACT_TYPES — the shared "not a game" classifier
# ============================================================


class TestSeasonScopedContractTypes:
    """The legacy ``KXNFL-{YY}-WIN-{TEAM}`` shape fabricates
    ``home_team=<team>, away_team=""`` so it LOOKS game-shaped to every
    consumer. Rather than change that (the contract id alone cannot
    disambiguate season from per-game), the parser exports the classifier
    its consumers should branch on instead of on those fields."""

    def test_legacy_win_and_futures_are_season_scoped(self, parser):
        from sibyl.domains.nfl.parser import SEASON_SCOPED_CONTRACT_TYPES

        for cid in (
            "KXNFL-26-WIN-KC",
            "KXNFL-26-WINTOTAL-KC-O10.5",
            "KXSB-26-KC",
            "KXAFC-26-KC",
            "KXNFC-26-PHI",
            "KXNFLDIV-26-AFCWEST-KC",
            "KXNFLMVP-26-patrick-mahomes",
        ):
            meta = parser.parse(cid)
            assert meta is not None, cid
            assert meta.contract_type in SEASON_SCOPED_CONTRACT_TYPES, cid

    def test_per_game_shapes_are_not_season_scoped(self, parser):
        from sibyl.domains.nfl.parser import SEASON_SCOPED_CONTRACT_TYPES

        # A dateless SPREAD/TOTAL is still a GAME (it just carries no date) —
        # misclassifying it would disable the lookahead guard for a real game.
        for cid in (
            "KXNFLGAME-26SEP08KCBAL-KC",
            "KXNFL-26-SPREAD-KC-BAL-3.5",
            "KXNFL-26-TOTAL-KC-BAL-47.5",
        ):
            meta = parser.parse(cid)
            assert meta is not None, cid
            assert meta.contract_type not in SEASON_SCOPED_CONTRACT_TYPES, cid


def test_nfl_parser_never_claims_a_prop_series() -> None:
    """Regression: can_handle was startswith('KXNFL'), so every prop ticker was
    claimed and parse() returned None -> silently unroutable (spec §3)."""
    from sibyl.domains.nfl.parser import NFLContractParser
    from sibyl.domains.nfl_props.series import load_series

    p = NFLContractParser()
    for s in load_series():
        assert not p.can_handle(f"{s}-26SEP10SFLAR-SFBPURDY13-350"), s
    # and still claims every non-prop series the scanner lists (behaviour-preserving:
    # PREPACK was claimed-then-parse-None before; keep claiming it so nothing else can)
    from sibyl.domains.nfl.market_scanner import NFL_SERIES_TICKERS

    for s in NFL_SERIES_TICKERS:
        assert p.can_handle(f"{s}-26SEP10SFLAR-SF"), s
    assert p.can_handle("KXNFLGAME-26SEP10SFLAR-SF")
    assert p.can_handle("KXNFL-26-WIN-KC")
    assert p.can_handle("KXSB-26-KC")
