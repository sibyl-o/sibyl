from contextlib import contextmanager
from datetime import UTC, datetime

import httpx
import pytest

from sibyl.domains.nfl.ingestion.odds_props import BudgetExhausted, CreditBudget, parse_prop_lines

EVENT = {
    "id": "abc123",
    "commence_time": "2026-09-10T00:20:00Z",
    "home_team": "Los Angeles Rams",
    "away_team": "San Francisco 49ers",
    "bookmakers": [
        {
            "key": "draftkings",
            "markets": [
                {
                    "key": "player_pass_yds",
                    "outcomes": [
                        {
                            "name": "Over",
                            "description": "Brock Purdy",
                            "price": -114,
                            "point": 249.5,
                        },
                        {
                            "name": "Under",
                            "description": "Brock Purdy",
                            "price": -114,
                            "point": 249.5,
                        },
                        {
                            "name": "Over",
                            "description": "Matthew Stafford",
                            "price": -110,
                            "point": 262.5,
                        },
                        {
                            "name": "Under",
                            "description": "Matthew Stafford",
                            "price": -118,
                            "point": 262.5,
                        },
                    ],
                }
            ],
        },
        {
            "key": "fanduel",
            "markets": [
                {
                    "key": "player_pass_yds",
                    "outcomes": [
                        {
                            "name": "Over",
                            "description": "Brock Purdy",
                            "price": -112,
                            "point": 250.5,
                        },
                        {
                            "name": "Under",
                            "description": "Brock Purdy",
                            "price": -116,
                            "point": 250.5,
                        },
                    ],
                }
            ],
        },
    ],
}


def test_parse_prop_lines_pairs_over_under_per_book_and_player():
    rows = parse_prop_lines(
        EVENT, captured_at=datetime(2026, 9, 9, 22, tzinfo=UTC), source="live", stat="passing_yards"
    )
    key = {(r.bookmaker, r.player_name, r.line): (r.over_price, r.under_price) for r in rows}
    assert key[("draftkings", "Brock Purdy", 249.5)] == (-114, -114)
    assert key[("fanduel", "Brock Purdy", 250.5)] == (-112, -116)
    assert key[("draftkings", "Matthew Stafford", 262.5)] == (-110, -118)
    assert all(r.event_id == "abc123" and r.stat == "passing_yards" for r in rows)


def test_parse_prop_lines_drops_unpaired_outcomes():
    ev = {
        "id": "x",
        "bookmakers": [
            {
                "key": "dk",
                "markets": [
                    {
                        "key": "player_pass_yds",
                        "outcomes": [
                            {"name": "Over", "description": "A B", "price": -110, "point": 200.5}
                        ],
                    }
                ],
            }
        ],
    }
    assert (
        parse_prop_lines(ev, captured_at=datetime.now(UTC), source="live", stat="passing_yards")
        == []
    )


def test_credit_budget_hard_cap():
    b = CreditBudget(hard_cap=30)
    b.charge(10)
    b.charge(10)
    b.charge(10)
    with pytest.raises(BudgetExhausted):
        b.charge(1)
    assert b.spent == 30


def test_credit_budget_reconciles_down_from_header():
    from sibyl.domains.nfl.ingestion.odds_props import CreditBudget

    b = CreditBudget(hard_cap=100, initial_remaining=1000)
    b.charge(10)
    b.reconcile("970")  # venue says 30 were spent, we thought 10 → budget corrected DOWN
    assert b.spent == 30


def test_american_to_prob_and_devig():
    from sibyl.domains.nfl.ingestion.odds_props import american_to_prob, devig_over

    assert abs(american_to_prob(-110) - 110 / 210) < 1e-9
    assert abs(american_to_prob(+150) - 100 / 250) < 1e-9
    assert abs(devig_over(-110, -110) - 0.5) < 1e-9
    assert devig_over(-130, +110) > 0.5


# ---------------------------------------------------------------------------
# Beyond the brief: unicode-minus guard, CreditBudget.reconcile hard-cap
# violation, write_odds_lines, enrich_lines (game_key + gsis_id), and
# fetch_event_props against a MockTransport (URL/params/charge-after-success/
# no-charge-on-error/reconcile).
# ---------------------------------------------------------------------------


def test_american_to_prob_handles_unicode_minus():
    from sibyl.domains.nfl.ingestion.odds_props import american_to_prob

    # The Odds API's own docs and some upstream feeds render odds with U+2212
    # MINUS SIGN rather than ASCII hyphen; int() alone would raise on this input.
    assert american_to_prob("\u2212110") == pytest.approx(american_to_prob(-110))
    assert american_to_prob("\u2212110") == pytest.approx(110 / 210)


def test_credit_budget_reconcile_over_cap_raises():
    b = CreditBudget(hard_cap=20, initial_remaining=100)
    b.charge(10)
    with pytest.raises(BudgetExhausted):
        b.reconcile("70")  # venue says 30 spent > hard_cap 20


def test_credit_budget_reconcile_noop_without_initial_remaining():
    b = CreditBudget(hard_cap=20)
    b.charge(10)
    b.reconcile("5")  # no initial_remaining recorded -> nothing to compare against
    assert b.spent == 10


def test_credit_budget_reconcile_ignores_garbage_header():
    b = CreditBudget(hard_cap=20, initial_remaining=100)
    b.charge(10)
    b.reconcile("not-a-number")
    assert b.spent == 10


# ---------------------------------------------------------------------------
# write_odds_lines / resolve_odds_player / enrich_lines fakes
# ---------------------------------------------------------------------------


class _Cur:
    def __init__(self, sink: list) -> None:
        self.sink = sink

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.sink.append((sql, params))


class _Conn:
    def __init__(self, sink: list) -> None:
        self.sink = sink
        self.committed = False

    def cursor(self):
        return _Cur(self.sink)

    def commit(self):
        self.committed = True


class FakeDb:
    """Minimal SibylDatabase double: get_connection() for writes, fetch_all_dicts() for reads."""

    def __init__(self, roster_rows: dict[tuple[int, str], list[dict]] | None = None) -> None:
        self.sql: list = []
        self.conn = _Conn(self.sql)
        self._roster_rows = roster_rows or {}

    @contextmanager
    def get_connection(self):
        yield self.conn

    def fetch_all_dicts(self, query, params=None):
        season, team = params
        return self._roster_rows.get((season, team), [])


def test_write_odds_lines_empty_is_noop():
    from sibyl.domains.nfl.ingestion.odds_props import write_odds_lines

    db = FakeDb()
    assert write_odds_lines(db, []) == 0
    assert db.sql == []


def test_write_odds_lines_inserts_and_commits(monkeypatch):
    from sibyl.domains.nfl.ingestion import odds_props
    from sibyl.domains.nfl.ingestion.odds_props import OddsLine, write_odds_lines

    calls: list = []

    def fake_execute_values(cur, sql, rows, page_size=500):
        rows = list(rows)
        calls.append((sql, rows))

    monkeypatch.setattr(odds_props, "execute_values", fake_execute_values)
    db = FakeDb()
    rows = [
        OddsLine(
            captured_at=datetime(2026, 9, 9, 22, tzinfo=UTC),
            event_id="abc123",
            player_name="Brock Purdy",
            stat="passing_yards",
            bookmaker="draftkings",
            line=249.5,
            over_price=-114,
            under_price=-114,
            source="live",
            game_key="2026-SEP10-SFLAR",
            gsis_id="00-0037834",
        )
    ]
    n = write_odds_lines(db, rows)
    assert n == 1
    assert db.conn.committed is True
    assert len(calls) == 1
    sql, values = calls[0]
    assert "game_key" in sql and "gsis_id" in sql
    assert values == [
        (
            datetime(2026, 9, 9, 22, tzinfo=UTC),
            "abc123",
            "Brock Purdy",
            "passing_yards",
            "draftkings",
            249.5,
            -114,
            -114,
            "live",
            "2026-SEP10-SFLAR",
            "00-0037834",
        )
    ]


def test_resolve_odds_player_exact_match():
    from sibyl.domains.nfl.ingestion.odds_props import resolve_odds_player

    db = FakeDb({(2026, "SF"): [{"gsis_id": "00-0037834", "full_name": "Brock Purdy"}]})
    assert (
        resolve_odds_player(db, season=2026, team_db="SF", player_name="Brock Purdy")
        == "00-0037834"
    )


def test_resolve_odds_player_no_match_returns_none():
    from sibyl.domains.nfl.ingestion.odds_props import resolve_odds_player

    db = FakeDb({(2026, "SF"): [{"gsis_id": "00-0037834", "full_name": "Brock Purdy"}]})
    assert resolve_odds_player(db, season=2026, team_db="SF", player_name="Nobody Here") is None


def test_enrich_lines_computes_game_key_in_america_new_york():
    from sibyl.domains.nfl.ingestion.odds_props import OddsLine, enrich_lines

    event = {
        "id": "evt1",
        "commence_time": "2026-09-11T00:20:00Z",
        "home_team": "Los Angeles Rams",
        "away_team": "San Francisco 49ers",
    }
    rows = [
        OddsLine(
            captured_at=datetime(2026, 9, 9, 22, tzinfo=UTC),
            event_id="evt1",
            player_name="Brock Purdy",
            stat="passing_yards",
            bookmaker="draftkings",
            line=249.5,
            over_price=-114,
            under_price=-114,
            source="live",
        )
    ]
    db = FakeDb({(2026, "SF"): [{"gsis_id": "00-0037834", "full_name": "Brock Purdy"}]})
    enriched = enrich_lines(rows, event=event, db=db, season=2026)
    assert len(enriched) == 1
    assert enriched[0].game_key == "2026-SEP10-SFLAR"
    assert enriched[0].gsis_id == "00-0037834"


def test_enrich_lines_unresolved_player_keeps_gsis_id_none_and_is_still_written():
    from sibyl.domains.nfl.ingestion.odds_props import OddsLine, enrich_lines

    event = {
        "id": "evt1",
        "commence_time": "2026-09-11T00:20:00Z",
        "home_team": "Los Angeles Rams",
        "away_team": "San Francisco 49ers",
    }
    rows = [
        OddsLine(
            captured_at=datetime(2026, 9, 9, 22, tzinfo=UTC),
            event_id="evt1",
            player_name="Some Practice Squad Guy",
            stat="passing_yards",
            bookmaker="draftkings",
            line=10.5,
            over_price=-114,
            under_price=-114,
            source="live",
        )
    ]
    db = FakeDb({(2026, "SF"): [], (2026, "LA"): []})
    enriched = enrich_lines(rows, event=event, db=db, season=2026)
    assert len(enriched) == 1
    assert enriched[0].gsis_id is None
    assert enriched[0].game_key == "2026-SEP10-SFLAR"
    # still written — an unresolved player must not be dropped
    assert enriched[0].player_name == "Some Practice Squad Guy"


def test_enrich_lines_ambiguous_across_both_teams_returns_none():
    """A name matching BOTH the home and away roster is ambiguous, not a guess."""
    from sibyl.domains.nfl.ingestion.odds_props import OddsLine, enrich_lines

    event = {
        "id": "evt1",
        "commence_time": "2026-09-11T00:20:00Z",
        "home_team": "Los Angeles Rams",
        "away_team": "San Francisco 49ers",
    }
    rows = [
        OddsLine(
            captured_at=datetime(2026, 9, 9, 22, tzinfo=UTC),
            event_id="evt1",
            player_name="Same Name",
            stat="passing_yards",
            bookmaker="draftkings",
            line=10.5,
            over_price=-114,
            under_price=-114,
            source="live",
        )
    ]
    db = FakeDb(
        {
            (2026, "SF"): [{"gsis_id": "00-0000001", "full_name": "Same Name"}],
            (2026, "LA"): [{"gsis_id": "00-0000002", "full_name": "Same Name"}],
        }
    )
    enriched = enrich_lines(rows, event=event, db=db, season=2026)
    assert enriched[0].gsis_id is None


def test_enrich_lines_missing_commence_time_leaves_game_key_none():
    from sibyl.domains.nfl.ingestion.odds_props import OddsLine, enrich_lines

    event = {"id": "evt1", "home_team": "Los Angeles Rams", "away_team": "San Francisco 49ers"}
    rows = [
        OddsLine(
            captured_at=datetime(2026, 9, 9, 22, tzinfo=UTC),
            event_id="evt1",
            player_name="Brock Purdy",
            stat="passing_yards",
            bookmaker="draftkings",
            line=249.5,
            over_price=-114,
            under_price=-114,
            source="live",
        )
    ]
    db = FakeDb()
    enriched = enrich_lines(rows, event=event, db=db, season=2026)
    assert enriched[0].game_key is None


# ---------------------------------------------------------------------------
# fetch_event_props against httpx.MockTransport — no network.
# ---------------------------------------------------------------------------


class _Cfg:
    def __init__(self):
        self.api_key = "TESTKEY"
        self.base_url = "https://api.the-odds-api.com/v4"
        self.sport = "americanfootball_nfl"


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_fetch_event_props_live_charges_markets_times_regions():
    from sibyl.domains.nfl.ingestion.odds_props import CreditBudget, fetch_event_props

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={"id": "evt1", "bookmakers": []},
            headers={"x-requests-remaining": "998"},
        )

    cfg = _Cfg()
    budget = CreditBudget(hard_cap=100, initial_remaining=1000)
    async with _client(handler) as client:
        data = await fetch_event_props(
            client,
            cfg,
            "evt1",
            markets=("player_pass_yds", "player_rush_yds"),
            regions="us",
            budget=budget,
        )

    assert data == {"id": "evt1", "bookmakers": []}
    assert seen["url"].startswith(
        "https://api.the-odds-api.com/v4/sports/americanfootball_nfl/events/evt1/odds"
    )
    assert seen["params"]["markets"] == "player_pass_yds,player_rush_yds"
    assert seen["params"]["regions"] == "us"
    assert "date" not in seen["params"]
    # live: 1 * 2 markets * 1 region = 2
    assert budget.spent == 2


async def test_fetch_event_props_historical_charges_10x_and_hits_historical_path():
    from sibyl.domains.nfl.ingestion.odds_props import CreditBudget, fetch_event_props

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={"timestamp": "2026-09-10T00:00:00Z", "data": {"id": "evt1"}},
            headers={"x-requests-remaining": "990"},
        )

    cfg = _Cfg()
    budget = CreditBudget(hard_cap=100, initial_remaining=1000)
    async with _client(handler) as client:
        data = await fetch_event_props(
            client,
            cfg,
            "evt1",
            markets=("player_pass_yds",),
            regions="us",
            budget=budget,
            date="2026-09-10T00:00:00Z",
        )

    assert data == {"id": "evt1"}  # unwrapped from the historical {"timestamp","data"} envelope
    assert "/historical/sports/americanfootball_nfl/events/evt1/odds" in seen["url"]
    assert seen["params"]["date"] == "2026-09-10T00:00:00Z"
    # historical: 10 * 1 market * 1 region = 10
    assert budget.spent == 10


async def test_fetch_event_props_charges_nothing_on_error():
    from sibyl.domains.nfl.ingestion.odds_props import CreditBudget, fetch_event_props

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "server error"})

    cfg = _Cfg()
    budget = CreditBudget(hard_cap=100, initial_remaining=1000)
    async with _client(handler) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await fetch_event_props(
                client, cfg, "evt1", markets=("player_pass_yds",), regions="us", budget=budget
            )

    assert budget.spent == 0


async def test_fetch_event_props_reconciles_budget_from_header():
    from sibyl.domains.nfl.ingestion.odds_props import CreditBudget, fetch_event_props

    def handler(request: httpx.Request) -> httpx.Response:
        # venue says only 989 remain (11 spent), though our own tariff math thinks 1
        return httpx.Response(200, json={"id": "evt1"}, headers={"x-requests-remaining": "989"})

    cfg = _Cfg()
    budget = CreditBudget(hard_cap=100, initial_remaining=1000)
    async with _client(handler) as client:
        await fetch_event_props(
            client, cfg, "evt1", markets=("player_pass_yds",), regions="us", budget=budget
        )

    assert budget.spent == 11


async def test_fetch_event_props_pre_check_raises_before_firing_the_call():
    from sibyl.domains.nfl.ingestion.odds_props import (
        BudgetExhausted,
        CreditBudget,
        fetch_event_props,
    )

    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"id": "evt1"})

    cfg = _Cfg()
    budget = CreditBudget(
        hard_cap=1
    )  # cheaper than even one live call at 1 market x 1 region... use 0 to force it
    budget.hard_cap = 0
    async with _client(handler) as client:
        with pytest.raises(BudgetExhausted):
            await fetch_event_props(
                client, cfg, "evt1", markets=("player_pass_yds",), regions="us", budget=budget
            )

    assert called is False
    assert budget.spent == 0


async def test_fetch_event_ids_for_date_hits_historical_events_endpoint():
    from sibyl.domains.nfl.ingestion.odds_props import fetch_event_ids_for_date

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"data": [{"id": "evt1"}, {"id": "evt2"}]})

    cfg = _Cfg()
    async with _client(handler) as client:
        events = await fetch_event_ids_for_date(client, cfg, "2026-09-10T00:00:00Z")

    assert events == [{"id": "evt1"}, {"id": "evt2"}]
    assert "/historical/sports/americanfootball_nfl/events" in seen["url"]


async def test_make_odds_client_returns_plain_httpx_client():
    from sibyl.domains.nfl.ingestion.odds_props import make_odds_client

    client = make_odds_client()
    try:
        assert isinstance(client, httpx.AsyncClient)
        # NEVER KalshiClient: no signing/auth attrs, no /trade-api/v2 prefix.
        assert not hasattr(client, "sign_request")
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Ruling 17: the FUNDED pull is the *_alternate ladder. Without these keys
# `parse_prop_lines` matched zero markets and the 285-QB-game spend bought [].
# ---------------------------------------------------------------------------

_ALT_EVENT = {
    "id": "alt1",
    "bookmakers": [
        {
            "key": "draftkings",
            "markets": [
                {
                    "key": "player_pass_yds_alternate",
                    "outcomes": [
                        {
                            "name": "Over",
                            "description": "Brock Purdy",
                            "price": -250,
                            "point": 174.5,
                        },
                        {
                            "name": "Under",
                            "description": "Brock Purdy",
                            "price": +190,
                            "point": 174.5,
                        },
                        {
                            "name": "Over",
                            "description": "Brock Purdy",
                            "price": -110,
                            "point": 249.5,
                        },
                        {
                            "name": "Under",
                            "description": "Brock Purdy",
                            "price": -110,
                            "point": 249.5,
                        },
                        {
                            "name": "Over",
                            "description": "Brock Purdy",
                            "price": +320,
                            "point": 324.5,
                        },
                        {
                            "name": "Under",
                            "description": "Brock Purdy",
                            "price": -420,
                            "point": 324.5,
                        },
                    ],
                }
            ],
        },
        {
            "key": "fanduel",
            "markets": [
                {
                    "key": "player_pass_yds_alternate",
                    "outcomes": [
                        {
                            "name": "Over",
                            "description": "Brock Purdy",
                            "price": -240,
                            "point": 174.5,
                        },
                        {
                            "name": "Under",
                            "description": "Brock Purdy",
                            "price": +180,
                            "point": 174.5,
                        },
                        {
                            "name": "Over",
                            "description": "Matthew Stafford",
                            "price": +105,
                            "point": 262.5,
                        },
                        {
                            "name": "Under",
                            "description": "Matthew Stafford",
                            "price": -128,
                            "point": 262.5,
                        },
                    ],
                }
            ],
        },
    ],
}


def test_market_to_stat_carries_the_funded_alternate_keys():
    from sibyl.domains.nfl.ingestion.odds_props import MARKET_TO_STAT

    assert MARKET_TO_STAT["player_pass_yds_alternate"] == "passing_yards"
    assert MARKET_TO_STAT["player_reception_yds_alternate"] == "receiving_yards"
    assert MARKET_TO_STAT["player_rush_yds_alternate"] == "rushing_yards"
    assert MARKET_TO_STAT["player_receptions_alternate"] == "receptions"
    assert MARKET_TO_STAT["player_pass_tds_alternate"] == "passing_tds"
    assert "player_anytime_td_alternate" not in MARKET_TO_STAT  # the venue has no such market
    assert len(MARKET_TO_STAT) == 11


def test_parse_prop_lines_parses_the_alternate_ladder():
    from sibyl.domains.nfl.ingestion.odds_props import new_parse_census

    census = new_parse_census()
    rows = parse_prop_lines(
        _ALT_EVENT,
        captured_at=datetime(2026, 9, 9, 22, tzinfo=UTC),
        source="historical",
        stat="passing_yards",
        census=census,
    )
    assert len(rows) == 5  # 3 dk Purdy rungs + 1 fd Purdy rung + 1 fd Stafford rung
    priced = {(r.bookmaker, r.player_name, r.line): (r.over_price, r.under_price) for r in rows}
    assert priced[("draftkings", "Brock Purdy", 174.5)] == (-250, 190)
    assert priced[("draftkings", "Brock Purdy", 249.5)] == (-110, -110)
    assert priced[("draftkings", "Brock Purdy", 324.5)] == (320, -420)
    assert priced[("fanduel", "Brock Purdy", 174.5)] == (-240, 180)
    assert priced[("fanduel", "Matthew Stafford", 262.5)] == (105, -128)
    assert all(r.stat == "passing_yards" and r.source == "historical" for r in rows)
    assert census["markets_matched"] == 2 and census["lines"] == len(rows)
    assert census["unmatched_market_keys"] == {} and census["unpaired_outcomes"] == 0


def test_parse_prop_lines_counts_an_unknown_market_key_and_warns_once(caplog):
    from sibyl.domains.nfl.ingestion.odds_props import new_parse_census

    ev = {
        "id": "x",
        "bookmakers": [
            {
                "key": "dk",
                "markets": [
                    {"key": "player_pass_yds_alt", "outcomes": []},
                    {"key": "player_pass_yds_alt", "outcomes": []},
                    {"key": "player_rush_yds_alternate", "outcomes": []},
                ],
            }
        ],
    }
    census = new_parse_census()
    with caplog.at_level("WARNING", logger="sibyl.domains.nfl.ingestion.odds_props"):
        rows = parse_prop_lines(
            ev, captured_at=datetime.now(UTC), source="live", stat="passing_yards", census=census
        )
    assert rows == []
    assert census["unmatched_market_keys"] == {
        "player_pass_yds_alt": 2,
        "player_rush_yds_alternate": 1,
    }
    assert census["markets_seen"] == 3 and census["markets_matched"] == 0
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2  # one per DISTINCT key, not one per market block
    assert "NOT IN MARKET_TO_STAT" in caplog.text and "maps to rushing_yards" in caplog.text


def test_parse_prop_lines_counts_unpaired_and_pointless_markets():
    from sibyl.domains.nfl.ingestion.odds_props import new_parse_census

    ev = {
        "id": "y",
        "bookmakers": [
            {
                "key": "dk",
                "markets": [
                    {
                        "key": "player_pass_yds_alternate",
                        "outcomes": [
                            {"name": "Over", "description": "A B", "price": -110, "point": 200.5}
                        ],
                    }
                ],
            }
        ],
    }
    census = new_parse_census()
    assert (
        parse_prop_lines(
            ev, captured_at=datetime.now(UTC), source="live", stat="passing_yards", census=census
        )
        == []
    )
    assert census["unpaired_outcomes"] == 1 and census["pointless_markets"] == 0

    td = {
        "id": "z",
        "bookmakers": [
            {
                "key": "dk",
                "markets": [
                    {
                        "key": "player_anytime_td",
                        "outcomes": [
                            {"name": "Yes", "description": "A B", "price": 120},
                            {"name": "No", "description": "A B", "price": -150},
                        ],
                    }
                ],
            }
        ],
    }
    census2 = new_parse_census()
    assert (
        parse_prop_lines(
            td, captured_at=datetime.now(UTC), source="live", stat="touchdowns", census=census2
        )
        == []
    )
    assert census2["pointless_markets"] == 1 and census2["unpaired_outcomes"] == 0


async def test_fetch_event_props_defaults_to_the_alternate_market_only():
    from sibyl.domains.nfl.ingestion.odds_props import CreditBudget, fetch_event_props

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"timestamp": "t", "data": {"id": "e", "bookmakers": []}})

    budget = CreditBudget(hard_cap=100)
    async with _client(handler) as client:
        await fetch_event_props(client, _Cfg(), "e", budget=budget, date="2025-09-07T17:00:00Z")
    assert seen["params"]["markets"] == "player_pass_yds_alternate"  # ONE market, not both
    assert budget.spent == 10  # 10 (historical) * 1 market * 1 region


# ---------------------------------------------------------------------------
# Ruling 23: the key travels as a QUERY PARAMETER, so it is inside every URL.
# ---------------------------------------------------------------------------


def test_scrub_api_key_redacts_the_value_not_the_parameter():
    from sibyl.domains.nfl.ingestion.odds_props import scrub_api_key

    url = "https://api.the-odds-api.com/v4/x?apiKey=abc123XYZ&regions=us&markets=m"
    out = scrub_api_key(url)
    assert out == "https://api.the-odds-api.com/v4/x?apiKey=***&regions=us&markets=m"
    assert "abc123XYZ" not in out


async def test_fetch_event_props_error_message_never_carries_the_key():
    from sibyl.domains.nfl.ingestion.odds_props import CreditBudget, fetch_event_props

    def handler(request: httpx.Request) -> httpx.Response:
        assert "TESTKEY" in str(request.url)  # the real request DOES carry it
        return httpx.Response(500, text="boom")

    budget = CreditBudget(hard_cap=100)
    async with _client(handler) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await fetch_event_props(client, _Cfg(), "e", budget=budget)

    msg = str(exc.value)
    assert "apiKey=***" in msg
    assert "TESTKEY" not in msg
    assert budget.spent == 0  # still fails closed: nothing charged on an error


async def test_fetch_event_ids_for_date_error_message_never_carries_the_key():
    from sibyl.domains.nfl.ingestion.odds_props import fetch_event_ids_for_date

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="unauthorized")

    async with _client(handler) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await fetch_event_ids_for_date(client, _Cfg(), "2025-09-07T17:00:00Z")
    assert "apiKey=***" in str(exc.value) and "TESTKEY" not in str(exc.value)


def test_make_odds_client_silences_the_url_logging_transports():
    import logging as _logging

    from sibyl.domains.nfl.ingestion.odds_props import make_odds_client

    for name in ("httpx", "httpcore"):
        _logging.getLogger(name).setLevel(_logging.INFO)  # the basicConfig(INFO) default
    client = make_odds_client()
    try:
        assert _logging.getLogger("httpx").level == _logging.WARNING
        assert _logging.getLogger("httpcore").level == _logging.WARNING
    finally:
        client.aclose  # not awaited: no connection was opened
