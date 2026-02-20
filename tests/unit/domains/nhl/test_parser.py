"""Tests for NHL contract parser."""

from __future__ import annotations

import pytest

from sibyl.domains.nhl.parser import NHLContractParser


@pytest.fixture
def parser() -> NHLContractParser:
    return NHLContractParser()


class TestCanHandle:
    def test_game_moneyline(self, parser: NHLContractParser) -> None:
        assert parser.can_handle("KXNHLGAME-26JAN15BOSTOR-BOS")

    def test_game_puck_line(self, parser: NHLContractParser) -> None:
        assert parser.can_handle("KXNHLGAME-26JAN15BOSTOR-PL-BOS-1.5")

    def test_game_total(self, parser: NHLContractParser) -> None:
        assert parser.can_handle("KXNHLGAME-26JAN15BOSTOR-TOTAL-O6.5")

    def test_stanley_cup(self, parser: NHLContractParser) -> None:
        assert parser.can_handle("KXNHL-26-BOS")

    def test_conference(self, parser: NHLContractParser) -> None:
        assert parser.can_handle("KXNHL-26-CONF-E-BOS")

    def test_division(self, parser: NHLContractParser) -> None:
        assert parser.can_handle("KXNHL-26-DIV-ATL-BOS")

    def test_case_insensitive(self, parser: NHLContractParser) -> None:
        assert parser.can_handle("kxnhlgame-26jan15bostor-bos")

    def test_nfl_rejected(self, parser: NHLContractParser) -> None:
        assert not parser.can_handle("KXNFL-26-WIN-KC")

    def test_crypto_rejected(self, parser: NHLContractParser) -> None:
        assert not parser.can_handle("KXBTC-260215-T95000")

    def test_mlb_rejected(self, parser: NHLContractParser) -> None:
        assert not parser.can_handle("KXMLB-26-WIN-NYY")

    def test_empty_string(self, parser: NHLContractParser) -> None:
        assert not parser.can_handle("")

    def test_partial_prefix_rejected(self, parser: NHLContractParser) -> None:
        assert not parser.can_handle("KXNHL26-BOS")


class TestParseMoneyline:
    def test_home_team(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-TOR")
        assert meta is not None
        assert meta.domain == "nhl"
        assert meta.contract_type == "moneyline"
        assert meta.extra["team"] == "TOR"
        assert meta.extra["home_team"] == "TOR"
        assert meta.extra["away_team"] == "BOS"
        assert meta.extra["is_home"] is True
        assert meta.extra["season"] == 2026
        assert meta.extra["game_date"] == "2026-01-15"

    def test_away_team(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-BOS")
        assert meta is not None
        assert meta.extra["team"] == "BOS"
        assert meta.extra["is_home"] is False

    def test_raw_id_preserved(self, parser: NHLContractParser) -> None:
        cid = "KXNHLGAME-26FEB20NYRNYI-NYR"
        meta = parser.parse(cid)
        assert meta is not None
        assert meta.raw_id == cid

    def test_game_key_format(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26MAR05SEAVAN-SEA")
        assert meta is not None
        assert "2026-MAR05" in meta.extra["game_key"]

    def test_njd_abbreviation(self, parser: NHLContractParser) -> None:
        # NJD = New Jersey Devils (all NHL teams use 3-char)
        meta = parser.parse("KXNHLGAME-26JAN15NJDBOS-NJD")
        assert meta is not None
        assert meta.extra["team"] == "NJD"
        assert meta.extra["away_team"] == "NJD"

    def test_three_char_teams(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26OCT10DETCOL-COL")
        assert meta is not None
        assert meta.extra["away_team"] == "DET"
        assert meta.extra["home_team"] == "COL"

    def test_month_december(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-25DEC25BOSTOR-BOS")
        assert meta is not None
        assert meta.extra["game_date"] == "2025-12-25"


class TestParsePuckLine:
    def test_basic_puck_line(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-PL-BOS-1.5")
        assert meta is not None
        assert meta.contract_type == "puck_line"
        assert meta.extra["team"] == "BOS"
        assert meta.extra["line"] == pytest.approx(1.5)

    def test_negative_line(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-PL-TOR--1.5")
        assert meta is not None
        assert meta.extra["line"] == pytest.approx(-1.5)

    def test_is_home_flag(self, parser: NHLContractParser) -> None:
        # TOR is home in BOSTOR
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-PL-TOR-1.5")
        assert meta is not None
        assert meta.extra["is_home"] is True

    def test_game_key_consistent(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-PL-BOS-1.5")
        assert meta is not None
        assert "BOSTOR" in meta.extra["game_key"]

    def test_integer_line(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-PL-BOS-2")
        assert meta is not None
        assert meta.extra["line"] == pytest.approx(2.0)


class TestParseTotal:
    def test_total_over(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-TOTAL-O6.5")
        assert meta is not None
        assert meta.contract_type == "total"
        assert meta.extra["direction"] == "over"
        assert meta.extra["line"] == pytest.approx(6.5)
        assert meta.extra["season"] == 2026

    def test_total_under(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-TOTAL-U5.5")
        assert meta is not None
        assert meta.extra["direction"] == "under"
        assert meta.extra["line"] == pytest.approx(5.5)

    def test_total_lowercase_direction(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-TOTAL-o6.0")
        assert meta is not None
        assert meta.extra["direction"] == "over"

    def test_total_integer_line(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-TOTAL-O6")
        assert meta is not None
        assert meta.extra["line"] == pytest.approx(6.0)

    def test_total_game_key_format(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-TOTAL-O6.5")
        assert meta is not None
        assert "BOSTOR" in meta.extra["game_key"]


class TestParseStanleyCup:
    def test_basic(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-26-BOS")
        assert meta is not None
        assert meta.domain == "nhl"
        assert meta.contract_type == "stanley_cup"
        assert meta.extra["team"] == "BOS"
        assert meta.extra["season"] == 2026
        assert meta.extra["game_key"] == "2026-CUP-BOS"

    def test_two_char_team(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-26-NJ")
        assert meta is not None
        assert meta.extra["team"] == "NJ"

    def test_year_2025(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-25-EDM")
        assert meta is not None
        assert meta.extra["season"] == 2025


class TestParseConference:
    def test_eastern(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-26-CONF-E-BOS")
        assert meta is not None
        assert meta.contract_type == "conference"
        assert meta.extra["team"] == "BOS"
        assert meta.extra["conference"] == "E"
        assert meta.extra["season"] == 2026

    def test_western(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-26-CONF-W-COL")
        assert meta is not None
        assert meta.extra["conference"] == "W"
        assert meta.extra["team"] == "COL"

    def test_game_key_format(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-26-CONF-E-TOR")
        assert meta is not None
        assert "CONF" in meta.extra["game_key"]
        assert "E" in meta.extra["game_key"]
        assert "TOR" in meta.extra["game_key"]


class TestParseDivision:
    def test_atlantic(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-26-DIV-ATL-BOS")
        assert meta is not None
        assert meta.contract_type == "division"
        assert meta.extra["team"] == "BOS"
        assert meta.extra["division"] == "ATL"
        assert meta.extra["season"] == 2026

    def test_metropolitan(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-26-DIV-MET-NYR")
        assert meta is not None
        assert meta.extra["division"] == "MET"

    def test_central(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-26-DIV-CEN-COL")
        assert meta is not None
        assert meta.extra["division"] == "CEN"

    def test_pacific(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-26-DIV-PAC-EDM")
        assert meta is not None
        assert meta.extra["division"] == "PAC"

    def test_game_key_format(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHL-26-DIV-ATL-TOR")
        assert meta is not None
        assert "DIV" in meta.extra["game_key"]
        assert "ATL" in meta.extra["game_key"]
        assert "TOR" in meta.extra["game_key"]


class TestParseUnknown:
    def test_unknown_returns_none(self, parser: NHLContractParser) -> None:
        assert parser.parse("KXNHLGAME-26JAN15BOSTOR-UNKNOWN-BOS") is None

    def test_non_nhl_prefix_returns_none(self, parser: NHLContractParser) -> None:
        assert parser.parse("KXNFL-26-WIN-KC") is None

    def test_empty_returns_none(self, parser: NHLContractParser) -> None:
        assert parser.parse("") is None

    def test_totally_invalid_returns_none(self, parser: NHLContractParser) -> None:
        assert parser.parse("NOT-A-CONTRACT") is None


class TestParserOrdering:
    """Verify specificity ordering — more specific patterns match before less specific."""

    def test_conf_before_cup(self, parser: NHLContractParser) -> None:
        """KXNHL-26-CONF-E-BOS should parse as conference, not stanley_cup."""
        meta = parser.parse("KXNHL-26-CONF-E-BOS")
        assert meta is not None
        assert meta.contract_type == "conference"

    def test_div_before_cup(self, parser: NHLContractParser) -> None:
        """KXNHL-26-DIV-ATL-BOS should parse as division, not stanley_cup."""
        meta = parser.parse("KXNHL-26-DIV-ATL-BOS")
        assert meta is not None
        assert meta.contract_type == "division"

    def test_puck_line_before_moneyline(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-PL-BOS-1.5")
        assert meta is not None
        assert meta.contract_type == "puck_line"

    def test_total_before_moneyline(self, parser: NHLContractParser) -> None:
        meta = parser.parse("KXNHLGAME-26JAN15BOSTOR-TOTAL-O6.5")
        assert meta is not None
        assert meta.contract_type == "total"
