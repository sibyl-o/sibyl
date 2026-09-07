from __future__ import annotations

import pytest

from sibyl.domains.nfl_props.parser import (
    NFLPropsContractParser,
    event_ticker_season,
    parse_prop_ticker,
)
from sibyl.domains.nfl_props.series import load_series

SERIES = load_series()


@pytest.mark.parametrize(
    "event_ticker,expected",
    [
        ("KXNFLREC-25NOV30MINSEA", 2025),
        ("KXNFLPASSYDS-26JAN11SFLAR", 2025),  # January belongs to the previous autumn's season
        ("KXNFLPASSYDS-27FEB08KCSF", 2026),  # Super Bowl: February, same rule
        ("KXNFLPASSYDS-26SEP10SFLAR", 2026),
        ("kxnflrec-25nov30minsea", 2025),  # case-insensitive, like parse_prop_ticker
        ("KXNFLFOO-25NOV30MINSEA", 2025),  # series prefix NOT validated (caller scoped it)
        ("KXNFLREC-25XYZ30MINSEA", None),  # unknown month token
        ("KXNFLREC-25FEB31ZZZZ", None),  # impossible date AND a non-team blob
        ("KXNFLREC-25NOV30ZZZZ", None),  # not a canonical AWAYHOME split
        ("KXNFLREC-25FEB31MINSEA", None),  # Feb 31 is not a date
        ("KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350", None),  # a MARKET ticker is not an event
        ("garbage", None),
    ],
)
def test_event_ticker_season(event_ticker: str, expected: int | None) -> None:
    assert event_ticker_season(event_ticker) == expected


def test_event_and_market_parsers_share_one_season_rule() -> None:
    # The backfill's exit code depends on the two never disagreeing.
    for ticker in (
        "KXNFLPASSYDS-26JAN11SFLAR-SFBPURDY13-350",
        "KXNFLPASSYDS-27FEB08KCSF-KCPMAHOMES15-300",  # Super Bowl: February → 2026
        "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
    ):
        t = parse_prop_ticker(ticker, SERIES)
        assert t is not None
        assert event_ticker_season(t.event_ticker) == t.season
    # …including on the calendar guard: an impossible date is refused by BOTH.
    assert parse_prop_ticker("KXNFLPASSYDS-26FEB31SFLAR-SFBPURDY13-350", SERIES) is None
    assert event_ticker_season("KXNFLPASSYDS-26FEB31SFLAR") is None


@pytest.mark.parametrize(
    "ticker,expected",
    [
        (
            "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350",
            dict(
                series="KXNFLPASSYDS",
                stat="passing_yards",
                season=2026,
                game_date="2026-09-10",
                away_team="SF",
                home_team="LAR",
                team="SF",
                initial="B",
                surname="PURDY",
                jersey=13,
                floor_strike=349.5,
                event_ticker="KXNFLPASSYDS-26SEP10SFLAR",
                game_key="2026-SEP10-SFLAR",
                player_key="SFBPURDY13",
            ),
        ),
        (
            "KXNFLREC-26SEP10SFLAR-SFMEVANS5-9",
            dict(
                series="KXNFLREC",
                stat="receptions",
                team="SF",
                surname="EVANS",
                jersey=5,
                floor_strike=8.5,
            ),
        ),
        (
            "KXNFLTD-26SEP09NESEA-SEAKWALKER9-2",
            dict(
                series="KXNFLTD",
                stat="touchdowns",
                away_team="NE",
                home_team="SEA",
                team="SEA",
                surname="WALKER",
                jersey=9,
                floor_strike=1.5,
            ),
        ),
        (
            "KXNFLANYTD-25DEC07CHIGB-GBJLOVE10-1",
            dict(
                series="KXNFLANYTD",
                season=2025,
                away_team="CHI",
                home_team="GB",
                team="GB",
                floor_strike=0.5,
            ),
        ),
        (
            # Kalshi codes JAC/WSH are NOT in nflreadr's VALID_TEAMS (JAX/WAS) — must still parse
            "KXNFLRSHYDS-26SEP14WSHJAC-JACTETIENNE1-70",
            dict(
                series="KXNFLRSHYDS",
                away_team="WSH",
                home_team="JAC",
                team="JAC",
                surname="ETIENNE",
                jersey=1,
                floor_strike=69.5,
            ),
        ),
        (
            # Jan/Feb tickers belong to the PREVIOUS NFL season (playoffs / Super Bowl):
            # calendar year 2026, NFL season 2025 — the roster + stats lookups key on 2025
            "KXNFLPASSYDS-26JAN25LASEA-SEASDARNOLD14-250",
            dict(
                series="KXNFLPASSYDS",
                season=2025,
                game_date="2026-01-25",
                game_key="2026-JAN25-LASEA",
                away_team="LA",
                home_team="SEA",
                team="SEA",
                surname="DARNOLD",
                jersey=14,
            ),
        ),
    ],
)
def test_parse_prop_ticker_grammar(ticker: str, expected: dict) -> None:
    t = parse_prop_ticker(ticker, SERIES)
    assert t is not None, ticker
    for k, v in expected.items():
        assert getattr(t, k) == v, (k, getattr(t, k), v)


@pytest.mark.parametrize(
    "ticker",
    [
        "KXNFLGAME-26SEP10SFLAR-SF",  # a game moneyline is NOT a prop
        "KXNFLPASSYDS-26SEP10SFLAR",  # event ticker, no player/rung
        "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13",  # no rung
        "KXNFLPASSYDS-26SEP10ZZQQ-ZZBPURDY13-350",  # unknown teams
        "KXNFLLONGREC-26SEP10SFLAR-SFMEVANS5-40",  # series not in the allow-list
    ],
)
def test_parse_prop_ticker_rejects(ticker: str) -> None:
    assert parse_prop_ticker(ticker, SERIES) is None


def test_contract_parser_metadata_shape() -> None:
    p = NFLPropsContractParser()
    cid = "KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350"
    assert p.can_handle(cid)
    assert not p.can_handle("KXNFLGAME-26SEP10SFLAR-SF")
    md = p.parse(cid)
    assert md is not None
    assert md.domain == "nfl_props" and md.contract_type == "player_prop" and md.raw_id == cid
    for key in (
        "series",
        "stat",
        "season",
        "game_date",
        "away_team",
        "home_team",
        "game_key",
        "team",
        "team_ambiguous",
        "initial",
        "surname",
        "jersey",
        "rung",
        "floor_strike",
        "strike_type",
        "event_ticker",
        "player_key",
    ):
        assert key in md.extra, key
    assert md.extra["strike_type"] == "greater"
    assert md.extra["rung"] == 350.0


def test_team_ambiguity_flagged_for_la_vs_lac() -> None:
    """'LA' is a prefix of 'LAC': the token could be LA+CJHERBERT or LAC+JHERBERT.
    The parser must not guess silently — prefer the longer code and flag it."""
    t = parse_prop_ticker("KXNFLPASSYDS-26SEP14LALAC-LACJHERBERT10-250", SERIES)
    assert t is not None
    assert t.team == "LAC" and t.team_ambiguous is True
