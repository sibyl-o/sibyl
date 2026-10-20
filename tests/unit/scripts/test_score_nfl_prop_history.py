"""Unit tests for the paired-read scorer (spec P0-8).

No PostgreSQL: every DB-touching helper takes a ``db`` and the tests pass a
fake whose ``fetch_all_dicts`` routes on a substring of the SQL.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import math
import sys
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from sibyl.domains.nfl.teams import _TO_DB
from sibyl.domains.nfl_props.baselines import LogNormalModel, empirical_player

SPEC = importlib.util.spec_from_file_location(
    "score_nfl_prop_history",
    Path(__file__).resolve().parents[3] / "scripts" / "score_nfl_prop_history.py",
)
assert SPEC is not None and SPEC.loader is not None
mod = importlib.util.module_from_spec(SPEC)
# Register before exec: @dataclass on py3.13 resolves cls.__module__ via
# sys.modules, which is None (crashes _is_type) for an unregistered module —
# same fix already applied in test_backfill_nfl_prop_history.py.
sys.modules["score_nfl_prop_history"] = mod
SPEC.loader.exec_module(mod)

KICK = datetime(2025, 12, 7, 18, 0, tzinfo=UTC)
GAME_KEY = "2025-DEC07-CHIGB"
GAME_ID = "2025_14_CHI_GB"


def _row(ts, fs, b, a, ticker=None, observed_at=None):
    # one TICKER per strike: the anchor is per-ticker (Ruling 27), so a row without
    # a ticker would collapse the whole ladder onto one rung. `observed_at` defaults to
    # the bucket (what a candlestick row carries); pass it to model the live path's lag.
    return {
        "captured_at": ts,
        "observed_at": observed_at or ts,
        "floor_strike": fs,
        "yes_bid": b,
        "yes_ask": a,
        "ticker": ticker or f"t{fs}",
    }


class _FakeDb:
    """Minimal SibylDatabase stand-in: routes on a substring of the SQL."""

    def __init__(self, routes: dict[str, list[dict[str, Any]]]) -> None:
        self._routes = routes
        self.calls: list[tuple[str, tuple[Any, ...] | None]] = []

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        for needle, rows in self._routes.items():
            if needle in query:
                return rows
        raise AssertionError(f"unrouted query: {query}")


# --- the brief's five ---------------------------------------------------------


def test_anchor_picks_latest_complete_candle_before_t_minus_2h():
    rows = [
        _row(KICK - timedelta(hours=3), 199.5, 60, 64),
        _row(KICK - timedelta(hours=3), 249.5, 30, 34),
        _row(KICK - timedelta(hours=2), 199.5, 62, 66),
        _row(KICK - timedelta(hours=2), 249.5, 31, 35),
        _row(KICK - timedelta(hours=1), 199.5, 70, 74),
        _row(KICK - timedelta(hours=1), 249.5, 40, 44),
    ]
    a = mod.anchor_snapshot(rows, KICK, hours_before=2)
    assert {r["captured_at"] for r in a} == {KICK - timedelta(hours=2)}
    assert len(a) == 2


def test_anchor_assembles_a_mixed_grid_ladder_per_ticker():
    """Ruling 27: rungs on DIFFERENT grids must all reach the anchor.

    Three rungs carry a candle at the cutoff; two carry only a live row an hour
    earlier (the backfill 404'd or returned no candles for them). The pre-Ruling-27
    ladder-wide ``max(captured_at)`` kept the three t-2h rungs and silently dropped
    the other two — 3 rungs is below the 4-rung eligibility bar, so the whole ladder
    landed in ``skips["no_market"]``. Mutation (2026-08-30): restoring the global-max
    anchor gives n_rungs == 3 and no anchor_spread_seconds key at all.
    """
    key = mod.LadderKey(GAME_KEY, "00-0000001", "passing_yards", "KXNFLPASSYDS")
    at_cutoff, an_hour_earlier = KICK - timedelta(hours=2), KICK - timedelta(hours=3)
    snaps = [
        _row(at_cutoff, 199.5, 62, 66),
        _row(at_cutoff, 224.5, 50, 54),
        _row(at_cutoff, 249.5, 31, 35),
        _row(an_hour_earlier, 274.5, 20, 24),
        _row(an_hour_earlier, 299.5, 12, 16),
    ]
    census: dict[str, int] = {}
    rows = mod.score_all(
        {key: snaps},
        {GAME_KEY: (GAME_ID, KICK)},
        {("00-0000001", GAME_ID): 262.0},
        {},
        anchor_hours=2.0,
        stat="passing_yards",
        unit="yards",
        prior_mean=215.0,
        prior_sd=75.0,
        census=census,
    )
    assert len(rows) == 1
    r = rows[0]
    assert r["n_rungs"] == 5 and r["eligible"] is True
    assert r["anchor_at"] == at_cutoff.isoformat()  # the FRESHEST chosen stamp
    assert r["anchor_spread_seconds"] == 3600
    assert r["anchor_lag_max_seconds"] == 3600  # the stalest chosen rung vs the cutoff
    assert census["mixed_anchor_ladders"] == 1
    assert "rungs_without_pre_anchor_quote" not in census  # every ticker had a quote


def test_anchor_counts_a_ticker_with_no_pre_cutoff_quote(caplog):
    """A rung whose only quote is AFTER the cutoff contributes nothing — and is counted."""
    at_cutoff = KICK - timedelta(hours=2)
    rows = [
        _row(at_cutoff, 199.5, 62, 66),
        _row(KICK - timedelta(minutes=30), 249.5, 31, 35),  # post-anchor only
    ]
    census: dict[str, int] = {}
    with caplog.at_level(logging.WARNING, logger="nfl_props.score"):
        got = mod.anchor_snapshot(
            rows, KICK, hours_before=2, census=census, ladder_id="L/00-0000001/passing_yards"
        )
    assert [r["floor_strike"] for r in got] == [199.5]
    assert census == {"rungs_without_pre_anchor_quote": 1}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "L/00-0000001/passing_yards" in warnings[0].getMessage()


def test_anchor_reads_observed_at_not_the_hour_truncated_bucket():
    """Ruling 31, worked example: kickoff 17:00Z, T-2h cutoff 15:00Z.

    The :07 timer reads a quote at 15:07:30 and buckets it to captured_at 15:00:00,
    which passes a `captured_at <= cutoff` filter — the anchor would hold a price from
    seven minutes AFTER the anchor, on every :00/:05 kickoff. Mutation (2026-08-30):
    filtering on captured_at selects the 15:00 bucket and this test reddens.
    """
    kickoff = datetime(2026, 9, 13, 17, 0, tzinfo=UTC)
    late = _row(
        datetime(2026, 9, 13, 15, 0, tzinfo=UTC),  # bucket: passes a captured_at filter
        199.5,
        70,
        74,
        observed_at=datetime(2026, 9, 13, 15, 7, 30, tzinfo=UTC),  # ... but read AFTER
    )
    early = _row(
        datetime(2026, 9, 13, 14, 0, tzinfo=UTC),
        199.5,
        62,
        66,
        observed_at=datetime(2026, 9, 13, 14, 7, 30, tzinfo=UTC),
    )
    got = mod.anchor_snapshot([early, late], kickoff, hours_before=2)
    assert [r["observed_at"] for r in got] == [datetime(2026, 9, 13, 14, 7, 30, tzinfo=UTC)]
    assert got[0]["yes_bid"] == 62  # the pre-anchor quote, not the 15:07:30 one


def test_ladders_sql_selects_the_observation_instant():
    assert "s.observed_at" in mod._LADDERS_SQL


def test_anchor_none_when_no_snapshot_before_anchor():
    rows = [_row(KICK - timedelta(minutes=30), 199.5, 60, 64)]
    assert mod.anchor_snapshot(rows, KICK, hours_before=2) is None


def test_score_ladder_reports_market_and_model_and_eligibility():
    rungs = [(199.5, 70, 74), (224.5, 55, 59), (249.5, 40, 44), (274.5, 26, 30), (299.5, 15, 19)]
    out = mod.score_ladder(
        rungs, realized=262.0, models={"lognorm": LogNormalModel(np.log(255.0), 0.28)}
    )
    assert out["eligible"] is True
    assert 0 <= out["market_mtb"] <= 1 and out["market_crps"] > 0
    assert "lognorm_mtb" in out and "lognorm_crps" in out


def test_game_cluster_bootstrap_ci_contains_mean():
    per_game = {f"g{i}": v for i, v in enumerate(np.random.default_rng(1).normal(0.01, 0.02, 40))}
    mean, lo, hi = mod.game_cluster_bootstrap(per_game, n_boot=500, seed=0)
    assert lo <= mean <= hi


def test_executable_ev_is_none_when_no_rung_is_in_band():
    """Ruling 26: nothing tradeable is None (unmeasured), never a 0¢ edge."""
    rungs = [(199.5, 90, 92), (349.5, 4, 6)]  # all outside 20-80, both sides
    assert mod.executable_ev(rungs, np.array([0.99, 0.10]), band=(20, 80), max_spread=5) is None


def test_executable_ev_reports_a_negative_best_unfloored():
    """The pre-registered STOP conjunct is unsatisfiable if this is floored at 0.

    One rung, 48/50, model p = 0.498:
        YES @50¢: 100·0.498 − 50 − fee(50) − 1.0 = 49.8 − 50 − 2 − 1 = −3.2
        NO  @52¢: 100·0.502 − 52 − fee(52) − 1.0 = 50.2 − 52 − 2 − 1 = −4.8
    so the ladder's best EXECUTABLE trade loses 3.2¢. Mutation (2026-08-30):
    restoring ``best = 0.0`` returns 0.0 and this test reddens.
    """
    from sibyl.learning.alpha_event_ledger import kalshi_fee_cents

    assert kalshi_fee_cents(50, 1) == 2 and kalshi_fee_cents(52, 1) == 2
    got = mod.executable_ev([(200.0, 48, 50)], np.array([0.498]), band=(20, 80), max_spread=5)
    assert got == pytest.approx(-3.2)


# --- rulings ------------------------------------------------------------------


def test_executable_ev_sorts_rungs_and_probs_together():
    """Descending-threshold input must not misalign p with its rung.

    The bug this catches is sorting the RUNGS independently of the probabilities
    (``zip(sorted(rungs), model_exceedance)``) — verified by mutation 2026-08-29.
    Correct pairing best = the 100.0 rung at p=0.95 (buy YES @53¢):
        100·0.95 − 53 − fee(53) − 1.0 = 95 − 53 − 2 − 1 = 39.0
    Misaligned, the 300.0 rung would carry p=0.95 (@48¢) and score 44.0.
    """
    rungs = [(300.0, 45, 48), (100.0, 50, 53)]
    got = mod.executable_ev(rungs, np.array([0.10, 0.95]), band=(20, 80), max_spread=5)
    assert got == pytest.approx(39.0)


def test_executable_ev_skips_a_crossed_rung():
    """ask < bid has a NEGATIVE spread, so the max_spread guard alone lets it through.

    The crossed 199.5 rung at p=1.0 would score 100 − 55 − fee(55) − 1 = 42.0; skipping it
    leaves the 249.5 rung's NO side at 100 − 60 − fee(60) − 1 = 37.0.
    """
    rungs = [(199.5, 60, 55), (249.5, 40, 44)]
    assert mod.executable_ev(rungs, np.array([1.0, 0.0])) == pytest.approx(37.0)
    # a ladder of nothing but crossed rungs is untradeable — None, not 0¢ (Ruling 26)
    assert mod.executable_ev([(199.5, 60, 55), (249.5, 40, 35)], np.array([1.0, 1.0])) is None


def test_executable_ev_counts_crossed_rungs_into_the_census():
    """The rejection must be COUNTED, so a 0¢ payload is distinguishable from garbage quotes."""
    census: dict[str, int] = {}
    mod.executable_ev([(199.5, 60, 55), (249.5, 40, 44)], np.array([1.0, 0.0]), census=census)
    assert census == {"crossed_rungs": 1}

    all_crossed: dict[str, int] = {}
    got = mod.executable_ev(
        [(199.5, 60, 55), (249.5, 40, 35), (299.5, 30, 20)],
        np.array([1.0, 1.0, 1.0]),
        census=all_crossed,
    )
    assert got is None
    assert all_crossed == {"crossed_rungs": 3}

    # the census ACCUMULATES across ladders (one dict per run, not per ladder)
    mod.executable_ev([(199.5, 60, 55)], np.array([1.0]), census=census)
    assert census == {"crossed_rungs": 2}


def test_executable_ev_logs_each_crossed_rung_with_its_identity(caplog):
    """Counting is half the requirement; the WARNING has to say WHICH ladder and rung."""
    with caplog.at_level(logging.WARNING, logger="nfl_props.score"):
        mod.executable_ev(
            [(199.5, 60, 55), (249.5, 40, 44)],
            np.array([1.0, 0.0]),
            ladder_id="2025-DEC07-CHIGB/00-0000001/passing_yards",
        )
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1  # one per crossed rung, not one per ladder
    msg = warnings[0].getMessage()
    assert "2025-DEC07-CHIGB/00-0000001/passing_yards" in msg
    assert "199.5" in msg and "bid=60" in msg and "ask=55" in msg


def test_executable_ev_census_is_optional():
    """Callers that pass no census keep working unchanged."""
    assert mod.executable_ev([(199.5, 60, 55), (249.5, 40, 44)], np.array([1.0, 0.0])) == 37.0


def test_executable_ev_rejects_length_mismatch():
    with pytest.raises(ValueError, match="differ in length"):
        mod.executable_ev([(100.0, 50, 53)], np.array([0.5, 0.5]))


def test_executable_ev_slippage_buffer_is_pinned_at_one_cent():
    assert mod.SLIPPAGE_BUFFER_CENTS == 1.0


def test_score_ladder_count_floor_clamps_the_bottom_sentinel():
    """`unit == "count"` ⇒ floor=0.0, so the sub-threshold atom cannot sit at −0.5."""
    rungs = [(0.5, 60, 64), (1.5, 40, 44), (2.5, 20, 24), (3.5, 8, 12)]
    free = mod.score_ladder(rungs, realized=0.0, models={})
    floored = mod.score_ladder(rungs, realized=0.0, models={}, crps_floor=0.0)
    assert floored["market_crps"] != pytest.approx(free["market_crps"])
    assert floored["market_crps"] < free["market_crps"]


def test_stat_indexes_reject_an_unknown_stat_before_touching_the_db():
    """{stat} is format-interpolated, so the allow-list must bite BEFORE the query runs."""
    db = _FakeDb({})
    for fn in (mod.realized_index, mod.history_index):
        with pytest.raises(ValueError, match="unknown stat column"):
            fn(db, season=2025, stat="passing_yards; DROP TABLE games")
    assert db.calls == []  # nothing reached the database


def test_crps_floor_is_zero_for_counts_and_unbounded_for_yards():
    assert mod._crps_floor("count") == 0.0
    assert mod._crps_floor("yards") is None


def test_db_to_kalshi_is_the_exact_inverse_of_teams_to_db():
    assert mod._DB_TO_KALSHI == {v: k for k, v in _TO_DB.items()}


def test_kickoff_index_keys_on_the_eastern_game_date():
    """A 20:20 ET kickoff is the NEXT UTC day — the ticker carries the local date."""
    db = _FakeDb(
        {
            "FROM games": [
                {
                    "game_id": "2026_01_SF_LA",
                    "season": 2026,
                    "week": 1,
                    "home_team": "LA",
                    "away_team": "SF",
                    "kickoff": datetime(2026, 9, 11, 0, 20, tzinfo=UTC),
                },
                {
                    "game_id": "2026_01_X_Y",
                    "season": 2026,
                    "week": 1,
                    "home_team": "Y",
                    "away_team": "X",
                    "kickoff": None,
                },
            ]
        }
    )
    idx = mod.kickoff_index(db, season=2026)
    assert set(idx) == {"2026-SEP10-SFLAR"}  # LA→LAR; kickoff=None dropped
    assert idx["2026-SEP10-SFLAR"] == ("2026_01_SF_LA", datetime(2026, 9, 11, 0, 20, tzinfo=UTC))


#: Read from gmk 2026-10-19 (nfl_prop_ladder_snapshots, games): Kalshi spells Washington
#: WAS in its tickers (0 of 120 prop game_keys use WSH), while the odds writer
#: (teams.FULL_NAME_TO_CODE) stamps WSH (11 of 142 historical sportsbook keys).
_WAS_TICKER = "KXNFLPASSYDS-26OCT19WASSF-SFBPURDY13-175"
_WAS_GAME = {
    "game_id": "2026_06_WAS_SF",
    "season": 2026,
    "week": 6,
    "home_team": "SF",
    "away_team": "WAS",
    "kickoff": datetime(2026, 10, 20, 0, 15, tzinfo=UTC),
}


def test_a_kalshi_washington_ladder_finds_its_kickoff():
    """PR0: the kickoff join used the odds writer's WSH for Washington, so every Kalshi
    ladder of a Washington game (6 of 94 regular-season game_keys on gmk, 2026-10-19) was
    skipped as ``no_kickoff``. The game_key comes from the production ticker parser."""
    from sibyl.domains.nfl_props.parser import parse_prop_ticker
    from sibyl.domains.nfl_props.series import load_series

    parsed = parse_prop_ticker(_WAS_TICKER, load_series())
    assert parsed is not None
    assert parsed.game_key == "2026-OCT19-WASSF"
    home = {
        "game_id": "2026_04_IND_WAS",
        "season": 2026,
        "week": 4,
        "home_team": "WAS",
        "away_team": "IND",
        "kickoff": datetime(2026, 10, 4, 13, 30, tzinfo=UTC),
    }
    idx = mod.kickoff_index(_FakeDb({"FROM games": [_WAS_GAME, home]}), season=2026)
    assert idx[parsed.game_key] == ("2026_06_WAS_SF", datetime(2026, 10, 20, 0, 15, tzinfo=UTC))
    # Washington at home: one of the 6 game_keys gmk could not join on 2026-10-19
    assert idx["2026-OCT04-INDWAS"] == (
        "2026_04_IND_WAS",
        datetime(2026, 10, 4, 13, 30, tzinfo=UTC),
    )


def test_the_sportsbook_washington_key_still_finds_its_kickoff():
    """The odds writer's spelling keeps joining (the frozen §1(b) sportsbook read), and the
    two spellings are the only keys the game gets."""
    idx = mod.kickoff_index(_FakeDb({"FROM games": [_WAS_GAME]}), season=2026)
    assert set(idx) == {"2026-OCT19-WASSF", "2026-OCT19-WSHSF"}
    assert idx["2026-OCT19-WSHSF"] == idx["2026-OCT19-WASSF"]


def test_a_washington_ladder_is_scored_not_skipped_as_no_kickoff():
    """Drive the consumer: ``score_all`` on a Washington ladder keyed by the venue's
    spelling reaches the box-score check instead of stopping at ``no_kickoff``."""
    idx = mod.kickoff_index(_FakeDb({"FROM games": [_WAS_GAME]}), season=2026)
    key = mod.LadderKey("2026-OCT19-WASSF", "00-0000001", "passing_yards", "KXNFLPASSYDS")
    rows = mod.score_all(
        {key: [_row(_WAS_GAME["kickoff"] - timedelta(hours=3), 174.5, 60, 64)]},
        idx,
        {},
        {},
        anchor_hours=2.0,
        stat="passing_yards",
        unit="yards",
        prior_mean=220.0,
        prior_sd=60.0,
    )
    assert [r.get("skip") for r in rows] == ["no_box_score"]


def _odds(ts, book, line, over, under, *, game_key=GAME_KEY, gsis_id="00-0000001"):
    return {
        "captured_at": ts,
        "game_key": game_key,
        "gsis_id": gsis_id,
        "bookmaker": book,
        "line": line,
        "over_price": over,
        "under_price": under,
    }


def test_sportsbook_ladders_picks_the_book_with_most_lines_and_honours_the_cutoff():
    t = KICK - timedelta(hours=4)
    late = KICK - timedelta(hours=1)  # AFTER the T-2h anchor — must be ignored
    db = _FakeDb(
        {
            "nfl_prop_odds_lines": [
                _odds(t, "draftkings", 200.5, -250, 200),
                _odds(t, "draftkings", 250.5, 200, -250),
                _odds(t, "fanduel", 200.5, -250, 200),
                _odds(t, "fanduel", 225.5, -110, -110),
                _odds(t, "fanduel", 250.5, 200, -250),
                _odds(late, "fanduel", 275.5, 300, -400),
                _odds(t, "betmgm", 200.5, -250, 200),  # a 1-line book: loses to fanduel
            ]
        }
    )
    kick = {GAME_KEY: (GAME_ID, KICK)}
    out, census = mod.sportsbook_ladders(
        db, season=2025, stat="passing_yards", anchor_hours=2.0, kick=kick
    )
    key = mod.LadderKey(GAME_KEY, "00-0000001", "passing_yards", "SPORTSBOOK")
    assert list(out) == [key]
    pairs = out[key]
    assert [p[0] for p in pairs] == [200.5, 225.5, 250.5]  # fanduel (3 lines) wins; 275.5 dropped
    assert pairs[0][1] == pytest.approx(15 / 22)
    assert pairs[1][1] == pytest.approx(0.5)
    assert pairs[2][1] == pytest.approx(7 / 22)
    # the post-anchor row is a CUTOFF drop, not an unjoinable one: its player-game still
    # has quotes before the anchor, so no census bucket fires.
    assert census == {
        "rows": 7,
        "unresolved_player": 0,
        "unknown_game_key": 0,
        "no_quote_at_or_before_anchor": 0,
        "ladders": 1,
    }


def test_sportsbook_ladders_breaks_a_tie_toward_draftkings():
    t = KICK - timedelta(hours=4)
    db = _FakeDb(
        {
            "nfl_prop_odds_lines": [
                _odds(t, "betmgm", 200.5, -110, -110),
                _odds(t, "betmgm", 250.5, -110, -110),
                _odds(t, "draftkings", 300.5, -250, 200),
                _odds(t, "draftkings", 350.5, 200, -250),
            ]
        }
    )
    out, _census = mod.sportsbook_ladders(
        db, season=2025, stat="passing_yards", anchor_hours=2.0, kick={GAME_KEY: (GAME_ID, KICK)}
    )
    pairs = next(iter(out.values()))
    assert [p[0] for p in pairs] == [300.5, 350.5]


def test_sportsbook_ladders_tie_break_is_insertion_order_independent():
    """Two non-DraftKings books at equal counts: the name breaks the tie, so an unordered
    SQL scan cannot flip which book is the reference."""
    t = KICK - timedelta(hours=4)
    aaa = [_odds(t, "aaabook", 100.5, -110, -110), _odds(t, "aaabook", 110.5, -110, -110)]
    zzz = [_odds(t, "zzzbook", 200.5, -110, -110), _odds(t, "zzzbook", 210.5, -110, -110)]
    for rows in (aaa + zzz, zzz + aaa):  # both insertion orders
        db = _FakeDb({"nfl_prop_odds_lines": rows})
        out, _ = mod.sportsbook_ladders(
            db,
            season=2025,
            stat="passing_yards",
            anchor_hours=2.0,
            kick={GAME_KEY: (GAME_ID, KICK)},
        )
        pairs = next(iter(out.values()))
        assert [p[0] for p in pairs] == [200.5, 210.5]  # zzzbook wins either way


def test_sportsbook_ladders_counts_unjoinable_rows_instead_of_dropping_them():
    """Fail-closed census: every row the join cannot use is COUNTED, never quietly gone."""
    t = KICK - timedelta(hours=4)
    late = KICK - timedelta(hours=1)  # after the T-2h anchor
    db = _FakeDb(
        {
            "nfl_prop_odds_lines": [
                _odds(t, "draftkings", 200.5, -110, -110),
                _odds(t, "draftkings", 250.5, -110, -110),
                _odds(t, "draftkings", 200.5, -110, -110, gsis_id=None),
                _odds(t, "draftkings", 200.5, -110, -110, game_key="2025-DEC09-ZZQQ"),
                _odds(t, "draftkings", 200.5, -110, -110, game_key=None),
                # a whole player-game whose only quote lands after the anchor
                _odds(late, "draftkings", 300.5, -110, -110, gsis_id="00-0000002"),
            ]
        }
    )
    out, census = mod.sportsbook_ladders(
        db, season=2025, stat="passing_yards", anchor_hours=2.0, kick={GAME_KEY: (GAME_ID, KICK)}
    )
    assert census == {
        "rows": 6,
        "unresolved_player": 1,
        "unknown_game_key": 2,  # the unknown key AND the NULL key
        "no_quote_at_or_before_anchor": 1,
        "ladders": 1,
    }
    assert len(out) == 1


def test_sportsbook_ladders_keeps_the_latest_quote_at_or_before_the_anchor():
    early = KICK - timedelta(hours=6)
    later = KICK - timedelta(hours=3)
    db = _FakeDb(
        {
            "nfl_prop_odds_lines": [
                _odds(early, "draftkings", 200.5, -110, -110),
                _odds(later, "draftkings", 200.5, -250, 200),
                _odds(early, "draftkings", 250.5, -110, -110),
            ]
        }
    )
    out, _census = mod.sportsbook_ladders(
        db, season=2025, stat="passing_yards", anchor_hours=2.0, kick={GAME_KEY: (GAME_ID, KICK)}
    )
    pairs = dict(next(iter(out.values())))
    assert pairs[200.5] == pytest.approx(15 / 22)  # the LATER quote, not the -110/-110 one


def test_score_all_sportsbook_needs_four_distinct_lines():
    thin = mod.LadderKey(GAME_KEY, "00-0000001", "passing_yards", "SPORTSBOOK")
    thick = mod.LadderKey(GAME_KEY, "00-0000002", "passing_yards", "SPORTSBOOK")
    ladders = {
        thin: [(199.5, 0.70), (224.5, 0.50), (249.5, 0.30)],
        thick: [(199.5, 0.70), (224.5, 0.55), (249.5, 0.40), (274.5, 0.25), (299.5, 0.12)],
    }
    rows = mod.score_all_sportsbook(
        ladders,
        {GAME_KEY: (GAME_ID, KICK)},
        {("00-0000001", GAME_ID): 240.0, ("00-0000002", GAME_ID): 240.0},
        {},
        stat="passing_yards",
        unit="yards",
        prior_mean=215.0,
        prior_sd=75.0,
    )
    by_player = {r["gsis_id"]: r for r in rows}
    assert by_player["00-0000001"]["eligible"] is False
    assert "market_mtb" in by_player["00-0000001"]  # still scored, just not eligible
    assert by_player["00-0000002"]["eligible"] is True
    assert by_player["00-0000002"]["n_rungs"] == 5
    assert "exec_ev_cents" not in by_player["00-0000002"]  # no bid/ask on the sportsbook path


def test_score_all_sportsbook_never_fabricates_a_market_from_the_placeholder_rungs():
    """A single-line book has no ladder. score_ladder's placeholder rungs are 1¢/99¢, so a
    fallback to market_ladder_from_quotes would invent a 50¢ market — it must not."""
    key = mod.LadderKey(GAME_KEY, "00-0000001", "passing_yards", "SPORTSBOOK")
    rows = mod.score_all_sportsbook(
        {key: [(224.5, 0.52)]},
        {GAME_KEY: (GAME_ID, KICK)},
        {("00-0000001", GAME_ID): 240.0},
        {},
        stat="passing_yards",
        unit="yards",
        prior_mean=215.0,
        prior_sd=75.0,
    )
    assert rows[0]["eligible"] is False
    assert "market_mtb" not in rows[0] and "market_crps" not in rows[0]


def test_score_all_sportsbook_skips_a_key_with_no_pairs():
    """A pairless key must land in the skips dict, mirroring score_all's no_anchor."""
    key = mod.LadderKey(GAME_KEY, "00-0000001", "passing_yards", "SPORTSBOOK")
    rows = mod.score_all_sportsbook(
        {key: []},
        {GAME_KEY: (GAME_ID, KICK)},
        {("00-0000001", GAME_ID): 240.0},
        {},
        stat="passing_yards",
        unit="yards",
        prior_mean=215.0,
        prior_sd=75.0,
    )
    assert rows == [
        {
            "game_key": GAME_KEY,
            "gsis_id": "00-0000001",
            "stat": "passing_yards",
            "skip": "no_anchor",
        }
    ]
    assert mod.summarise(rows)["skips"] == {"no_anchor": 1}


def test_run_sportsbook_folds_the_census_into_the_payload_for_both_anchors():
    """The census is only worth counting if it REACHES the report — and the T-24h anchor
    is the case that matters: the ladder disappears there, and must still be accounted for."""
    t = KICK - timedelta(hours=3)  # early enough for T-2h, far too late for T-24h
    db = _FakeDb(
        {
            "nfl_prop_odds_lines": [
                _odds(t, "draftkings", 200.5, -110, -110),
                _odds(t, "draftkings", 250.5, -110, -110),
                _odds(t, "draftkings", 200.5, -110, -110, gsis_id=None),
            ]
        }
    )
    inp = mod.ScoreInputs(
        kick={GAME_KEY: (GAME_ID, KICK)},
        realized={("00-0000001", GAME_ID): 240.0},
        hist={},
        box_score_games=frozenset({GAME_ID}),
        stat="passing_yards",
        unit="yards",
        prior_mean=215.0,
        prior_sd=75.0,
    )
    _primary, secondary, extras = mod._run_sportsbook(db, inp, season=2025, anchors=(2.0, 24.0))
    census = extras["sportsbook_census"]
    assert set(census) == {"primary", "secondary"}
    assert census["primary"]["ladders"] == 1
    assert census["primary"]["unresolved_player"] == 1
    assert census["primary"]["no_quote_at_or_before_anchor"] == 0
    # at T-24h every quote is too late: zero ladders, but the loss is COUNTED, not invisible
    assert census["secondary"]["ladders"] == 0
    assert census["secondary"]["no_quote_at_or_before_anchor"] == 1
    assert secondary == []
    assert extras["scalar_void"] == []
    # no two-sided book on this path, so executable_ev never runs: NULL, not a fake 0
    assert extras["crossed_rungs"] == {"primary": None, "secondary": None}


def test_summarise_reports_none_exec_ev_when_no_row_carries_one():
    rows = [
        {
            "game_id": "g1",
            "eligible": True,
            "market_mtb": 0.30,
            "market_crps": 40.0,
            "empirical_player_mtb": 0.25,
            "empirical_player_crps": 45.0,
        },
        {
            "game_id": "g2",
            "eligible": True,
            "market_mtb": 0.20,
            "market_crps": 30.0,
            "empirical_player_mtb": 0.17,
            "empirical_player_crps": 33.0,
        },
    ]
    out = mod.summarise(rows)
    assert out["n_eligible"] == 2 and out["n_games"] == 2
    assert out["models"]["empirical_player"]["executable_ev_mean_cents"] is None
    assert out["n_ladders_with_tradeable_rung"] == 0
    assert out["models"]["empirical_player"]["mtb_excess_mean"] == pytest.approx(0.04)
    assert out["models"]["empirical_player"]["crps_excess_mean"] == pytest.approx(-4.0)
    assert out["market"]["mtb_mean"] == pytest.approx(0.25)


def test_summarise_averages_exec_ev_per_game_when_present():
    rows = [
        {
            "game_id": "g1",
            "eligible": True,
            "market_mtb": 0.30,
            "market_crps": 40.0,
            "empirical_player_mtb": 0.25,
            "empirical_player_crps": 45.0,
            "exec_ev_cents": 3.0,
        },
        {
            "game_id": "g1",
            "eligible": True,
            "market_mtb": 0.30,
            "market_crps": 40.0,
            "empirical_player_mtb": 0.25,
            "empirical_player_crps": 45.0,
            "exec_ev_cents": 1.0,
        },
        {
            "game_id": "g2",
            "eligible": True,
            "market_mtb": 0.20,
            "market_crps": 30.0,
            "empirical_player_mtb": 0.17,
            "empirical_player_crps": 33.0,
            "exec_ev_cents": 6.0,
        },
        {"game_key": "gx", "skip": "no_anchor"},
        {"game_id": "g3", "eligible": False},
    ]
    out = mod.summarise(rows)
    assert out["n_ladders"] == 5 and out["n_eligible"] == 3
    assert out["models"]["empirical_player"]["executable_ev_mean_cents"] == pytest.approx(4.0)
    assert out["n_ladders_with_tradeable_rung"] == 3
    assert out["skips"] == {"no_anchor": 1, "no_market": 1}


def test_summarise_ignores_a_none_exec_ev_and_counts_the_tradeable_ladders():
    """Ruling 26: a ladder with no in-band rung carries exec_ev_cents=None. It must
    not be averaged in as a 0¢ edge (that pulls the mean toward 0 — the same floor
    defect one layer up) and it must be visibly excluded from the denominator."""
    base = {
        "eligible": True,
        "market_mtb": 0.30,
        "market_crps": 40.0,
        "empirical_player_mtb": 0.25,
        "empirical_player_crps": 45.0,
    }
    rows = [
        {**base, "game_id": "g1", "exec_ev_cents": -2.0},
        {**base, "game_id": "g2", "exec_ev_cents": None},
    ]
    out = mod.summarise(rows)
    assert out["n_eligible"] == 2
    assert out["n_ladders_with_tradeable_rung"] == 1
    assert out["models"]["empirical_player"]["executable_ev_mean_cents"] == pytest.approx(-2.0)


# --- the kalshi scoring path ---------------------------------------------------


def _snap_row(ticker, gsis, result, source="candlestick", floor_strike=199.5):
    return {
        "game_key": GAME_KEY,
        "event_ticker": "E",
        "series": "KXNFLPASSYDS",
        "stat": "passing_yards",
        "gsis_id": gsis,
        "player_key": "P",
        "ticker": ticker,
        "floor_strike": floor_strike,
        "yes_bid": 60,
        "yes_ask": 64,
        "captured_at": KICK - timedelta(hours=3),
        "observed_at": KICK - timedelta(hours=3),
        "result": result,
        "source": source,
    }


def test_load_snapshots_excludes_and_counts_unresolved_and_nonbinary():
    snap = _snap_row

    db = _FakeDb(
        {
            "nfl_prop_ladder_snapshots": [
                snap("t1", "00-0000001", "yes"),
                snap("t2", "00-0000001", "no"),
                snap("t3", None, "yes"),
                snap("t4", "00-0000002", "scalar"),
                snap("t5", "00-0000002", ""),
            ]
        }
    )
    ladders, unresolved, nonbinary, census = mod.load_snapshots(db, series="KXNFLPASSYDS")
    assert unresolved == 1 and nonbinary == 2
    assert census == {
        "tickers_candlestick": 5,
        "tickers_live": 0,
        "superseded_live_rows": 0,
        "unknown_source_rows": 0,
        "excluded_by_result": {"scalar": 1, "": 1},
        "no_result_row": 0,
        "no_result_row_tickers": 0,
    }
    key = mod.LadderKey(GAME_KEY, "00-0000001", "passing_yards", "KXNFLPASSYDS")
    assert list(ladders) == [key] and len(ladders[key]) == 2


def test_ladders_sql_left_joins_the_results_table():
    """Ruling 28: an INNER JOIN deletes result-less tickers before any census sees them."""
    assert "LEFT JOIN nfl_prop_market_results r USING (ticker)" in mod._LADDERS_SQL


def test_load_snapshots_counts_a_ticker_with_no_result_row_at_all(caplog):
    """result IS NULL (no result ROW) is a fourth exclusion class, not a fourth
    ``excluded_by_result`` bucket, and it is counted in BOTH rows and tickers — one
    quiet ticker carries an hourly row for every hour it was listed.

    Mutation (2026-08-30): making the fake INNER-JOIN-like (dropping the two
    result=None rows) gives no_result_row == 0 and this test reddens.
    """
    snap = _snap_row
    db = _FakeDb(
        {
            "nfl_prop_ladder_snapshots": [
                snap("t1", "00-0000001", "yes"),
                snap("t2", "00-0000001", "no"),
                snap("t9", "00-0000001", None),  # LEFT JOIN miss: no results row
                snap("t9", "00-0000001", None),  # ... a second hourly row, same ticker
                snap("t8", "00-0000001", None),  # ... and a second ticker
            ]
        }
    )
    with caplog.at_level(logging.WARNING, logger="nfl_props.score"):
        ladders, unresolved, nonbinary, census = mod.load_snapshots(db, series="KXNFLPASSYDS")
    assert census["no_result_row"] == 3
    assert census["no_result_row_tickers"] == 2
    # NOT folded into the have-a-result-row breakdown
    assert nonbinary == 0 and census["excluded_by_result"] == {}
    key = mod.LadderKey(GAME_KEY, "00-0000001", "passing_yards", "KXNFLPASSYDS")
    assert len(ladders[key]) == 2  # only t1/t2 are scorable
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "no nfl_prop_market_results row" in warnings[0].getMessage()


def test_score_all_scores_the_anchor_candle_and_never_looks_ahead():
    """The T-1h candle is deliberately poisoned; the scored mtb must be the T-2h one."""
    key = mod.LadderKey(GAME_KEY, "00-0000001", "passing_yards", "KXNFLPASSYDS")
    t2, t1 = KICK - timedelta(hours=2), KICK - timedelta(hours=1)
    snaps = [
        _row(t2, 199.5, 62, 66),
        _row(t2, 224.5, 50, 54),
        _row(t2, 249.5, 31, 35),
        _row(t2, 274.5, 20, 24),
        _row(t1, 199.5, 90, 94),
        _row(t1, 224.5, 88, 92),
        _row(t1, 249.5, 85, 89),
        _row(t1, 274.5, 80, 84),
    ]
    hist = {
        "00-0000001": [
            (2025, 12, 250.0),
            (2025, 13, 260.0),
            (2025, 14, 262.0),  # SAME game — leakage, must be excluded
            (2025, 15, 400.0),  # future
        ]
    }
    rows = mod.score_all(
        {key: snaps},
        {GAME_KEY: (GAME_ID, KICK)},
        {("00-0000001", GAME_ID): 262.0},
        hist,
        anchor_hours=2.0,
        stat="passing_yards",
        unit="yards",
        prior_mean=215.0,
        prior_sd=75.0,
    )
    assert len(rows) == 1
    r = rows[0]
    assert r["anchor_at"] == t2.isoformat()
    assert r["eligible"] is True and r["n_rungs"] == 4
    # mids 0.64/0.52/0.33/0.22 vs obs 1/1/1/0 at realized 262.0
    assert r["market_mtb"] == pytest.approx(0.214325)
    # the model saw ONLY the two strictly-earlier games
    want = empirical_player(np.array([250.0, 260.0]), prior_mean=215.0, prior_sd=75.0)
    thr = np.array([199.5, 224.5, 249.5, 274.5])
    obs = (262.0 > thr).astype(float)
    assert r["empirical_player_mtb"] == pytest.approx(
        float(np.mean((np.clip(want.exceedance(thr), 0, 1) - obs) ** 2))
    )
    assert isinstance(r["exec_ev_cents"], float)


def test_score_all_records_each_skip_reason():
    other_key, other_id = "2025-DEC07-NYJNE", "2025_14_NYJ_NE"
    kick = {GAME_KEY: (GAME_ID, KICK), other_key: (other_id, KICK)}
    no_kick = mod.LadderKey("2025-DEC08-XXYY", "00-0000001", "passing_yards", "S")
    no_box = mod.LadderKey(other_key, "00-0000009", "passing_yards", "S")
    no_anch = mod.LadderKey(GAME_KEY, "00-0000001", "passing_yards", "S")
    ladders = {
        no_kick: [_row(KICK - timedelta(hours=3), 199.5, 60, 64)],
        no_box: [_row(KICK - timedelta(hours=3), 199.5, 60, 64)],
        no_anch: [_row(KICK - timedelta(minutes=30), 199.5, 60, 64)],
    }
    rows = mod.score_all(
        ladders,
        kick,
        {("00-0000001", GAME_ID): 262.0},
        {},
        anchor_hours=2.0,
        stat="passing_yards",
        unit="yards",
        prior_mean=215.0,
        prior_sd=75.0,
        games_with_box_score={GAME_ID},  # `other_id` has no box score yet
    )
    assert sorted(r["skip"] for r in rows) == ["no_anchor", "no_box_score", "no_kickoff"]


def test_scalar_void_table_joins_box_score_presence():
    db = _FakeDb(
        {
            "FROM player_game_stats": [
                {
                    "gsis_id": "00-0000001",
                    "game_id": GAME_ID,
                    "dropbacks": 30,
                    "rush_attempts": 2,
                    "targets": 0,
                },
            ],
            "r.result = 'scalar'": [
                {
                    "ticker": "t1",
                    "event_ticker": "E",
                    "result": "scalar",
                    "expiration_value": "0",
                    "settlement_value": "0.0",
                    "close_time": KICK,
                    "gsis_id": "00-0000001",
                    "game_key": GAME_KEY,
                    "stat": "passing_yards",
                    "last_price": 7,
                },
                {
                    "ticker": "t2",
                    "event_ticker": "E",
                    "result": "scalar",
                    "expiration_value": "0",
                    "settlement_value": "0.0",
                    "close_time": KICK,
                    "gsis_id": "00-0000002",
                    "game_key": GAME_KEY,
                    "stat": "passing_yards",
                    "last_price": 3,
                },
            ],
        }
    )
    out = mod.scalar_void_table(
        db, series="KXNFLPASSYDS", season=2025, kick={GAME_KEY: (GAME_ID, KICK)}
    )
    assert [r["ticker"] for r in out] == ["t1", "t2"]
    assert out[0]["had_stat_row"] is True and out[0]["dropbacks_or_touches"] == 32
    assert out[1]["had_stat_row"] is False and out[1]["dropbacks_or_touches"] == 0
    assert out[0]["last_price"] == 7


@contextmanager
def caplog_at_warning():
    """Collect nfl_props.score WARNINGs (caplog's fixture form doesn't nest here)."""
    records: list[logging.LogRecord] = []

    class _Sink(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    log = logging.getLogger("nfl_props.score")
    sink = _Sink(level=logging.WARNING)
    log.addHandler(sink)
    try:
        yield records
    finally:
        log.removeHandler(sink)


def _snap(ts, fs, bid, ask, gsis="00-0000001", source="candlestick"):
    return {
        "game_key": GAME_KEY,
        "event_ticker": "E",
        "series": "KXNFLPASSYDS",
        "stat": "passing_yards",
        "gsis_id": gsis,
        "player_key": "P",
        "ticker": f"t{fs}",
        "floor_strike": fs,
        "yes_bid": bid,
        "yes_ask": ask,
        "captured_at": ts,
        "observed_at": ts,
        "source": source,
        "result": "yes",
    }


def test_run_kalshi_folds_crossed_rungs_into_the_payload():
    """A crossed Kalshi rung must reach the payload — the Kalshi path is not exempt."""
    t2 = KICK - timedelta(hours=2)
    db = _FakeDb(
        {
            # ordered: _SCALAR_SQL mentions the snapshots table too, so it must match first
            "r.result = 'scalar'": [],
            "FROM player_game_stats": [],
            "nfl_prop_ladder_snapshots": [
                _snap(t2, 199.5, 62, 66),
                _snap(t2, 224.5, 50, 54),
                _snap(t2, 249.5, 31, 35),
                _snap(t2, 274.5, 20, 24),
                _snap(t2, 299.5, 40, 30),  # CROSSED: ask < bid
            ],
        }
    )
    inp = mod.ScoreInputs(
        kick={GAME_KEY: (GAME_ID, KICK)},
        realized={("00-0000001", GAME_ID): 262.0},
        hist={},
        box_score_games=frozenset({GAME_ID}),
        stat="passing_yards",
        unit="yards",
        prior_mean=215.0,
        prior_sd=75.0,
    )
    with caplog_at_warning() as records:
        primary, _secondary, extras = mod._run_kalshi(
            db, inp, series="KXNFLPASSYDS", season=2025, anchors=(2.0, 24.0)
        )
    # score_all threads a REAL player-game identity, not the "<unidentified>" default
    assert any(f"{GAME_KEY}/00-0000001/passing_yards" in r.getMessage() for r in records)
    assert primary[0]["eligible"] is True  # the 4 sound rungs still clear the gate
    assert extras["crossed_rungs"]["primary"] == 1
    # at T-24h nothing anchors, so executable_ev never runs and nothing is crossed
    assert extras["crossed_rungs"]["secondary"] == 0


def test_write_report_writes_json_and_markdown(tmp_path):
    payload = {
        "season": 2026,
        "series": "KXNFLPASSYDS",
        "label": "preseason",
        "anchor_hours": 2.0,
        "market_source": "kalshi",
        "scalar_void": [{"ticker": "t1"}],
        **mod.summarise(
            [
                {
                    "game_id": "g1",
                    "eligible": True,
                    "market_mtb": 0.30,
                    "market_crps": 40.0,
                    "empirical_player_mtb": 0.25,
                    "empirical_player_crps": 45.0,
                    "exec_ev_cents": 2.0,
                },
            ]
        ),
    }
    out = tmp_path / "nested" / "paired_read_2026_preseason.json"
    mod.write_report(out, payload)
    assert out.exists() and out.with_suffix(".md").exists()
    back = json.loads(out.read_text())
    assert back["market_source"] == "kalshi"
    assert back["n_eligible"] == 1
    assert back["models"]["empirical_player"]["executable_ev_mean_cents"] == 2.0
    md = out.with_suffix(".md").read_text()
    assert "KXNFLPASSYDS" in md and "preseason" in md and "scalar-settled markets 1" in md


def _no_constants(token):
    raise AssertionError(f"non-JSON constant in the payload: {token}")


def test_write_report_maps_non_finite_floats_to_null(tmp_path):
    """An empty read's bootstrap returns NaN, and json.dumps writes a bare `NaN`
    token — which is not JSON, so jq/Go/jsonb reject the ONE artifact the run exists
    to leave behind. Mutation (2026-08-30): dropping json_safe writes `NaN` and
    parse_constant fires."""
    payload = {
        "season": 2026,
        "series": "KXNFLPASSYDS",
        "label": "empty",
        "anchor_hours": 2.0,
        "n_ladders": 0,
        "n_eligible": 0,
        "n_games": 0,
        "skips": {},
        "scalar_void": [],
        "market": {"mtb_mean": None, "crps_mean": float("inf")},
        "models": {
            "empirical_player": {
                "mtb_excess_mean": float("nan"),
                "mtb_excess_ci95": [float("nan"), float("-inf")],
                "crps_excess_mean": None,
                "executable_ev_mean_cents": None,
            }
        },
    }
    out = tmp_path / "paired_read.json"
    mod.write_report(out, payload)
    back = json.loads(out.read_text(), parse_constant=_no_constants)
    m = back["models"]["empirical_player"]
    assert m["mtb_excess_mean"] is None
    assert m["mtb_excess_ci95"] == [None, None]
    assert back["market"]["crps_mean"] is None
    assert "nan" not in out.with_suffix(".md").read_text().lower()
    # json_safe is pure — the caller's dict is not mutated out from under it
    assert math.isnan(payload["models"]["empirical_player"]["mtb_excess_mean"])


# --- Ruling 16b: the in-season paired read must SEE the live snapshots ---------


def test_load_snapshots_prefers_candlestick_per_ticker_and_falls_back_to_live():
    """Against HEAD this test is impossible to pass: `_LADDERS_SQL` filtered
    `source = 'candlestick'`, so an in-season ticker that only ever had live
    captures produced zero ladders and the Sep-22 look read n=0."""
    rows = [
        _snap_row("t1", "00-0000001", "yes", source="live", floor_strike=199.5),
        _snap_row("t1", "00-0000001", "yes", source="candlestick", floor_strike=199.5),
        _snap_row("t2", "00-0000002", "no", source="live", floor_strike=224.5),
        _snap_row("t2", "00-0000002", "no", source="live", floor_strike=249.5),
    ]
    db = _FakeDb({"nfl_prop_ladder_snapshots": rows})
    ladders, unresolved, nonbinary, census = mod.load_snapshots(db, series="KXNFLPASSYDS")
    assert (unresolved, nonbinary) == (0, 0)
    assert census == {
        "tickers_candlestick": 1,
        "tickers_live": 1,
        "superseded_live_rows": 1,
        "unknown_source_rows": 0,
        "excluded_by_result": {},
        "no_result_row": 0,
        "no_result_row_tickers": 0,
    }
    k1 = mod.LadderKey(GAME_KEY, "00-0000001", "passing_yards", "KXNFLPASSYDS")
    k2 = mod.LadderKey(GAME_KEY, "00-0000002", "passing_yards", "KXNFLPASSYDS")
    assert [r["source"] for r in ladders[k1]] == ["candlestick"]  # candlestick supersedes live
    assert [r["source"] for r in ladders[k2]] == ["live", "live"]  # live-only ticker is USED
    assert sorted(r["ticker"] for r in ladders[k1] + ladders[k2]) == ["t1", "t2", "t2"]


def test_preferred_source_rows_drops_and_counts_an_unknown_source(caplog):
    rows = [
        _snap_row("t1", "00-0000001", "yes", source="live"),
        _snap_row("t1", "00-0000001", "yes", source="guess"),
    ]
    with caplog.at_level(logging.WARNING, logger="nfl_props.score"):
        kept, census = mod.preferred_source_rows(rows)
    assert len(kept) == 1 and kept[0]["source"] == "live"
    assert census["unknown_source_rows"] == 1
    assert "outside" in caplog.text and "t1" in caplog.text


def test_verdict_and_exit_code_are_pinned_on_an_empty_read():
    assert mod.verdict({"n_ladders": 0, "n_eligible": 0}) == "unmeasurable"
    assert mod.exit_code({"n_ladders": 0, "n_eligible": 0}) == 2
    # ladders were READ but every one was skipped: still unmeasurable (keyed on
    # n_eligible, not n_ladders — otherwise an all-skipped week exits 0).
    assert mod.verdict({"n_ladders": 7, "n_eligible": 0}) == "unmeasurable"
    assert mod.exit_code({"n_ladders": 7, "n_eligible": 0}) == 2
    assert mod.verdict({"n_ladders": 3, "n_eligible": 3}) == "measurable"
    assert mod.exit_code({"n_ladders": 3, "n_eligible": 1}) == 0


class _EmptyDb:
    """Every query returns zero rows — the in-season failure mode this look had."""

    def fetch_all_dicts(self, query, params=None):
        return []


def test_main_writes_an_unmeasurable_payload_and_exits_2(monkeypatch, tmp_path, caplog):
    out = tmp_path / "paired_read.json"
    monkeypatch.setattr(mod.SibylDatabase, "from_env", staticmethod(lambda *a, **k: _EmptyDb()))
    monkeypatch.setattr(
        sys,
        "argv",
        ["score_nfl_prop_history.py", "--season", "2026", "--out", str(out), "--label", "empty"],
    )
    with caplog.at_level(logging.ERROR, logger="nfl_props.score"), pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    # parse_constant fires on NaN/Infinity: the artifact an unmeasurable run leaves
    # behind must be readable by a strict parser (Ruling 33c)
    payload = json.loads(out.read_text(), parse_constant=_no_constants)
    assert payload["verdict"] == "unmeasurable"
    assert payload["n_ladders"] == 0 and payload["n_eligible"] == 0
    assert payload["snapshot_census"]["tickers_candlestick"] == 0
    assert "UNMEASURABLE" in caplog.text


def test_load_snapshots_counts_rotated_out_under_its_own_census_key(caplog):
    """Ruling 19: a 404'd market is excluded like `scalar` — and visible as itself,
    never folded into an undifferentiated "no result" lump."""
    rows = [
        _snap_row("t1", "00-0000001", "yes"),
        _snap_row("t2", "00-0000001", "rotated_out"),
        _snap_row("t3", "00-0000001", "rotated_out"),
        _snap_row("t4", "00-0000001", "scalar"),
        _snap_row("t5", "00-0000001", ""),
    ]
    db = _FakeDb({"nfl_prop_ladder_snapshots": rows})
    with caplog.at_level(logging.WARNING, logger="nfl_props.score"):
        ladders, unresolved, nonbinary, census = mod.load_snapshots(db, series="KXNFLPASSYDS")
    assert unresolved == 0 and nonbinary == 4
    assert census["excluded_by_result"] == {"rotated_out": 2, "scalar": 1, "": 1}
    assert sum(len(v) for v in ladders.values()) == 1  # only the 'yes' row survives
    assert "rotated_out" in caplog.text


# --- Ruling 22: a zero-involvement game is DATA, not a missing row -----------


def _four_rungs(ts):
    return [
        _row(ts, 19.5, 60, 64),
        _row(ts, 39.5, 40, 44),
        _row(ts, 59.5, 22, 26),
        _row(ts, 79.5, 10, 14),
    ]


def test_score_all_scores_a_zero_involvement_player_when_the_game_has_a_box_score():
    """A WR with 0 targets has no player_game_stats row. The game does, so the
    realized value IS 0 and every rung settles NO — dropping it as `no_realized`
    systematically excised the low tail of RECYDS/REC/RSHYDS."""
    key = mod.LadderKey(GAME_KEY, "00-0000009", "receiving_yards", "KXNFLRECYDS")
    rows = mod.score_all(
        {key: _four_rungs(KICK - timedelta(hours=3))},
        {GAME_KEY: (GAME_ID, KICK)},
        {},  # no realized row for this player
        {},
        anchor_hours=2.0,
        stat="receiving_yards",
        unit="yards",
        prior_mean=45.0,
        prior_sd=35.0,
        games_with_box_score={GAME_ID},
    )
    assert len(rows) == 1
    r = rows[0]
    assert "skip" not in r
    assert r["realized"] == 0.0 and r["zero_involvement"] is True
    assert r["n_rungs"] == 4 and r["eligible"] is True
    # mids .62/.42/.24/.12 vs obs 0/0/0/0 -> mean of the squared mids
    assert r["market_mtb"] == pytest.approx((0.62**2 + 0.42**2 + 0.24**2 + 0.12**2) / 4)
    assert mod.summarise(rows)["n_zero_involvement"] == 1


def test_score_all_skips_a_game_with_no_box_score_at_all():
    key = mod.LadderKey(GAME_KEY, "00-0000009", "receiving_yards", "KXNFLRECYDS")
    rows = mod.score_all(
        {key: _four_rungs(KICK - timedelta(hours=3))},
        {GAME_KEY: (GAME_ID, KICK)},
        {},
        {},
        anchor_hours=2.0,
        stat="receiving_yards",
        unit="yards",
        prior_mean=45.0,
        prior_sd=35.0,
        games_with_box_score=set(),  # nothing ingested for this game yet
    )
    assert rows == [
        {
            "game_key": GAME_KEY,
            "gsis_id": "00-0000009",
            "stat": "receiving_yards",
            "skip": "no_box_score",
        }
    ]
    assert mod.summarise(rows)["skips"] == {"no_box_score": 1}
    assert mod.summarise(rows)["n_zero_involvement"] == 0


def test_score_all_sportsbook_applies_the_same_zero_involvement_rule():
    key = mod.LadderKey(GAME_KEY, "00-0000009", "receiving_yards", "SPORTSBOOK")
    pairs = [(19.5, 0.62), (39.5, 0.42), (59.5, 0.24), (79.5, 0.12)]
    scored = mod.score_all_sportsbook(
        {key: pairs},
        {GAME_KEY: (GAME_ID, KICK)},
        {},
        {},
        stat="receiving_yards",
        unit="yards",
        prior_mean=45.0,
        prior_sd=35.0,
        games_with_box_score={GAME_ID},
    )
    assert scored[0]["realized"] == 0.0 and scored[0]["zero_involvement"] is True
    assert scored[0]["eligible"] is True
    skipped = mod.score_all_sportsbook(
        {key: pairs},
        {GAME_KEY: (GAME_ID, KICK)},
        {},
        {},
        stat="receiving_yards",
        unit="yards",
        prior_mean=45.0,
        prior_sd=35.0,
        games_with_box_score=set(),
    )
    assert skipped[0]["skip"] == "no_box_score"


def test_box_score_games_reads_distinct_game_ids_for_the_season():
    db = _FakeDb({"SELECT DISTINCT game_id": [{"game_id": GAME_ID}, {"game_id": "2025_14_NYJ_NE"}]})
    assert mod.box_score_games(db, season=2025) == frozenset({GAME_ID, "2025_14_NYJ_NE"})
    assert db.calls[0][1] == (2025,)


def test_anchor_whole_ladder_unquoted_is_no_anchor_not_a_partial_shred(caplog):
    """Every rung post-cutoff ⇒ None (the caller records skips['no_anchor']); the
    PARTIAL-shred key must NOT be incremented and the log line is INFO, not WARNING —
    at T-24h this is the common case and it must not bury the partial signal."""
    rows = [
        _row(KICK - timedelta(minutes=30), 199.5, 62, 66),
        _row(KICK - timedelta(minutes=20), 249.5, 31, 35),
    ]
    census: dict[str, int] = {}
    with caplog.at_level(logging.INFO, logger="nfl_props.score"):
        got = mod.anchor_snapshot(rows, KICK, hours_before=2, census=census, ladder_id="L/x/y")
    assert got is None
    assert census == {}
    assert [r.levelno for r in caplog.records if "no_anchor" in r.getMessage()] == [logging.INFO]
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]


def test_fmt_ev_renders_none_as_unmeasured_and_floats_with_cents():
    assert mod._fmt_ev(None) == "unmeasured"
    assert mod._fmt_ev(-3.2) == "-3.20¢"
    assert mod._fmt_ev(0.0) == "0.00¢"


# --- the first-N / through-week cutoff (prereg §5, 2026-10-19: "First 19, then week 6") ---

_KICK0 = datetime(2026, 9, 13, 17, 0, tzinfo=UTC)


def _cut_game(i: int, *, week: int | None = None) -> tuple[str, str]:
    wk = week if week is not None else 1 + i // 16
    return f"2026_{wk:02d}_A{i:02d}_H{i:02d}", f"2026-K{i:02d}"


def _cut_kick(n: int, **over: float) -> dict[str, tuple[str, datetime]]:
    kick = {}
    for i in range(n):
        gid, gk = _cut_game(i)
        kick[gk] = (gid, _KICK0 + timedelta(hours=float(over.get(gid, i))))
    return kick


def _eligible(gk: str, gid: str, *, mtb: float = 0.20) -> dict:
    return {
        "game_key": gk,
        "gsis_id": "00-0000001",
        "stat": "passing_yards",
        "game_id": gid,
        "eligible": True,
        "market_mtb": mtb,
        "empirical_player_mtb": mtb + 0.01,
        "market_crps": 1.0,
        "empirical_player_crps": 1.0,
        "exec_ev_cents": None,
    }


def test_first_n_keeps_the_first_n_eligible_games_by_kickoff():
    kick = _cut_kick(25)
    rows = [_eligible(gk, gid) for gk, (gid, _) in kick.items()]
    kept, _, meta = mod.cut_to_clusters(rows, [], kick, first_n=19)
    assert mod.summarise(kept)["n_games"] == 19
    want = sorted(kick.values(), key=lambda v: (v[1], v[0]))[:19]
    assert {r["game_id"] for r in kept} == {gid for gid, _ in want}
    assert meta["first_n_clusters"] == 19
    assert meta["n_clusters"] == 19
    assert meta["last_kickoff"] == want[-1][1].isoformat()
    assert meta["rows_outside_cutoff"] == 6


def test_a_kickoff_tie_at_the_cut_is_broken_by_game_id():
    kick = _cut_kick(3)
    (g0, _), (g1, _), (g2, _) = kick.values()
    kick = {gk: (gid, _KICK0) for gk, (gid, _) in kick.items()}  # all three at one kickoff
    rows = [_eligible(gk, gid) for gk, (gid, _) in kick.items()]
    kept, _, _ = mod.cut_to_clusters(rows, [], kick, first_n=2)
    assert {r["game_id"] for r in kept} == set(sorted([g0, g1, g2])[:2])


def test_a_game_with_no_eligible_ladder_inside_the_cut_stays_in_the_census():
    """Its skip and no_market rows are census, not clusters: they stay in the read so the
    skip counts describe the same span, and they never count toward N."""
    kick = _cut_kick(4)
    (gk0, (g0, _)), (gk1, (g1, _)), (gk2, (g2, _)), (gk3, (g3, _)) = kick.items()
    rows = [
        _eligible(gk0, g0),
        {"game_key": gk1, "gsis_id": "x", "stat": "passing_yards", "skip": "no_box_score"},
        {**_eligible(gk1, g1), "eligible": False},
        _eligible(gk2, g2),
        _eligible(gk3, g3),
    ]
    kept, _, meta = mod.cut_to_clusters(rows, [], kick, first_n=2)
    s = mod.summarise(kept)
    assert s["n_games"] == 2
    assert s["skips"] == {"no_box_score": 1, "no_market": 1}
    assert meta["rows_outside_cutoff"] == 1  # only g3's row


def test_the_last_chosen_games_census_rows_are_inside_the_cut():
    """A skipped ladder of the N-th game itself is in the span (the edge is inclusive)."""
    kick = _cut_kick(3)
    (gk0, (g0, _)), (gk1, (g1, _)), (gk2, (g2, _)) = kick.items()
    rows = [
        _eligible(gk0, g0),
        _eligible(gk1, g1),
        {**_eligible(gk1, g1), "eligible": False},  # the 2nd (last chosen) game's no_market
        _eligible(gk2, g2),
    ]
    kept, _, meta = mod.cut_to_clusters(rows, [], kick, first_n=2)
    assert mod.summarise(kept)["skips"] == {"no_market": 1}
    assert meta["rows_outside_cutoff"] == 1


def test_the_week_cut_keeps_census_rows_inside_its_weeks_only():
    kick = _cut_kick(40)
    items = list(kick.items())
    rows = [_eligible(gk, gid) for gk, (gid, _) in items]
    rows.append(
        {"game_key": items[20][0], "gsis_id": "x", "stat": "passing_yards", "skip": "no_box_score"}
    )  # week 2
    rows.append(
        {"game_key": items[35][0], "gsis_id": "x", "stat": "passing_yards", "skip": "no_box_score"}
    )  # week 3
    kept, _, _ = mod.cut_to_clusters(rows, [], kick, through_week=2)
    assert mod.summarise(kept)["skips"] == {"no_box_score": 1}


def test_an_unplaceable_row_is_kept_and_counted():
    """A no_kickoff row has no game and no kickoff: it cannot be placed in kickoff order, so
    it stays in the skip census, counted as unplaceable."""
    kick = _cut_kick(2)
    rows = [_eligible(gk, gid) for gk, (gid, _) in kick.items()]
    rows.append(
        {"game_key": "2026-NOPE", "gsis_id": "x", "stat": "passing_yards", "skip": "no_kickoff"}
    )
    kept, _, meta = mod.cut_to_clusters(rows, [], kick, first_n=1)
    assert mod.summarise(kept)["skips"] == {"no_kickoff": 1}
    assert meta["unplaceable_rows"] == 1


def test_through_week_keeps_games_up_to_and_including_that_week():
    kick = _cut_kick(40)  # weeks 1, 2, 3 (16 games each, 8 in week 3)
    rows = [_eligible(gk, gid) for gk, (gid, _) in kick.items()]
    kept, _, meta = mod.cut_to_clusters(rows, [], kick, through_week=2)
    assert mod.summarise(kept)["n_games"] == 32
    assert meta["through_week"] == 2


def test_the_secondary_read_is_cut_to_the_primary_reads_games():
    kick = _cut_kick(5)
    items = list(kick.items())
    primary = [_eligible(gk, gid) for gk, (gid, _) in items[1:]]  # game 0 not eligible at T-2h
    secondary = [_eligible(gk, gid) for gk, (gid, _) in items]  # but it is at T-24h
    kept, kept2, _ = mod.cut_to_clusters(primary, secondary, kick, first_n=2)
    assert {r["game_id"] for r in kept2} == {r["game_id"] for r in kept}
    assert items[0][1][0] not in {r["game_id"] for r in kept2}


def test_the_cut_never_reads_an_outcome_value():
    """Selection uses eligibility and kickoff only; the scores (outcome-derived) can move
    freely without moving the cut."""
    kick = _cut_kick(10)
    a = [_eligible(gk, gid, mtb=0.10) for gk, (gid, _) in kick.items()]
    b = [_eligible(gk, gid, mtb=0.90 - 0.07 * i) for i, (gk, (gid, _)) in enumerate(kick.items())]
    pick = lambda rows: {r["game_id"] for r in mod.cut_to_clusters(rows, [], kick, first_n=4)[0]}  # noqa: E731
    assert pick(a) == pick(b)


def test_no_cutoff_leaves_the_read_untouched():
    kick = _cut_kick(5)
    rows = [_eligible(gk, gid) for gk, (gid, _) in kick.items()]
    kept, kept2, meta = mod.cut_to_clusters(rows, rows, kick)
    assert kept == rows and kept2 == rows
    assert meta is None


def test_main_records_the_cutoff_in_the_payload(monkeypatch, tmp_path):
    out = tmp_path / "paired_read.json"
    monkeypatch.setattr(mod.SibylDatabase, "from_env", staticmethod(lambda *a, **k: _EmptyDb()))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "score_nfl_prop_history.py",
            "--out",
            str(out),
            "--label",
            "first19",
            "--first-n-clusters",
            "19",
        ],
    )
    with pytest.raises(SystemExit):
        mod.main()
    payload = json.loads(out.read_text(), parse_constant=_no_constants)
    assert payload["cutoff"]["first_n_clusters"] == 19
    assert payload["cutoff"]["n_clusters"] == 0


def test_main_without_a_cutoff_records_none(monkeypatch, tmp_path):
    out = tmp_path / "paired_read.json"
    monkeypatch.setattr(mod.SibylDatabase, "from_env", staticmethod(lambda *a, **k: _EmptyDb()))
    monkeypatch.setattr(sys, "argv", ["score_nfl_prop_history.py", "--out", str(out)])
    with pytest.raises(SystemExit):
        mod.main()
    assert json.loads(out.read_text(), parse_constant=_no_constants)["cutoff"] is None


def test_first_n_follows_kickoff_order_not_game_id_order():
    """Real ids sort by week and team letters, not by kickoff: the lexically first game
    here kicks off last, so the first 2 by kickoff are games 1 and 2."""
    gid0 = _cut_game(0)[0]
    kick = _cut_kick(3, **{gid0: 30})
    rows = [_eligible(gk, gid) for gk, (gid, _) in kick.items()]
    kept, _, meta = mod.cut_to_clusters(rows, [], kick, first_n=2)
    assert gid0 not in {r["game_id"] for r in kept}
    assert meta["games"] == [_cut_game(1)[0], _cut_game(2)[0]]


def test_a_census_only_game_after_the_edge_is_excluded_and_counted():
    kick = _cut_kick(4)
    (gk0, (g0, _)), (gk1, (g1, _)), (gk2, (g2, _)), (gk3, (g3, _)) = kick.items()
    rows = [
        _eligible(gk0, g0),
        _eligible(gk1, g1),
        {"game_key": gk2, "gsis_id": "x", "stat": "passing_yards", "skip": "no_box_score"},
        _eligible(gk3, g3),
    ]
    kept, _, meta = mod.cut_to_clusters(rows, [], kick, first_n=2)
    assert mod.summarise(kept)["skips"] == {}
    assert meta["rows_outside_cutoff"] == 2  # g2's skip row and g3's ladder


def test_the_secondary_census_rows_follow_the_span():
    kick = _cut_kick(3)
    (gk0, (g0, _)), (gk1, (g1, _)), (gk2, (g2, _)) = kick.items()
    primary = [_eligible(gk0, g0), _eligible(gk1, g1), _eligible(gk2, g2)]
    skip = {"gsis_id": "x", "stat": "passing_yards", "skip": "no_anchor"}
    secondary = [{**skip, "game_key": gk1}, {**skip, "game_key": gk2}]
    _, kept2, meta = mod.cut_to_clusters(primary, secondary, kick, first_n=2)
    assert [r["game_key"] for r in kept2] == [gk1]
    assert meta["secondary_rows_outside_cutoff"] == 1


def test_the_week_cut_keeps_a_census_only_game_at_the_end_of_its_last_week():
    kick = _cut_kick(32)  # weeks 1 and 2, 16 games each
    items = list(kick.items())
    rows = [_eligible(gk, gid) for gk, (gid, _) in items[:31]]
    last_gk = items[31][0]  # week 2's last game: census only, no later eligible game
    rows.append(
        {"game_key": last_gk, "gsis_id": "x", "stat": "passing_yards", "skip": "no_box_score"}
    )
    kept, _, _ = mod.cut_to_clusters(rows, [], kick, through_week=2)
    assert mod.summarise(kept)["skips"] == {"no_box_score": 1}


def test_the_payload_says_its_runner_censuses_are_season_wide():
    kick = _cut_kick(2)
    rows = [_eligible(gk, gid) for gk, (gid, _) in kick.items()]
    _, _, meta = mod.cut_to_clusters(rows, [], kick, first_n=1)
    assert meta["census_scope"] == (
        "every runner census and extras key is season-wide, not cut "
        "(Kalshi: snapshot_census, anchor_census, crossed_rungs, scalar_void, "
        "n_unresolved_rows, n_nonbinary_rows; "
        "sportsbook: sportsbook_census, crossed_rungs, scalar_void)"
    )


@pytest.mark.parametrize(
    "extra",
    [
        ["--first-n-clusters", "0"],
        ["--first-n-clusters", "-1"],
        ["--first-n-clusters", "x"],
        ["--through-week", "0"],
        ["--first-n-clusters", "19", "--through-week", "6"],
    ],
    ids=["n=0", "n=-1", "n=x", "week=0", "both"],
)
def test_an_invalid_cut_exits_2_before_reading(monkeypatch, tmp_path, extra):
    calls = []
    monkeypatch.setattr(
        mod.SibylDatabase, "from_env", staticmethod(lambda *a, **k: calls.append(1))
    )
    monkeypatch.setattr(
        sys, "argv", ["score_nfl_prop_history.py", "--out", str(tmp_path / "x.json"), *extra]
    )
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2
    assert calls == []
