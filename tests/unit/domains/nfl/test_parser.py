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
# Edge cases
# ============================================================


class TestEdgeCases:
    def test_unrecognized_nfl_pattern(self, parser):
        """NFL prefix but unrecognized format returns None."""
        meta = parser.parse("KXNFL-26-SOMETHING-WEIRD")
        assert meta is None

    def test_cache_key(self, parser):
        meta = parser.parse("KXNFL-26-WIN-KC")
        assert meta is not None
        assert meta.cache_key == "nfl:KXNFL-26-WIN-KC"
