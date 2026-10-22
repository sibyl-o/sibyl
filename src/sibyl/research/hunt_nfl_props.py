"""The shared NFL props decision view for the hunt harness (PLAN §6; H3 spec §2a).

It turns gmk's live prop captures into the three JSONL files e2's harness reads
(``scripts/hunt/run_spec.py`` ``load_book`` / ``load_outcomes``):

* decisions: one per game at its T-2h anchor, ``{decision_id, decision_ts, cluster,
  tickers, features, features_as_of}``;
* snapshots: every live quote of those tickers from 120 s before the anchor read up to,
  and strictly before, kickoff, ``{ticker, observed_at, yes_bid, yes_ask, yes_bid_size,
  yes_ask_size}``. The harness fills at the first snapshot at or after ``decision_ts``,
  so the quotes after the anchor are exported too;
* outcomes, only when asked for (``outcome_rows``): ``{ticker, settled_side}``.

Every guard is a counted outcome, never a silent drop (``View.census``, ``View.per_game``):

1. **Grain.** A ladder is ``(captured_at, series, game_key, player_key)``. An
   ``event_ticker`` is series × game and holds every player of that game.
2. **Δ is the same read.** Every bound is tested on every rung, never on a group's first
   read: a same-hour capture re-run lands in the same ``captured_at`` bucket with its own
   ``observed_at``. A ladder with a rung more than ``DELTA_SERIES_S`` after the batch's
   first in-window read is excluded (``cross_series_skew``), and so is a ladder whose rungs
   span more than ``DELTA_LADDER_S`` (``skew_gt_delta``). So every quote a decision offers
   is at most ``DELTA_SERIES_S`` older than its ``decision_ts`` minus 1 s. The capture
   stamps ``observed_at`` once per series response, so within-read skew is bounded by the
   fetch time, not measured.
3. **Anchor age is bounded.** The anchor is the latest hourly batch (by ``captured_at``)
   with a read whose ``observed_at`` is in ``(kickoff - 3h, kickoff - 2h]``: the window
   is tested on ``observed_at``, never ``captured_at``. A game with none is
   ``no_anchor``; it never falls back to an older batch. A ladder of that batch with any
   rung read outside the window is excluded (``anchor_read_outside_window``).
4. **Cut at kickoff.** Only quotes with ``observed_at < kickoff`` are exported
   (``post_kickoff_rows``). A rung with no pre-kickoff quote at or after ``decision_ts``
   (the harness's fill predicate) is ``no_next_snapshot``.
5. **Placeholder kickoffs** are refused (``placeholder_kickoff``); see
   ``PLACEHOLDER_SHARE``.
6. **Capture completeness** per game: hourly batches present vs spanned, and batches short
   of the configured series.
7. **Cadence** is the binding limit, declared in ``KNOWN_BIASES``.
8. **The cluster statistic** belongs to the harness. It computes T_g, m_g and the ratio
   per contract from its fills, so the view emits none of them.

Ladder eligibility is deliberately minimal (a resolved player, an ``active`` rung): which
rungs are liquid enough to trade is each rule's decision (H4 trades single cells), and a
ladder rotated out before it settled shows up on the outcome side as ``no_result``.

Only ``source = 'live'`` rows are read (``non_live_rows``): candlestick rows carry no live
depth. The kickoff join is the step-0 scorer's, copied byte for byte and pinned by a test,
so the locked look's script stays untouched until that look has run.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

Row = dict[str, Any]

#: The primary anchor (prereg §2): the last batch at or before kickoff - 2h ...
ANCHOR_HOURS = 2.0
#: ... and no older than kickoff - 3h (the window's open end). 2026_04_PIT_CLE's T-2h hour
#: is missing from the capture; unbounded, its anchor silently became T-3h08m.
ANCHOR_MAX_AGE_HOURS = 3.0
#: Rungs of one ladder in one read. Measured: 0 of 60,834 ladder-batches above 5 s.
DELTA_LADDER_S = 5.0
#: Series reads of one hourly batch. Observed max game span 7.25 s.
DELTA_SERIES_S = 10.0
#: The snapshot export starts this long before the earliest anchor read (the harness's
#: quote_max_age_s), so the file stays small.
EXPORT_LEAD_S = 120.0
#: The capture-completeness census covers the hourly batches in [kickoff - this, kickoff):
#: the anchor window, the next snapshot and the hours before them. The loader reads only
#: these hours (plus as many after kickoff, to count the in-play rows it drops).
CENSUS_LOOKBACK_HOURS = 6
#: A kickoff shared by more than this many games of one week is a schedule placeholder.
#: Calibrated on gmk's 2026 ``games`` (read-only, 2026-10-19). In weeks 1-16 no real
#: kickoff slot holds more than 9 games (the Sunday early slate is 6-9), and this refuses 0
#: of those 240 games. It refuses 27 of 32 week 17-18 games: week 17's 11-game slot and
#: all 16 of week 18 on one kickoff. The spec's "> 3" would have refused 125 of the 240
#: real games. If week 17's slot is real, it fails closed until ``games`` is refreshed.
PLACEHOLDER_SHARE = 9
#: Stamped into every view and, through it, every spec that reads the view.
KNOWN_BIASES = (
    "capture is hourly (one batch per series at :07 UTC, no densification near kickoff):"
    " about 2 reads in the last 2 h, so a deviation that lives under about 1 h is invisible",
)

_TALLY_KEYS = (
    "no_kickoff_game_keys",
    "out_of_window_game_keys",
    "non_live_rows",
    "placeholder_kickoff",
    "no_rows",
    "no_anchor",
    "skew_gt_delta",
    "cross_series_skew",
    "anchor_read_outside_window",
    "unresolved_player_ladders",
    "rung_not_active",
    "post_kickoff_rows",
    "no_next_snapshot",
)


class Db(Protocol):
    """The read-only slice of ``SibylDatabase`` the view uses."""

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]: ...


# ---- the step-0 scorer's kickoff join, byte for byte (pinned by a test) -----------------

_KICKOFF_SQL = (
    "SELECT game_id, season, week, home_team, away_team, kickoff FROM games WHERE season = %s"
)

_DB_TO_KALSHI = {"LA": "LAR", "JAX": "JAC", "WAS": "WSH"}  # inverse of teams._TO_DB (Task 5)

_ALSO_AS_DB = frozenset({"WAS"})

_MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


def kickoff_index(db: Db, *, season: int) -> dict[str, tuple[str, datetime]]:
    """game_key (Kalshi form '{cal_year}-{MON}{DD}-{AWAY}{HOME}', date in America/New_York) →
    (game_id, kickoff UTC). The ticker date is the LOCAL game date: a 20:20 ET kickoff is the
    next UTC day. A team in ``_ALSO_AS_DB`` gets a key under each of its spellings."""
    et = ZoneInfo("America/New_York")
    out: dict[str, tuple[str, datetime]] = {}
    for g in db.fetch_all_dicts(_KICKOFF_SQL, (season,)):
        if g["kickoff"] is None:
            continue
        local = g["kickoff"].astimezone(et)
        day = f"{local.year}-{_MON[local.month - 1]}{local.day:02d}"
        for away in _spellings(g["away_team"]):
            for home in _spellings(g["home_team"]):
                out[f"{day}-{away}{home}"] = (g["game_id"], g["kickoff"].astimezone(UTC))
    return out


def _spellings(db_team: str) -> tuple[str, ...]:
    kalshi = _DB_TO_KALSHI.get(db_team, db_team)
    return (kalshi, db_team) if db_team in _ALSO_AS_DB else (kalshi,)


# ---- the view -------------------------------------------------------------------------


@dataclass
class View:
    decisions: list[Row] = field(default_factory=list)
    snapshots: list[Row] = field(default_factory=list)
    census: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_TALLY_KEYS, 0))
    per_game: list[Row] = field(default_factory=list)
    meta: Row = field(default_factory=dict)


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat()


def placeholder_games(games: Iterable[Row]) -> frozenset[str]:
    """game_ids whose kickoff is shared by more than ``PLACEHOLDER_SHARE`` games of a week."""
    slots: dict[tuple[Any, Any], list[str]] = defaultdict(list)
    for g in games:
        slots[(g["week"], g["kickoff"])].append(str(g["game_id"]))
    return frozenset(gid for ids in slots.values() if len(ids) > PLACEHOLDER_SHARE for gid in ids)


def build_view(
    games: Sequence[Row],
    snapshot_rows: Iterable[Row],
    kick: Mapping[str, tuple[str, datetime]],
    *,
    series: Sequence[str],
    since: datetime | None = None,
    until: datetime | None = None,
) -> View:
    """The decisions, snapshots and census for REG games with kickoff in [since, until)."""
    v = View()
    v.meta = {
        "anchor": "latest hourly batch (by captured_at) with a read whose observed_at is in "
        f"(kickoff - {ANCHOR_MAX_AGE_HOURS:g}h, kickoff - {ANCHOR_HOURS:g}h]",
        "delta_ladder_s": DELTA_LADDER_S,
        "delta_series_s": DELTA_SERIES_S,
        "export_lead_s": EXPORT_LEAD_S,
        "census_lookback_hours": CENSUS_LOOKBACK_HOURS,
        "placeholder_share": PLACEHOLDER_SHARE,
        "series": list(series),
        "since": None if since is None else _iso(since),
        "until": None if until is None else _iso(until),
        "known_biases": list(KNOWN_BIASES),
    }
    in_window = {
        str(g["game_id"]): g
        for g in games
        if g.get("game_type") == "REG"
        and g["kickoff"] is not None
        and (since is None or g["kickoff"] >= since)
        and (until is None or g["kickoff"] < until)
    }
    placeholder = placeholder_games(g for g in games if g["kickoff"] is not None)
    by_game: dict[str, list[Row]] = defaultdict(list)
    unjoined: set[str] = set()
    elsewhere: set[str] = set()
    for r in snapshot_rows:
        if r.get("source") != "live":
            v.census["non_live_rows"] += 1
            continue
        gk = kick.get(str(r["game_key"]))
        if gk is None:
            unjoined.add(str(r["game_key"]))
            continue
        if gk[0] not in in_window:
            elsewhere.add(str(r["game_key"]))
            continue
        by_game[gk[0]].append(r)
    v.census["no_kickoff_game_keys"] = len(unjoined)
    v.census["out_of_window_game_keys"] = len(elsewhere)
    for game_id, g in sorted(in_window.items(), key=lambda kv: (kv[1]["kickoff"], kv[0])):
        row = _game(v, game_id, g, by_game.get(game_id, []), series, game_id in placeholder)
        v.per_game.append(row)
    return v


def _game(
    v: View, game_id: str, g: Row, rows: list[Row], series: Sequence[str], placeholder: bool
) -> Row:
    kickoff: datetime = g["kickoff"]
    per: Row = {"game_id": game_id, "kickoff": _iso(kickoff), **dict.fromkeys(_TALLY_KEYS[3:], 0)}
    if placeholder:
        return _count(v, per, "placeholder_kickoff")
    if not rows:
        return _count(v, per, "no_rows")
    pre = [r for r in rows if r["observed_at"] < kickoff]
    _count(v, per, "post_kickoff_rows", len(rows) - len(pre))
    _completeness(per, rows, series, kickoff)

    # Every bound is tested per ROW, never on a group's first read: a same-hour capture
    # re-run lands in the same captured_at bucket with its own observed_at.
    lo = kickoff - timedelta(hours=ANCHOR_MAX_AGE_HOURS)
    hi = kickoff - timedelta(hours=ANCHOR_HOURS)
    candidates = {r["captured_at"] for r in pre if lo < r["observed_at"] <= hi}
    if not candidates:
        return _count(v, per, "no_anchor")
    batch = max(candidates)
    in_batch = [r for r in pre if r["captured_at"] == batch]
    first = min(r["observed_at"] for r in in_batch if lo < r["observed_at"] <= hi)

    ladders: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for r in in_batch:
        ladders[(str(r["series"]), str(r["player_key"]))].append(r)
    rungs: dict[str, Row] = {}
    anchor_at: dict[str, datetime] = {}
    for (_, player), ladder in sorted(ladders.items()):
        stamps = [r["observed_at"] for r in ladder]
        if any(r["gsis_id"] is None for r in ladder):
            _count(v, per, "unresolved_player_ladders")
            continue
        if not all(lo < t <= hi for t in stamps):
            _count(v, per, "anchor_read_outside_window")
            continue
        if (max(stamps) - first).total_seconds() > DELTA_SERIES_S:
            _count(v, per, "cross_series_skew")
            continue
        if (max(stamps) - min(stamps)).total_seconds() > DELTA_LADDER_S:
            _count(v, per, "skew_gt_delta")
            continue
        for r in ladder:
            if r["status"] != "active":
                _count(v, per, "rung_not_active")
                continue
            rungs[str(r["ticker"])] = {
                "ladder": f"{r['event_ticker']}|{player}",
                "player_key": player,
                "series": str(r["series"]),
                "floor_strike": r["floor_strike"],
            }
            anchor_at[str(r["ticker"])] = r["observed_at"]
    per["ladders"] = len({x["ladder"] for x in rungs.values()})
    per["m_offered"] = len(rungs)
    if not rungs:
        return per
    seen = max(anchor_at.values())
    # decision_ts, and the harness's fill predicate: its first snapshot at or after it.
    fill_from = seen + timedelta(seconds=1)
    start = min(anchor_at.values()) - timedelta(seconds=EXPORT_LEAD_S)
    per["anchor_observed_at"] = _iso(seen)
    v.decisions.append(
        {
            "decision_id": f"{game_id}|T-2h",
            "decision_ts": _iso(fill_from),
            "cluster": game_id,
            "tickers": sorted(rungs),
            "features": {"rungs": rungs},
            "features_as_of": _iso(seen),
        }
    )
    exported = sorted(
        (r for r in pre if str(r["ticker"]) in rungs and r["observed_at"] >= start),
        key=lambda r: (str(r["ticker"]), r["observed_at"]),
    )
    for t in anchor_at:
        if not any(str(r["ticker"]) == t and r["observed_at"] >= fill_from for r in exported):
            _count(v, per, "no_next_snapshot")
    v.snapshots.extend(
        {
            "ticker": str(r["ticker"]),
            "observed_at": _iso(r["observed_at"]),
            "yes_bid": r["yes_bid"],
            "yes_ask": r["yes_ask"],
            "yes_bid_size": int(r["yes_bid_size"] or 0),
            "yes_ask_size": int(r["yes_ask_size"] or 0),
        }
        for r in exported
    )
    return per


def _count(v: View, per: Row, key: str, n: int = 1) -> Row:
    v.census[key] += n
    per[key] += n
    return per


def _completeness(per: Row, rows: list[Row], series: Sequence[str], kickoff: datetime) -> None:
    """Hourly batches present vs the hour starts in [kickoff - lookback, kickoff), and the
    present ones missing a configured series. This is CAPTURE completeness, so every row
    counts by its captured_at, including a batch read just after kickoff (which the kickoff
    cut keeps out of the export)."""
    start = kickoff - timedelta(hours=CENSUS_LOOKBACK_HOURS)
    hour = start.replace(minute=0, second=0, microsecond=0)
    if hour < start:
        hour += timedelta(hours=1)
    spanned: list[datetime] = []
    while hour < kickoff:
        spanned.append(hour)
        hour += timedelta(hours=1)
    batches: dict[datetime, set[str]] = defaultdict(set)
    for r in rows:
        if start <= r["captured_at"] < kickoff:
            batches[r["captured_at"]].add(str(r["series"]))
    per["batches_spanned"] = len(spanned)
    per["batches_present"] = sum(1 for h in spanned if h in batches)
    per["batches_short_of_series"] = sum(1 for s in batches.values() if not set(series) <= s)


def outcome_rows(
    result_rows: Iterable[Row], *, tickers: Iterable[str]
) -> tuple[list[Row], dict[str, int]]:
    """``{ticker, settled_side}`` for each decision ticker the venue settled yes or no.
    ``scalar`` is counted ``scalar_excluded``; anything else, or no row, ``no_result``."""
    by_ticker = {str(r["ticker"]): str(r["result"] or "") for r in result_rows}
    out: list[Row] = []
    census = {"scalar_excluded": 0, "no_result": 0}
    for t in sorted(set(tickers)):
        result = by_ticker.get(t, "")
        if result in ("yes", "no"):
            out.append({"ticker": t, "settled_side": result.upper()})
        elif result == "scalar":
            census["scalar_excluded"] += 1
        else:
            census["no_result"] += 1
    return out, census


def _jsonl(path: Path, rows: Iterable[Row]) -> Path:
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
    return path


def write_view(v: View, out_dir: Path) -> dict[str, Path]:
    """The harness files plus the census, under ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    census = {"meta": v.meta, "census": v.census, "per_game": v.per_game}
    return {
        "decisions": _jsonl(out_dir / "decisions.jsonl", v.decisions),
        "snapshots": _jsonl(out_dir / "snapshots.jsonl", v.snapshots),
        "census": _write_json(out_dir / "census.json", census),
    }


def _write_json(path: Path, payload: Row) -> Path:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return path
