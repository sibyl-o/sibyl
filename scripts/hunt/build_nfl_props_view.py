"""Build the shared NFL props decision view for the hunt harness (PLAN §6).

Reads gmk's ``games`` and live ``nfl_prop_ladder_snapshots`` (SELECT only), and writes
``decisions.jsonl``, ``snapshots.jsonl`` and ``census.json`` under ``--out-dir``, in the
schema ``scripts/hunt/run_spec.py`` loads. The guards are in
``sibyl.research.hunt_nfl_props``.

Outcome-blind by default. ``--with-outcomes`` also reads ``nfl_prop_market_results`` for
the decision tickers and writes ``outcomes.jsonl``. A forward look runs that only after its
α is charged (ADR-032), so the flag is the one place this script can see a result.

    python scripts/hunt/build_nfl_props_view.py --since 2026-10-20T00:00:00Z \\
        --until 2026-11-10T00:00:00Z --out-dir data/hunt/nfl_props/fwd
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sibyl.research import hunt_nfl_props as view

logger = logging.getLogger(__name__)

GAMES_SQL = (
    "SELECT game_id, season, week, game_type, home_team, away_team, kickoff "
    "FROM games WHERE season = %s"
)
#: One game's live rows, bounded to the census window and as long again after kickoff.
SNAPSHOTS_SQL = (
    "SELECT captured_at, observed_at, ticker, event_ticker, series, player_key, gsis_id, "
    "game_key, floor_strike, yes_bid, yes_ask, yes_bid_size, yes_ask_size, status, source "
    "FROM nfl_prop_ladder_snapshots "
    "WHERE game_key = ANY(%s) AND series = ANY(%s) AND source = 'live' "
    "AND observed_at >= %s AND observed_at < %s"
)
NON_LIVE_SQL = (
    "SELECT count(*) AS n FROM nfl_prop_ladder_snapshots "
    "WHERE game_key = ANY(%s) AND series = ANY(%s) AND source <> 'live' "
    "AND observed_at >= %s AND observed_at < %s"
)
#: Every game_key with live rows around the window's kickoffs. The per-game reads fetch only
#: keys that join, so the ones that do not are counted from here (``no_kickoff_game_keys``).
GAME_KEYS_SQL = (
    "SELECT DISTINCT game_key FROM nfl_prop_ladder_snapshots "
    "WHERE series = ANY(%s) AND source = 'live' AND observed_at >= %s AND observed_at < %s"
)
RESULTS_SQL = "SELECT ticker, result FROM nfl_prop_market_results WHERE ticker = ANY(%s)"
#: Every statement this script sends (a test pins them all to SELECT).
ALL_SQL = (GAMES_SQL, SNAPSHOTS_SQL, NON_LIVE_SQL, GAME_KEYS_SQL, RESULTS_SQL, view._KICKOFF_SQL)


def _ts(raw: str) -> datetime:
    t = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise argparse.ArgumentTypeError(f"timestamp without a zone: {raw!r}")
    return t


def season_series(season: int) -> list[str]:
    from sibyl.domains.nfl_props.series import load_series

    return sorted(t for t, s in load_series().items() if season in s.seasons)


def build(
    db: view.Db,
    *,
    season: int,
    series: Sequence[str],
    since: datetime | None,
    until: datetime | None,
) -> view.View:
    games = db.fetch_all_dicts(GAMES_SQL, (season,))
    kick = view.kickoff_index(db, season=season)
    keys_by_game: dict[str, list[str]] = {}
    for key, (gid, _) in kick.items():
        keys_by_game.setdefault(gid, []).append(key)
    window = timedelta(hours=view.CENSUS_LOOKBACK_HOURS)
    rows: list[dict[str, Any]] = []
    non_live = 0
    kickoffs: list[datetime] = []
    for g in games:
        k = g["kickoff"]
        if k is None or g.get("game_type") != "REG":
            continue
        if (since is not None and k < since) or (until is not None and k >= until):
            continue
        kickoffs.append(k)
        params = (
            sorted(keys_by_game.get(str(g["game_id"]), [])),
            list(series),
            k - window,
            k + window,
        )
        rows.extend(db.fetch_all_dicts(SNAPSHOTS_SQL, params))
        non_live += int(db.fetch_all_dicts(NON_LIVE_SQL, params)[0]["n"])
    v = view.build_view(games, rows, kick, series=series, since=since, until=until)
    v.census["non_live_rows"] += non_live
    if kickoffs:
        span = (list(series), min(kickoffs) - window, max(kickoffs) + window)
        keys = {str(r["game_key"]) for r in db.fetch_all_dicts(GAME_KEYS_SQL, span)}
        v.census["no_kickoff_game_keys"] += len(keys - set(kick))
    return v


def main(argv: Sequence[str] | None = None, *, db: view.Db | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--season", type=int, default=2026)
    ap.add_argument("--since", type=_ts, default=None, help="first kickoff, inclusive (ISO, zoned)")
    ap.add_argument("--until", type=_ts, default=None, help="last kickoff, exclusive (ISO, zoned)")
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--with-outcomes", action="store_true", help="also read the venue results")
    args = ap.parse_args(argv)
    if not args.with_outcomes and any(
        (args.out_dir / name).exists() for name in ("outcomes.jsonl", "outcomes_census.json")
    ):
        # An outcome-blind run must not leave an earlier run's outcomes beside its fresh
        # decisions. Refuse, and delete nothing.
        print(f"refused: {args.out_dir} holds outcomes from an earlier run", file=sys.stderr)
        return 2
    if db is None:
        from sibyl.db import SibylDatabase

        db = SibylDatabase.from_env()
    v = build(
        db,
        season=args.season,
        series=season_series(args.season),
        since=args.since,
        until=args.until,
    )
    scored: tuple[list[dict[str, Any]], dict[str, int]] | None = None
    if args.with_outcomes:
        # Read and score the results BEFORE writing anything: a failed read must not leave
        # fresh decisions beside an earlier run's outcomes.
        tickers = sorted({t for d in v.decisions for t in d["tickers"]})
        results = db.fetch_all_dicts(RESULTS_SQL, (tickers,)) if tickers else []
        scored = view.outcome_rows(results, tickers=tickers)
    paths = view.write_view(v, args.out_dir)
    if scored is not None:
        out, census = scored
        paths["outcomes"] = view._jsonl(args.out_dir / "outcomes.jsonl", out)
        (args.out_dir / "outcomes_census.json").write_text(
            json.dumps(census, sort_keys=True) + "\n"
        )
    print(
        json.dumps(
            {"decisions": len(v.decisions), "snapshots": len(v.snapshots), "census": v.census},
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
