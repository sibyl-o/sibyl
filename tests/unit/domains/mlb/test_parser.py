"""Tests for MLB contract parser."""

from __future__ import annotations

import pytest

from sibyl.domains.mlb.parser import MLBContractParser


@pytest.fixture
def parser() -> MLBContractParser:
    return MLBContractParser()


class TestCanHandle:
    def test_win_contract(self, parser: MLBContractParser) -> None:
        assert parser.can_handle("KXMLB-26-WIN-NYY")

    def test_spread_contract(self, parser: MLBContractParser) -> None:
        assert parser.can_handle("KXMLB-26-SPREAD-LAD-1.5")

    def test_total_contract(self, parser: MLBContractParser) -> None:
        assert parser.can_handle("KXMLB-26-TOTAL-O8.5")

    def test_world_series_contract(self, parser: MLBContractParser) -> None:
        assert parser.can_handle("KXMLB-26-WS-NYY")

    def test_pennant_contract(self, parser: MLBContractParser) -> None:
        assert parser.can_handle("KXMLB-26-PENNANT-AL-HOU")

    def test_division_contract(self, parser: MLBContractParser) -> None:
        assert parser.can_handle("KXMLB-26-DIV-ALE-NYY")

    def test_case_insensitive(self, parser: MLBContractParser) -> None:
        assert parser.can_handle("kxmlb-26-win-nyy")

    def test_nfl_rejected(self, parser: MLBContractParser) -> None:
        assert not parser.can_handle("KXNFL-26-WIN-KC")

    def test_crypto_rejected(self, parser: MLBContractParser) -> None:
        assert not parser.can_handle("KXBTC-260215-T95000")

    def test_economics_rejected(self, parser: MLBContractParser) -> None:
        assert not parser.can_handle("KXCPI-26FEB")

    def test_empty_string(self, parser: MLBContractParser) -> None:
        assert not parser.can_handle("")

    def test_partial_prefix_rejected(self, parser: MLBContractParser) -> None:
        assert not parser.can_handle("KXML-26-WIN-NYY")


class TestParseWin:
    def test_basic_win(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-WIN-NYY")
        assert meta is not None
        assert meta.domain == "mlb"
        assert meta.contract_type == "win"
        assert meta.extra["team"] == "NYY"
        assert meta.extra["season"] == 2026
        assert meta.extra["game_key"] == "2026-WIN-NYY"

    def test_win_two_char_team(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-WIN-SF")
        assert meta is not None
        assert meta.extra["team"] == "SFG"  # Kalshi SF → BR code (P0-3a normalization)

    def test_win_team_uppercase_normalized(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-WIN-lad")
        assert meta is not None
        assert meta.extra["team"] == "LAD"

    def test_win_raw_id_preserved(self, parser: MLBContractParser) -> None:
        contract_id = "KXMLB-26-WIN-BOS"
        meta = parser.parse(contract_id)
        assert meta is not None
        assert meta.raw_id == contract_id

    def test_win_year_2025(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-25-WIN-ATL")
        assert meta is not None
        assert meta.extra["season"] == 2025


class TestParseSpread:
    def test_basic_spread_positive(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-SPREAD-LAD-1.5")
        assert meta is not None
        assert meta.domain == "mlb"
        assert meta.contract_type == "spread"
        assert meta.extra["team"] == "LAD"
        assert meta.extra["season"] == 2026
        assert meta.extra["line"] == pytest.approx(1.5)

    def test_spread_negative_line(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-SPREAD-NYY--1.5")
        assert meta is not None
        assert meta.extra["line"] == pytest.approx(-1.5)

    def test_spread_integer_line(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-SPREAD-HOU-2")
        assert meta is not None
        assert meta.extra["line"] == pytest.approx(2.0)

    def test_spread_game_key_includes_line(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-SPREAD-BOS-1.5")
        assert meta is not None
        assert "1.5" in meta.extra["game_key"]
        assert "BOS" in meta.extra["game_key"]

    def test_spread_two_char_team(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-SPREAD-SF-1.5")
        assert meta is not None
        assert meta.extra["team"] == "SFG"  # Kalshi SF → BR code (P0-3a normalization)


class TestParseTotal:
    def test_total_over(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-TOTAL-O8.5")
        assert meta is not None
        assert meta.domain == "mlb"
        assert meta.contract_type == "total"
        assert meta.extra["direction"] == "over"
        assert meta.extra["line"] == pytest.approx(8.5)
        assert meta.extra["season"] == 2026

    def test_total_under(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-TOTAL-U7.0")
        assert meta is not None
        assert meta.extra["direction"] == "under"
        assert meta.extra["line"] == pytest.approx(7.0)

    def test_total_lowercase_direction(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-TOTAL-o9.0")
        assert meta is not None
        assert meta.extra["direction"] == "over"

    def test_total_integer_line(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-TOTAL-O9")
        assert meta is not None
        assert meta.extra["line"] == pytest.approx(9.0)

    def test_total_game_key_format(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-TOTAL-O8.5")
        assert meta is not None
        assert "O" in meta.extra["game_key"]
        assert "8.5" in meta.extra["game_key"]


class TestParseWorldSeries:
    def test_world_series_basic(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-WS-NYY")
        assert meta is not None
        assert meta.domain == "mlb"
        assert meta.contract_type == "world_series"
        assert meta.extra["team"] == "NYY"
        assert meta.extra["season"] == 2026
        assert meta.extra["game_key"] == "2026-WS-NYY"

    def test_world_series_two_char_team(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-WS-SF")
        assert meta is not None
        assert meta.extra["team"] == "SFG"  # Kalshi SF → BR code (P0-3a normalization)

    def test_world_series_year(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-25-WS-LAD")
        assert meta is not None
        assert meta.extra["season"] == 2025

    # --- Short-form World Series (Kalshi actual format) ---

    def test_world_series_short_form(self, parser: MLBContractParser) -> None:
        """Kalshi uses KXMLB-26-CLE (no WS segment) for World Series."""
        meta = parser.parse("KXMLB-26-CLE")
        assert meta is not None
        assert meta.domain == "mlb"
        assert meta.contract_type == "world_series"
        assert meta.extra["team"] == "CLE"
        assert meta.extra["season"] == 2026
        assert meta.extra["game_key"] == "2026-WS-CLE"

    def test_world_series_short_form_two_char(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-SF")
        assert meta is not None
        assert meta.contract_type == "world_series"
        assert meta.extra["team"] == "SFG"  # Kalshi SF → BR code (P0-3a normalization)

    def test_world_series_short_form_lowercase(self, parser: MLBContractParser) -> None:
        meta = parser.parse("kxmlb-26-nyy")
        assert meta is not None
        assert meta.contract_type == "world_series"
        assert meta.extra["team"] == "NYY"

    def test_world_series_short_form_same_game_key_as_long(self, parser: MLBContractParser) -> None:
        """Short and long forms produce the same game_key for dedup."""
        short = parser.parse("KXMLB-26-BOS")
        long = parser.parse("KXMLB-26-WS-BOS")
        assert short is not None and long is not None
        assert short.extra["game_key"] == long.extra["game_key"]


class TestParsePennant:
    def test_pennant_al(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-PENNANT-AL-HOU")
        assert meta is not None
        assert meta.domain == "mlb"
        assert meta.contract_type == "pennant"
        assert meta.extra["team"] == "HOU"
        assert meta.extra["league"] == "AL"
        assert meta.extra["season"] == 2026

    def test_pennant_nl(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-PENNANT-NL-LAD")
        assert meta is not None
        assert meta.extra["league"] == "NL"
        assert meta.extra["team"] == "LAD"

    def test_pennant_game_key_format(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-PENNANT-AL-NYY")
        assert meta is not None
        assert "PENNANT" in meta.extra["game_key"]
        assert "AL" in meta.extra["game_key"]
        assert "NYY" in meta.extra["game_key"]

    def test_pennant_two_char_team(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-PENNANT-NL-SF")
        assert meta is not None
        assert meta.extra["team"] == "SFG"  # Kalshi SF → BR code (P0-3a normalization)


class TestParseDivision:
    def test_division_ale(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-DIV-ALE-NYY")
        assert meta is not None
        assert meta.domain == "mlb"
        assert meta.contract_type == "division"
        assert meta.extra["team"] == "NYY"
        assert meta.extra["division"] == "ALE"
        assert meta.extra["season"] == 2026

    def test_division_nlw(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-DIV-NLW-LAD")
        assert meta is not None
        assert meta.extra["division"] == "NLW"
        assert meta.extra["team"] == "LAD"

    def test_division_alc(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-DIV-ALC-MIN")
        assert meta is not None
        assert meta.extra["division"] == "ALC"

    def test_division_game_key_format(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-DIV-ALE-BOS")
        assert meta is not None
        assert "DIV" in meta.extra["game_key"]
        assert "ALE" in meta.extra["game_key"]
        assert "BOS" in meta.extra["game_key"]

    def test_division_two_char_team(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-DIV-NLW-SF")
        assert meta is not None
        assert meta.extra["team"] == "SFG"  # Kalshi SF → BR code (P0-3a normalization)


class TestParseUnknown:
    def test_unknown_contract_type_returns_none(self, parser: MLBContractParser) -> None:
        # Has KXMLB prefix but unknown pattern
        assert parser.parse("KXMLB-26-UNKNOWN-NYY") is None

    def test_missing_team_returns_none(self, parser: MLBContractParser) -> None:
        assert parser.parse("KXMLB-26-WIN-") is None

    def test_non_mlb_prefix_returns_none(self, parser: MLBContractParser) -> None:
        assert parser.parse("KXNFL-26-WIN-KC") is None

    def test_empty_returns_none(self, parser: MLBContractParser) -> None:
        assert parser.parse("") is None

    def test_totally_invalid_returns_none(self, parser: MLBContractParser) -> None:
        assert parser.parse("NOT-A-CONTRACT") is None

    def test_pennant_invalid_league_returns_none(self, parser: MLBContractParser) -> None:
        # Only AL and NL are valid leagues
        assert parser.parse("KXMLB-26-PENNANT-NX-NYY") is None


class TestGameMoneylineStartUtc:
    """KXMLBGAME encodes first pitch in ET; the parser resolves a FULL UTC start
    (game_start_utc), fixing the old game_time_utc field that stored raw ET as if
    it were UTC (a ~4-5h error) and dropped the date rollover of a late game."""

    def test_afternoon_edt_no_rollover(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLBGAME-26JUL121410LAAMIN-LAA")
        assert meta is not None
        # 14:10 ET (EDT, UTC-4) Jul 12 → 18:10 UTC, same calendar day.
        assert meta.extra["game_start_utc"] == "2026-07-12T18:10:00+00:00"

    def test_late_game_rolls_to_next_utc_day(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLBGAME-26MAY112210SFLAD-SF")
        assert meta is not None
        # 22:10 ET (EDT) May 11 → 02:10 UTC May 12: the DATE rolls forward, which the
        # old HH:MM-only value silently dropped.
        assert meta.extra["game_start_utc"] == "2026-05-12T02:10:00+00:00"

    def test_winter_est_offset(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLBGAME-26DEC101900SFLAD-SF")
        assert meta is not None
        # 19:00 ET (EST, UTC-5) Dec 10 → 00:00 UTC Dec 11 (DST-aware, +5 not +4).
        assert meta.extra["game_start_utc"] == "2026-12-11T00:00:00+00:00"

    def test_matches_canonical_guard_primitive(self, parser: MLBContractParser) -> None:
        # The scanner's start MUST equal the guard's mlb_game_start_utc so the
        # measurement guard and the opportunity scanner agree on the same instant.
        from datetime import datetime

        from sibyl.autopilot.live_secondary import mlb_game_start_utc

        contract = "KXMLBGAME-26JUL121410LAAMIN-LAA"
        meta = parser.parse(contract)
        assert meta is not None
        expected = mlb_game_start_utc(contract)
        assert expected is not None
        assert datetime.fromisoformat(meta.extra["game_start_utc"]) == expected


class TestKalshiToBRNormalization:
    """P0-3a: Kalshi tickers use 7 team codes that differ from the
    Baseball-Reference codes every DB frame is keyed by. The parser is the
    normalization boundary — every emitted team field speaks BR, so the
    (game_date, home, away) joins can't miss on vocabulary."""

    def test_game_moneyline_normalizes_all_team_fields(self, parser: MLBContractParser) -> None:
        # away=SD (Kalshi) → SDP; home=MIA unchanged; YES-side team SD → SDP.
        meta = parser.parse("KXMLBGAME-26JUL242010SDMIA-SD")
        assert meta is not None
        assert meta.extra["away_team"] == "SDP"
        assert meta.extra["home_team"] == "MIA"
        assert meta.extra["team"] == "SDP"
        assert meta.extra["is_home"] is False

    def test_game_moneyline_alias_home_side(self, parser: MLBContractParser) -> None:
        # AZ@WSH — BOTH sides aliased (ARI@WSN), YES on the home side.
        meta = parser.parse("KXMLBGAME-26JUL241905AZWSH-WSH")
        assert meta is not None
        assert meta.extra["away_team"] == "ARI"
        assert meta.extra["home_team"] == "WSN"
        assert meta.extra["team"] == "WSN"
        assert meta.extra["is_home"] is True

    def test_legacy_win_futures_normalized(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLB-26-WIN-KC")
        assert meta is not None
        assert meta.extra["team"] == "KCR"

    def test_non_alias_codes_pass_through(self, parser: MLBContractParser) -> None:
        meta = parser.parse("KXMLBGAME-26JUL241905BOSNYY-NYY")
        assert meta is not None
        assert meta.extra["away_team"] == "BOS"
        assert meta.extra["home_team"] == "NYY"
        assert meta.extra["team"] == "NYY"

    def test_all_seven_aliases_map_into_team_map_vocabulary(self) -> None:
        from sibyl.domains.mlb.data.fetcher import TEAM_MAP
        from sibyl.domains.mlb.parser import _KALSHI_TO_BR

        db_codes = set(TEAM_MAP.values())
        assert len(_KALSHI_TO_BR) == 7
        for kalshi, br in _KALSHI_TO_BR.items():
            assert br in db_codes, f"{kalshi}->{br}: not a TEAM_MAP code"
            assert kalshi not in db_codes, (
                f"{kalshi} IS a TEAM_MAP code — aliasing it would corrupt a legitimate BR code"
            )
