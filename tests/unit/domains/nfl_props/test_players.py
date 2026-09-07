from __future__ import annotations

import pytest

from sibyl.domains.nfl_props.parser import parse_prop_ticker
from sibyl.domains.nfl_props.players import PlayerResolver, match_roster_rows
from sibyl.domains.nfl_props.series import load_series

SERIES = load_series()
ROWS_SF = [  # verified on gmk 2026-08-29
    {
        "team": "SF",
        "jersey_number": 13,
        "last_name": "Purdy",
        "gsis_id": "00-0037834",
        "position": "QB",
        "full_name": "Brock Purdy",
    },
    {
        "team": "SF",
        "jersey_number": 23,
        "last_name": "McCaffrey",
        "gsis_id": "00-0033280",
        "position": "RB",
        "full_name": "Christian McCaffrey",
    },
    {
        "team": "SF",
        "jersey_number": 5,
        "last_name": "Evans",
        "gsis_id": "00-0031408",
        "position": "WR",
        "full_name": "Mike Evans",
    },
]


def test_match_by_surname_and_jersey() -> None:
    assert match_roster_rows(ROWS_SF, surname="PURDY", jersey=13, initial="B") == ["00-0037834"]


def test_match_surname_normalises_case_and_punctuation() -> None:
    rows = [
        {
            "team": "SF",
            "jersey_number": 19,
            "last_name": "Samuel Sr.",
            "gsis_id": "00-0036X",
            "position": "WR",
            "full_name": "Deebo Samuel Sr.",
        }
    ]
    assert match_roster_rows(rows, surname="SAMUEL", jersey=19, initial="D") == ["00-0036X"]


def test_surname_prefix_does_not_match() -> None:
    rows = [
        {
            "team": "SF",
            "jersey_number": 10,
            "last_name": "Williams",
            "gsis_id": "00-W",
            "position": "WR",
            "full_name": "Ricky Williams",
        }
    ]
    assert match_roster_rows(rows, surname="WILL", jersey=10, initial="R") == []


def test_jersey_compared_as_string_so_text_columns_work() -> None:
    rows = [
        {
            "team": "SF",
            "jersey_number": "13",
            "last_name": "Purdy",
            "gsis_id": "00-0037834",
            "position": "QB",
            "full_name": "Brock Purdy",
        }
    ]
    assert match_roster_rows(rows, surname="PURDY", jersey=13, initial="B") == ["00-0037834"]


def test_missing_full_name_rejected_when_initial_known() -> None:
    rows = [
        {
            "team": "SF",
            "jersey_number": 13,
            "last_name": "Purdy",
            "gsis_id": "00-0037834",
            "position": "QB",
            "full_name": None,
        }
    ]
    assert match_roster_rows(rows, surname="PURDY", jersey=13, initial="B") == []


def test_no_match_on_wrong_jersey_even_if_surname_matches() -> None:
    assert match_roster_rows(ROWS_SF, surname="PURDY", jersey=12, initial="B") == []


def test_ambiguous_returns_all_candidates() -> None:
    rows = ROWS_SF + [
        {
            "team": "SF",
            "jersey_number": 13,
            "last_name": "Purdy",
            "gsis_id": "00-DUP",
            "position": "WR",
            "full_name": "Bob Purdy",
        }
    ]
    assert sorted(match_roster_rows(rows, surname="PURDY", jersey=13, initial="B")) == [
        "00-0037834",
        "00-DUP",
    ]


class FakeDb:
    def __init__(self, rows):
        self.rows = rows
        self.queries = []

    def fetch_all_dicts(self, query, params=None):
        self.queries.append((query, params))
        return self.rows


def test_resolver_ok_and_reasons() -> None:
    t = parse_prop_ticker("KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350", SERIES)
    r = PlayerResolver(FakeDb(ROWS_SF))
    assert r.resolve(t) == "00-0037834" and r.last_reason == "ok"
    r2 = PlayerResolver(FakeDb([]))
    assert r2.resolve(t) is None and r2.last_reason == "no_match"


def test_resolver_team_ambiguous_tries_both_teams() -> None:
    t = parse_prop_ticker("KXNFLPASSYDS-26SEP14LALAC-LACJHERBERT10-250", SERIES)
    db = FakeDb(
        [
            {
                "team": "LAC",
                "jersey_number": 10,
                "last_name": "Herbert",
                "gsis_id": "00-0036971",
                "position": "QB",
                "full_name": "Justin Herbert",
            }
        ]
    )
    r = PlayerResolver(db)
    assert r.resolve(t) == "00-0036971"
    teams_queried = {p[1] for _, p in db.queries}
    assert teams_queried >= {"LAC", "LA"}


@pytest.mark.parametrize(
    "raw,key",
    [
        ("Samuel Sr.", "SAMUEL"),
        ("Walker III", "WALKER"),
        ("Lee V", "LEE"),
        ("Jones IV", "JONES"),
        ("Petrov", "PETROV"),
        ("Ivanov", "IVANOV"),
        ("Levi", "LEVI"),
        ("Van Der Vaart", "VANDERVAART"),
        (None, ""),
    ],
)
def test_surname_key_strips_suffix_only_at_word_boundary(raw, key):
    from sibyl.domains.nfl_props.players import _surname_key

    assert _surname_key(raw) == key


def test_match_walker_iii_matches_ticker_surname():
    rows = [
        {
            "team": "SEA",
            "jersey_number": 9,
            "last_name": "Walker III",
            "gsis_id": "00-W3",
            "position": "RB",
            "full_name": "Kenneth Walker III",
        }
    ]
    assert match_roster_rows(rows, surname="WALKER", jersey=9, initial="K") == ["00-W3"]
