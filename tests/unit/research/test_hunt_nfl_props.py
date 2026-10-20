"""The shared NFL props decision view (hunt PLAN §6; H3 spec §2a guards 1-8).

Pure core, no database: each test feeds ``build_view`` game rows and live snapshot rows
shaped like ``nfl_prop_ladder_snapshots`` / ``games`` on gmk, and reads what the view emits
for e2's harness (``scripts/hunt/run_spec.py`` ``load_book`` / ``load_outcomes``).
"""

from __future__ import annotations

import importlib.util
import inspect
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.research import hunt_nfl_props as view

REPO = Path(__file__).resolve().parents[3]

#: Washington at San Francisco, 2026 week 6 (gmk ``games``, read 2026-10-19).
KICK = datetime(2026, 10, 20, 0, 15, tzinfo=UTC)
GAME_ID = "2026_06_WAS_SF"
GAME_KEY = "2026-OCT19-WASSF"
SERIES = ("KXNFLPASSYDS", "KXNFLRECYDS")


def _game(game_id: str = GAME_ID, *, kickoff: datetime = KICK, week: int = 6, **kw: Any) -> dict:
    away, home = game_id.split("_")[2:4]
    return {
        "game_id": game_id,
        "season": 2026,
        "week": week,
        "game_type": "REG",
        "home_team": kw.get("home", home),
        "away_team": kw.get("away", away),
        "kickoff": kickoff,
    }


def _snap(
    observed: datetime,
    *,
    strike: float = 174.5,
    series: str = "KXNFLPASSYDS",
    player: str = "SFBPURDY13",
    game_key: str = GAME_KEY,
    bid: int | None = 40,
    ask: int | None = 44,
    captured: datetime | None = None,
    **kw: Any,
) -> dict:
    captured = captured or observed.replace(minute=0, second=0, microsecond=0)
    yy_mon_dd = game_key[2:4] + game_key[5:10]
    event = f"{series}-{yy_mon_dd}{game_key[11:]}"
    return {
        "captured_at": captured,
        "observed_at": observed,
        "ticker": kw.get("ticker", f"{event}-{player}-{int(strike + 0.5)}"),
        "event_ticker": event,
        "series": series,
        "player_key": player,
        "gsis_id": kw.get("gsis_id", f"gsis-{player}"),
        "game_key": game_key,
        "floor_strike": strike,
        "yes_bid": bid,
        "yes_ask": ask,
        "yes_bid_size": kw.get("bid_size", 10),
        "yes_ask_size": kw.get("ask_size", 10),
        "status": kw.get("status", "active"),
        "source": kw.get("source", "live"),
    }


def _hour(h: int, m: int = 7, s: int = 0, *, day: int = 19) -> datetime:
    return datetime(2026, 10, day, h, m, s, tzinfo=UTC)


def _kick(*games: dict) -> dict[str, tuple[str, datetime]]:
    class _Db:
        def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict]:
            return list(games)

    return view.kickoff_index(_Db(), season=2026)


def _build(snaps: list[dict], games: list[dict] | None = None, **kw: Any) -> view.View:
    games = games if games is not None else [_game()]
    return view.build_view(games, snaps, _kick(*games), series=kw.pop("series", SERIES), **kw)


def _anchor_ladder(observed: datetime = _hour(22), **kw: Any) -> list[dict]:
    """A two-rung ladder at ``observed`` (the T-2h batch by default: T-2h is 22:15Z)."""
    return [_snap(observed, strike=174.5, **kw), _snap(observed, strike=199.5, **kw)]


# --- guard 1: the ladder grain is (captured_at, series, game_key, player_key) -------------


def test_two_players_in_one_event_are_two_ladders():
    snaps = _anchor_ladder(player="SFBPURDY13") + _anchor_ladder(player="WASJDANIELS5")
    v = _build(snaps)
    (d,) = v.decisions
    ladders = {r["ladder"] for r in d["features"]["rungs"].values()}
    events = {s["event_ticker"] for s in snaps}
    assert len(events) == 1  # one event_ticker holds both players
    assert ladders == {
        f"{next(iter(events))}|SFBPURDY13",
        f"{next(iter(events))}|WASJDANIELS5",
    }
    assert v.per_game[0]["ladders"] == 2


# --- guard 2: Δ is the same read --------------------------------------------------------


#: One microsecond, the finest step a timestamp carries: each bound is pinned at the exact
#: instant from both sides, so a constant moved by any fraction of a second goes red.
TICK = timedelta(microseconds=1)


@pytest.mark.parametrize(
    ("gap", "kept"),
    [(timedelta(seconds=5), True), (timedelta(seconds=5) + TICK, False)],
)
def test_a_ladder_whose_rungs_are_more_than_5_s_apart_is_excluded_and_counted(gap, kept):
    assert view.DELTA_LADDER_S == 5.0
    snaps = [
        _snap(_hour(22), strike=174.5),
        _snap(_hour(22) + gap, strike=199.5),
        _snap(_hour(22), strike=174.5, player="WASJDANIELS5"),
    ]
    v = _build(snaps)
    rungs = v.decisions[0]["features"]["rungs"]
    assert any(r["player_key"] == "SFBPURDY13" for r in rungs.values()) is kept
    assert v.census["skew_gt_delta"] == (0 if kept else 1)


@pytest.mark.parametrize(
    ("gap", "kept"),
    [(timedelta(seconds=10), True), (timedelta(seconds=10) + TICK, False)],
)
def test_a_series_read_more_than_10_s_from_the_batch_is_excluded_and_counted(gap, kept):
    assert view.DELTA_SERIES_S == 10.0
    snaps = _anchor_ladder() + _anchor_ladder(
        _hour(22) + gap, series="KXNFLRECYDS", player="SFGKITTLE85"
    )
    v = _build(snaps)
    series = {r["series"] for r in v.decisions[0]["features"]["rungs"].values()}
    assert ("KXNFLRECYDS" in series) is kept
    assert v.census["cross_series_skew"] == (0 if kept else 1)


# --- guard 3: the anchor is bounded to (T-3h, T-2h] -------------------------------------


@pytest.mark.parametrize(
    ("observed", "anchored"),
    [
        (KICK - timedelta(hours=2), True),  # T-2h exactly
        (KICK - timedelta(hours=2) + timedelta(seconds=1), False),  # after T-2h
        (KICK - timedelta(hours=3) + timedelta(seconds=1), True),
        (KICK - timedelta(hours=3), False),  # T-3h exactly: the open end
    ],
)
def test_the_anchor_is_the_last_batch_in_the_open_closed_window(observed, anchored):
    v = _build(_anchor_ladder(observed))
    assert bool(v.decisions) is anchored
    assert v.census["no_anchor"] == (0 if anchored else 1)


def test_a_game_with_no_batch_in_the_window_never_falls_back_to_an_older_one():
    """2026_04_PIT_CLE: its T-2h hour is missing, and the unbounded rule silently took the
    batch 3h08m out. Here the only pre-window batch is T-3h08m: no decision, counted."""
    v = _build(_anchor_ladder(KICK - timedelta(hours=3, minutes=8)))
    assert v.decisions == []
    assert v.census["no_anchor"] == 1
    assert v.per_game[0]["no_anchor"] == 1


def test_the_anchor_is_the_latest_batch_in_the_window():
    snaps = _anchor_ladder(_hour(21, 20)) + _anchor_ladder(_hour(22), bid=41)
    v = _build(snaps)
    assert v.decisions[0]["features_as_of"] == _hour(22).isoformat()


def test_the_anchor_batch_is_the_latest_captured_at_not_the_latest_read():
    """Panel r1 F3: the anchor batch is the newest captured_at with a read in the window. Here
    the two orders disagree: the 21:00 bucket is read at 22:14 (the later read) and the 22:00
    bucket at 22:07 (the later capture). The 22:00 bucket anchors."""
    old = _anchor_ladder(_hour(22, 14), captured=_hour(21, 0), bid=11)
    new = _anchor_ladder(_hour(22, 7), captured=_hour(22, 0), bid=22)
    assert max(r["observed_at"] for r in old) > max(r["observed_at"] for r in new)
    assert old[0]["captured_at"] < new[0]["captured_at"]
    v = _build(old + new)
    (d,) = v.decisions
    assert d["features_as_of"] == _hour(22, 7).isoformat()
    assert d["decision_ts"] == _hour(22, 7, 1).isoformat()
    assert "by captured_at" in v.meta["anchor"]
    assert "latest hourly batch (by ``captured_at``)" in " ".join((view.__doc__ or "").split())


def test_the_anchor_reads_observed_at_not_captured_at():
    """Ruling 31: a 22:16 quote in the 22:00 bucket is after T-2h (22:15)."""
    v = _build(_anchor_ladder(_hour(22, 16), captured=_hour(22, 0)))
    assert v.decisions == []
    assert v.census["no_anchor"] == 1


#: A 20:25Z kickoff (T-2h = 18:25Z), for the review's re-run and straddle cases.
LATE = datetime(2026, 10, 25, 20, 25, tzinfo=UTC)
LATE_GAME = _game("2026_07_NYJ_NE", kickoff=LATE, week=7)
LATE_KEY = "2026-OCT25-NYJNE"


def _at(h: int, m: int, s: int = 0) -> datetime:
    return datetime(2026, 10, 25, h, m, s, tzinfo=UTC)


def test_a_same_hour_rerun_cannot_move_the_decision_past_t_minus_2h():
    """Review F1: a re-run inside the hour lands in the same captured_at bucket with its own
    observed_at (capture's upsert never rewrites it). A ladder read at 18:37, after T-2h,
    is excluded and counted; decision_ts stays at the 18:07 read, inside the window."""
    snaps = _anchor_ladder(_at(18, 7), game_key=LATE_KEY) + [
        _snap(_at(18, 37), strike=1.5, player="P2", game_key=LATE_KEY, captured=_at(18, 0))
    ]
    v = _build(snaps, [LATE_GAME])
    (d,) = v.decisions
    assert d["decision_ts"] == _at(18, 7, 1).isoformat()
    assert {r["player_key"] for r in d["features"]["rungs"].values()} == {"SFBPURDY13"}
    assert v.census["anchor_read_outside_window"] == 1


def test_a_late_read_inside_the_window_is_still_one_read_or_excluded():
    """The same re-run inside the window, 13 min after the batch's first read: not the same
    read, so excluded and counted (cross_series_skew), and every kept quote stays fresh."""
    snaps = _anchor_ladder(_at(18, 7), game_key=LATE_KEY) + [
        _snap(_at(18, 20), strike=1.5, player="P2", game_key=LATE_KEY, captured=_at(18, 0))
    ]
    v = _build(snaps, [LATE_GAME])
    (d,) = v.decisions
    assert d["decision_ts"] == _at(18, 7, 1).isoformat()
    assert v.census["cross_series_skew"] == 1


def test_a_series_read_straddling_t_minus_2h_is_excluded_and_counted():
    """Review F6: S1 read at 18:24:58 is inside, S2 at 18:25:03 is after T-2h."""
    snaps = _anchor_ladder(_at(18, 24, 58), game_key=LATE_KEY) + _anchor_ladder(
        _at(18, 25, 3), series="KXNFLRECYDS", player="NEWR11", game_key=LATE_KEY
    )
    v = _build(snaps, [LATE_GAME])
    series = {r["series"] for r in v.decisions[0]["features"]["rungs"].values()}
    assert series == {"KXNFLPASSYDS"}
    assert v.census["anchor_read_outside_window"] == 1
    assert v.per_game[0]["anchor_read_outside_window"] == 1


def test_a_ladder_with_one_rung_read_after_t_minus_2h_is_counted_outside_the_window():
    """One ladder straddles the bound: rung 1.5 read at 18:07, rung 2.5 re-read at 18:37.
    The whole ladder is excluded, under the window reason (not the Δ one)."""
    snaps = [
        _snap(_at(18, 7), strike=1.5, game_key=LATE_KEY),
        _snap(_at(18, 37), strike=2.5, game_key=LATE_KEY, captured=_at(18, 0)),
        *_anchor_ladder(_at(18, 7), player="OTHER", game_key=LATE_KEY),
    ]
    v = _build(snaps, [LATE_GAME])
    assert {r["player_key"] for r in v.decisions[0]["features"]["rungs"].values()} == {"OTHER"}
    assert v.census["anchor_read_outside_window"] == 1
    assert v.census["cross_series_skew"] == 0


def test_the_batch_first_read_is_taken_inside_the_window():
    """A 21:10Z kickoff puts T-3h (18:10) inside the 18:00 hour. That hour's :07 read is
    outside the window; a re-run at 18:30 is inside. The Δ is measured from 18:30, so the
    18:30 ladder is kept and the 18:07 one is excluded for the window."""
    kick = datetime(2026, 10, 25, 21, 10, tzinfo=UTC)
    game = _game("2026_07_NYJ_NE", kickoff=kick, week=7)
    snaps = _anchor_ladder(_at(18, 7), game_key=LATE_KEY) + _anchor_ladder(
        _at(18, 30), player="RERUN", game_key=LATE_KEY, captured=_at(18, 0)
    )
    v = _build(snaps, [game])
    (d,) = v.decisions
    assert {r["player_key"] for r in d["features"]["rungs"].values()} == {"RERUN"}
    assert v.census["anchor_read_outside_window"] == 1
    assert v.census["cross_series_skew"] == 0


def test_completeness_counts_a_batch_read_just_after_kickoff_as_present():
    """Review F3: a 20:05Z kickoff's 20:00 batch is read at 20:07, after kickoff. It was
    captured, so it is present (it is not exported: the kickoff cut is a separate guard)."""
    kick = datetime(2026, 10, 25, 20, 5, tzinfo=UTC)
    game = _game("2026_07_NYJ_NE", kickoff=kick, week=7)
    snaps = []
    for h in range(15, 21):
        snaps += _anchor_ladder(_at(h, 7), game_key=LATE_KEY)
        snaps += _anchor_ladder(_at(h, 7), series="KXNFLRECYDS", player="NEWR11", game_key=LATE_KEY)
    row = _build(snaps, [game]).per_game[0]
    assert row["batches_spanned"] == 6  # 15..20 inside [14:05, 20:05)
    assert row["batches_present"] == 6
    assert row["batches_short_of_series"] == 0


# --- guard 4: the export is cut at kickoff ----------------------------------------------


def test_the_export_ends_strictly_before_kickoff_and_counts_the_in_play_rows():
    snaps = (
        _anchor_ladder()
        + _anchor_ladder(KICK - timedelta(seconds=1))
        + _anchor_ladder(KICK)
        + _anchor_ladder(KICK + timedelta(minutes=5))
    )
    v = _build(snaps)
    stamps = {s["observed_at"] for s in v.snapshots}
    assert max(stamps) == (KICK - timedelta(seconds=1)).isoformat()
    assert v.census["post_kickoff_rows"] == 4


def test_a_rung_with_no_later_pre_kickoff_quote_is_counted_no_next_snapshot():
    snaps = _anchor_ladder() + [_snap(_hour(23), strike=174.5), _snap(KICK, strike=199.5)]
    v = _build(snaps)
    assert v.census["no_next_snapshot"] == 1  # 199.5's only later quote is at kickoff
    assert v.per_game[0]["no_next_snapshot"] == 1


def _harness_fill(v: view.View, ticker: str, decision_ts: str) -> dict | None:
    """#2621's ``hunt.next_snapshot`` (cf9177088): the first snapshot at or after
    ``decision_ts``."""
    dts = datetime.fromisoformat(decision_ts)
    rows = sorted((s for s in v.snapshots if s["ticker"] == ticker), key=lambda s: s["observed_at"])
    return next((s for s in rows if datetime.fromisoformat(s["observed_at"]) >= dts), None)


def test_no_next_snapshot_counts_exactly_the_rungs_the_harness_cannot_fill():
    """Panel r1 F1: the harness fills at the first snapshot at or after decision_ts (the
    latest anchor read + 1 s), so a quote between a rung's own anchor read and decision_ts
    is no fill. X is read at 18:07:00, Y at 18:07:08, so decision_ts is 18:07:09; an earlier
    bucket's straggler for one X rung at 18:07:05 is after X's read but before decision_ts."""
    snaps = [
        _snap(_at(18, 7, 0), strike=1.5, player="X", game_key=LATE_KEY),
        _snap(_at(18, 7, 0), strike=2.5, player="X", game_key=LATE_KEY),
        _snap(_at(18, 7, 8), strike=1.5, player="Y", game_key=LATE_KEY),
        _snap(_at(18, 7, 8), strike=2.5, player="Y", game_key=LATE_KEY),
        _snap(_at(18, 7, 5), strike=1.5, player="X", game_key=LATE_KEY, captured=_at(17, 0)),
    ]
    v = _build(snaps, [LATE_GAME])
    (d,) = v.decisions
    assert d["decision_ts"] == _at(18, 7, 9).isoformat()
    unfillable = [t for t in d["tickers"] if _harness_fill(v, t, d["decision_ts"]) is None]
    assert len(unfillable) == 4
    assert v.census["no_next_snapshot"] == len(unfillable)
    assert v.per_game[0]["no_next_snapshot"] == 4


def test_a_quote_at_exactly_decision_ts_is_a_fill():
    """The harness's predicate is ``>=``: a quote stamped exactly decision_ts fills (here a
    straggler of the earlier 21:00 bucket, so the anchor read stays 22:07:00)."""
    snaps = _anchor_ladder() + _anchor_ladder(_hour(22, 7, 1), captured=_hour(21, 0))
    v = _build(snaps)
    (d,) = v.decisions
    assert d["decision_ts"] == _hour(22, 7, 1).isoformat()
    assert all(_harness_fill(v, t, d["decision_ts"]) is not None for t in d["tickers"])
    assert v.census["no_next_snapshot"] == 0


def test_the_export_carries_the_next_snapshot_after_the_decision():
    """The harness fills at the first snapshot at or after decision_ts."""
    snaps = _anchor_ladder() + _anchor_ladder(_hour(23))
    v = _build(snaps)
    stamps = sorted({s["observed_at"] for s in v.snapshots})
    assert stamps == [_hour(22).isoformat(), _hour(23).isoformat()]


def test_the_export_starts_120_s_before_the_earliest_anchor_read():
    assert view.EXPORT_LEAD_S == 120.0
    edge = _hour(22, 5, 0)  # exactly 120 s before the 22:07:00 anchor read
    snaps = (
        _anchor_ladder()
        # stragglers of the previous (21:00) batch, so the anchor read stays 22:07:00
        + [_snap(edge, strike=174.5, captured=_hour(21, 0))]  # 120 s before: kept
        + [_snap(edge - TICK, strike=174.5, captured=_hour(21, 0))]  # 120 s + 1 us: dropped
    )
    v = _build(snaps)
    stamps = {s["observed_at"] for s in v.snapshots}
    assert edge.isoformat() in stamps
    assert (edge - TICK).isoformat() not in stamps


# --- guard 5: a placeholder kickoff is refused ------------------------------------------


def _slate(n: int, kickoff: datetime, week: int = 18) -> list[dict]:
    teams = ["ARI", "ATL", "BAL", "BUF", "CAR", "CHI", "CIN", "CLE", "DAL", "DEN"]
    teams += ["DET", "GB", "HOU", "IND", "KC", "LV", "LAC", "MIA", "MIN", "NE"]
    return [
        _game(f"2026_{week:02d}_{teams[2 * i]}_{teams[2 * i + 1]}", kickoff=kickoff, week=week)
        for i in range(n)
    ]


@pytest.mark.parametrize(("n", "refused"), [(9, False), (10, True)])
def test_a_kickoff_shared_by_more_than_9_games_of_a_week_is_a_placeholder(n, refused):
    """Calibrated on gmk's 2026 schedule (2026-10-19): in weeks 1-16 no real kickoff slot
    holds more than 9 games, while week 18's 16 games share one placeholder kickoff. The
    spec's '> 3' would have refused 125 of 240 real week 1-16 games."""
    kickoff = datetime(2027, 1, 10, 18, 0, tzinfo=UTC)
    games = _slate(n, kickoff)
    first = games[0]
    gk = f"2027-JAN10-{first['away_team']}{first['home_team']}"
    v = _build(_anchor_ladder(kickoff - timedelta(hours=2), game_key=gk), games)
    assert bool(v.decisions) is not refused
    assert v.census["placeholder_kickoff"] == (n if refused else 0)
    assert view.PLACEHOLDER_SHARE == 9


# --- guard 6: the capture-completeness census per game -----------------------------------


def test_the_census_counts_missing_hours_and_short_batches():
    snaps = (
        _anchor_ladder(_hour(19))
        + _anchor_ladder(_hour(19), series="KXNFLRECYDS", player="SFGKITTLE85")
        # 20:00Z is missing entirely
        + _anchor_ladder(_hour(21))  # one of two series
        + _anchor_ladder(_hour(22))
        + _anchor_ladder(_hour(22), series="KXNFLRECYDS", player="SFGKITTLE85")
    )
    row = _build(snaps).per_game[0]
    # the hour starts in [kickoff - 6h, kickoff) = [18:15, 00:15): 19, 20, 21, 22, 23, 00
    assert row["batches_spanned"] == 6
    assert row["batches_present"] == 3  # 19, 21, 22
    assert row["batches_short_of_series"] == 1


def test_the_census_ignores_batches_outside_its_window():
    snaps = _anchor_ladder(_hour(18)) + _anchor_ladder()  # 18:00 is before 18:15
    row = _build(snaps).per_game[0]
    assert row["batches_present"] == 1
    assert row["batches_short_of_series"] == 1  # 22:00 has one of the two series


# --- guard 7: cadence is declared ------------------------------------------------------


def test_every_view_declares_the_cadence_bias():
    meta = _build(_anchor_ladder()).meta
    assert "hourly" in meta["known_biases"][0]


def test_every_meta_value_is_its_module_constant():
    since, until = KICK - timedelta(days=1), KICK + timedelta(days=1)
    meta = _build(_anchor_ladder(), since=since, until=until).meta
    assert meta == {
        "anchor": (
            "latest hourly batch (by captured_at) with a read whose observed_at is in "
            f"(kickoff - {view.ANCHOR_MAX_AGE_HOURS:g}h, kickoff - {view.ANCHOR_HOURS:g}h]"
        ),
        "delta_ladder_s": view.DELTA_LADDER_S,
        "delta_series_s": view.DELTA_SERIES_S,
        "export_lead_s": view.EXPORT_LEAD_S,
        "census_lookback_hours": view.CENSUS_LOOKBACK_HOURS,
        "placeholder_share": view.PLACEHOLDER_SHARE,
        "series": list(SERIES),
        "since": since.isoformat(),
        "until": until.isoformat(),
        "known_biases": list(view.KNOWN_BIASES),
    }
    assert "(kickoff - 3h, kickoff - 2h]" in meta["anchor"]


# --- guard 8: the view emits no cluster statistic --------------------------------------


def test_the_view_leaves_the_cluster_statistic_to_the_harness():
    """e2's harness computes T_g, m_g and the ratio per contract from its fills."""
    d = _build(_anchor_ladder()).decisions[0]
    assert set(d) == {
        "decision_id",
        "decision_ts",
        "cluster",
        "tickers",
        "features",
        "features_as_of",
    }


# --- the decision and its rows ------------------------------------------------------------


def test_one_decision_per_game_seen_through_the_anchor_batch():
    snaps = _anchor_ladder() + _anchor_ladder(_hour(22, 7, 3), series="KXNFLRECYDS", player="X1")
    (d,) = _build(snaps).decisions
    assert d["decision_id"] == f"{GAME_ID}|T-2h"
    assert d["cluster"] == GAME_ID
    assert d["features_as_of"] == _hour(22, 7, 3).isoformat()
    assert d["decision_ts"] == _hour(22, 7, 4).isoformat()  # the latest anchor read + 1 s
    assert d["tickers"] == sorted(d["tickers"]) and len(d["tickers"]) == 4
    rung = d["features"]["rungs"][d["tickers"][0]]
    assert set(rung) == {"ladder", "player_key", "series", "floor_strike"}


def test_candlestick_rows_are_never_seen():
    snaps = _anchor_ladder() + [_snap(_hour(22, 7, 1), strike=174.5, bid=90, source="candlestick")]
    v = _build(snaps)
    assert all(s["yes_bid"] != 90 for s in v.snapshots)
    assert v.census["non_live_rows"] == 1


def test_an_unresolved_player_or_inactive_rung_is_excluded_and_counted():
    snaps = (
        _anchor_ladder()
        + _anchor_ladder(player="NOBODY", gsis_id=None)
        + [_snap(_hour(22), strike=224.5, status="closed")]
    )
    v = _build(snaps)
    players = {r["player_key"] for r in v.decisions[0]["features"]["rungs"].values()}
    assert players == {"SFBPURDY13"}
    assert v.census["unresolved_player_ladders"] == 1
    assert v.census["rung_not_active"] == 1
    exported = {s["ticker"] for s in v.snapshots}
    assert exported and exported <= set(v.decisions[0]["tickers"])


def test_one_unresolved_rung_excludes_its_whole_ladder_and_is_counted():
    """A ladder is one player: a single rung with gsis_id NULL excludes every rung of it."""
    mixed = [
        _snap(_hour(22), strike=174.5, player="HALF", gsis_id=None),
        _snap(_hour(22), strike=199.5, player="HALF"),
    ]
    v = _build(_anchor_ladder() + mixed)
    rungs = v.decisions[0]["features"]["rungs"]
    assert {r["player_key"] for r in rungs.values()} == {"SFBPURDY13"}
    assert v.census["unresolved_player_ladders"] == 1
    assert v.per_game[0]["unresolved_player_ladders"] == 1
    assert not any("HALF" in s["ticker"] for s in v.snapshots)


def test_a_game_key_with_no_game_is_counted_no_kickoff():
    v = _build(_anchor_ladder() + _anchor_ladder(game_key="2026-AUG13-ARILV"))
    assert v.census["no_kickoff_game_keys"] == 1
    assert len(v.decisions) == 1


def test_only_regular_season_games_in_the_window_are_decided():
    early = _game("2026_05_NYG_WAS", kickoff=datetime(2026, 10, 11, 17, 0, tzinfo=UTC), week=5)
    snaps = _anchor_ladder() + _anchor_ladder(
        datetime(2026, 10, 11, 15, 0, tzinfo=UTC), game_key="2026-OCT11-NYGWAS"
    )
    v = _build(snaps, [_game(), early], since=datetime(2026, 10, 15, tzinfo=UTC))
    assert [d["cluster"] for d in v.decisions] == [GAME_ID]
    assert v.census["out_of_window_game_keys"] == 1


def test_a_postseason_game_is_not_decided():
    """2026's games table holds REG only today (272 of 272); nflverse adds WC/DIV/CON/SB
    rows later, and the view is for the regular season the forward clock counts."""
    v = _build(_anchor_ladder(), [_game() | {"game_type": "WC"}])
    assert v.decisions == []
    assert v.per_game == []


@pytest.mark.parametrize(
    ("since", "until", "decided"),
    [
        (KICK, None, True),  # since is inclusive
        (KICK + timedelta(seconds=1), None, False),
        (None, KICK + timedelta(seconds=1), True),
        (None, KICK, False),  # until is exclusive
    ],
)
def test_the_kickoff_window_is_closed_open(since, until, decided):
    v = _build(_anchor_ladder(), since=since, until=until)
    assert bool(v.decisions) is decided


def test_the_washington_game_joins_through_the_pinned_kickoff_index():
    """PR0's spelling fix: the venue's WAS key joins (red if a copy maps WAS to WSH only)."""
    assert _kick(_game())[GAME_KEY] == (GAME_ID, KICK)
    assert _build(_anchor_ladder()).decisions


def test_the_kickoff_index_is_the_scorers_byte_for_byte():
    """One join for the locked look and the hunt: the copy is pinned to the scorer's source
    (the script stays untouched until the step-0 look has run)."""
    spec = importlib.util.spec_from_file_location(
        "score_nfl_prop_history_pin", REPO / "scripts" / "score_nfl_prop_history.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["score_nfl_prop_history_pin"] = mod
    spec.loader.exec_module(mod)
    for name in ("kickoff_index", "_spellings"):
        assert inspect.getsource(getattr(view, name)) == inspect.getsource(getattr(mod, name))
    for name in ("_DB_TO_KALSHI", "_ALSO_AS_DB", "_MON", "_KICKOFF_SQL"):
        assert getattr(view, name) == getattr(mod, name)


# --- outcomes ---------------------------------------------------------------------------


def test_outcomes_map_yes_and_no_and_count_the_rest():
    rows = [
        {"ticker": "a", "result": "yes"},
        {"ticker": "b", "result": "no"},
        {"ticker": "c", "result": "scalar"},
        {"ticker": "d", "result": ""},
    ]
    out, census = view.outcome_rows(rows, tickers=["a", "b", "c", "d", "e"])
    assert out == [{"ticker": "a", "settled_side": "YES"}, {"ticker": "b", "settled_side": "NO"}]
    assert census == {"scalar_excluded": 1, "no_result": 2}


# --- the files e2's harness reads -------------------------------------------------------


def test_the_jsonl_files_carry_exactly_the_harness_fields(tmp_path):
    v = _build(_anchor_ladder() + _anchor_ladder(_hour(23)))
    paths = view.write_view(v, tmp_path)
    decisions = [json.loads(x) for x in paths["decisions"].read_text().splitlines()]
    snapshots = [json.loads(x) for x in paths["snapshots"].read_text().splitlines()]
    assert set(decisions[0]) == {
        "decision_id",
        "decision_ts",
        "cluster",
        "tickers",
        "features",
        "features_as_of",
    }
    assert set(snapshots[0]) == {
        "ticker",
        "observed_at",
        "yes_bid",
        "yes_ask",
        "yes_bid_size",
        "yes_ask_size",
    }
    for raw in (decisions[0]["decision_ts"], snapshots[0]["observed_at"]):
        assert datetime.fromisoformat(raw).tzinfo is not None  # the harness refuses naive
    census = json.loads(paths["census"].read_text())
    assert census["meta"]["placeholder_share"] == view.PLACEHOLDER_SHARE
    assert census["per_game"][0]["game_id"] == GAME_ID
