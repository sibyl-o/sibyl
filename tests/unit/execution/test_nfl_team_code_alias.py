"""Kalshi NFL ticker team codes vs the `games` table's codes.

The game-start guard looks a kickoff up by (home_team, away_team). Kalshi
tickers and the nflfastR-derived `games` table disagree on two teams, so every
contract involving them resolved to no kickoff, and the guard — correctly
fail-closed — dropped the alpha record. NFL therefore traded without recording
a single measurable prediction.

Measured 2026-08-29 against the live KXNFLGAME slate through the real
`generate_nfl_contracts`: 34 contracts, 32 distinct team codes, exactly two
absent from `games` — JAC (DB: JAX) and LAR (DB: LA).
"""

from __future__ import annotations

from sibyl.execution.live_trader import NFL_TICKER_TEAM_TO_DB, nfl_db_team_code

#: The 32 codes `games` actually uses, read from production 2026-08-29.
GAMES_TABLE_CODES = frozenset(
    "ARI ATL BAL BUF CAR CHI CIN CLE DAL DEN DET GB HOU IND JAX KC LA LAC LV MIA "
    "MIN NE NO NYG NYJ PHI PIT SEA SF TB TEN WAS".split()
)

#: The 32 codes the Kalshi tickers use, from the same live scan.
KALSHI_TICKER_CODES = frozenset(
    "ARI ATL BAL BUF CAR CHI CIN CLE DAL DEN DET GB HOU IND JAC KC LA LAC LV MIA "
    "MIN NE NO NYG NYJ PHI PIT SEA SF TB TEN WAS".split()
) | {"LAR"}


def test_the_two_known_mismatches_map():
    assert nfl_db_team_code("JAC") == "JAX"
    assert nfl_db_team_code("LAR") == "LA"


def test_every_other_code_passes_through_unchanged():
    for code in GAMES_TABLE_CODES:
        assert nfl_db_team_code(code) == code, f"{code} must not be rewritten"


def test_every_kalshi_code_lands_on_a_code_the_games_table_has():
    """The property that matters. If Kalshi renames another team, this fails
    rather than silently dropping that team's alpha records for a season."""
    unmapped = sorted(
        c for c in KALSHI_TICKER_CODES if nfl_db_team_code(c) not in GAMES_TABLE_CODES
    )
    assert not unmapped, f"ticker codes with no counterpart in `games`: {unmapped}"


def test_the_alias_map_is_minimal():
    """An alias that is already correct is a rewrite waiting to go wrong."""
    redundant = {k: v for k, v in NFL_TICKER_TEAM_TO_DB.items() if k in GAMES_TABLE_CODES}
    assert not redundant, f"aliases for codes the DB already has: {redundant}"


def test_an_unknown_code_is_returned_unchanged_not_dropped():
    """Fail-soft: an unrecognised code must reach the query and miss there,
    where the guard's transient/terminal logic can reason about it — not vanish
    into a None here."""
    assert nfl_db_team_code("ZZZ") == "ZZZ"


# ── integration: the QUERY must use the translation ──────────────────────────
#
# Mutation testing caught this: reverting the query params from (db_home,
# db_away) back to (home, away) left every test above green. The helper was
# correct and unused — the third occurrence of that shape in one session, so it
# gets an explicit test rather than another resolution to be careful.


class _RecordingDB:
    """Captures the params the resolver actually sends to Postgres."""

    def __init__(self, kickoff=None):
        self.calls: list[tuple] = []
        self._kickoff = kickoff

    def fetch_one(self, sql, params):
        self.calls.append(params)
        if self._kickoff is None:
            return None
        return (self._kickoff,)


def _resolver_with(db):
    """A LiveTrader stub carrying just enough state for the NFL resolver."""
    from sibyl.execution.live_trader import LiveTrader

    t = LiveTrader.__new__(LiveTrader)
    t._nfl_db_missing_warned = False

    class _Plugin:
        pass

    plugin = _Plugin()
    plugin._db = db

    class _Registry:
        def get_plugin_by_name(self, name):
            return plugin

    t._domain_registry = _Registry()
    return t


def test_the_kickoff_query_receives_the_TRANSLATED_codes():
    """LAR must reach Postgres as LA, or the row is never found."""
    db = _RecordingDB()
    trader = _resolver_with(db)

    trader._resolve_nfl_game_start("KXNFLGAME-26SEP21NYGLAR-LAR")

    assert db.calls, "the resolver never queried the DB"
    params = db.calls[0]
    assert "LA" in params, f"home team was not translated: {params}"
    assert "LAR" not in params, f"untranslated LAR reached the query: {params}"
    assert "NYG" in params, "the away team must pass through unchanged"


def test_a_resolvable_kickoff_comes_back_through_the_translated_query():
    from datetime import UTC, datetime

    kickoff = datetime(2026, 9, 22, 0, 15, tzinfo=UTC)
    db = _RecordingDB(kickoff=kickoff)
    trader = _resolver_with(db)

    start, cacheable = trader._resolve_nfl_game_start("KXNFLGAME-26SEP21NYGLAR-LAR")

    assert start == kickoff
    assert cacheable is True
