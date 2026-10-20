#!/usr/bin/env python3
"""The paired read (spec P0-8, §6): for every settled prop ladder in the
observer's tables, reconstruct the market ladder at the T-2h anchor (secondary
T-24h) from the snapshots, score market vs baselines against the realized stat
from player_game_stats, cluster by game, and write reports/nfl_props/.
Also emits the scalar-void table (result='scalar' × box-score presence).
Read-only against PG. Never uses last_price or any post-anchor snapshot.
(There is no Kalshi 2025 history — verified 2026-08-29 — so the first run is
the Aug-2026 preseason and the weekly runs thereafter are the n=19/50/100 looks.)

``--market-source sportsbook`` (Ruling 1) swaps the market for the de-vigged
alternate lines in ``nfl_prop_odds_lines`` — the funded 2025 prior. That path
has no bid/ask, so it reports no executable EV.

Exit codes: 0 a measurable read · 2 DETECTION — zero ladders survived
eligibility, so the look is ``"verdict": "unmeasurable"``. The JSON payload is
written EITHER way (with its census), because "the scorer wrote nothing" and
"the scorer wrote a zero" must be told apart by a reader who only has the file.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import numpy as np

from sibyl.db import SibylDatabase
from sibyl.domains.nfl.ingestion.odds_props import devig_over
from sibyl.domains.nfl_props.baselines import ExceedanceModel, empirical_count, empirical_player
from sibyl.domains.nfl_props.ladder import (
    Ladder,
    eligible,
    ladder_crps,
    ladder_from_probs,
    market_ladder_from_quotes,
    mean_threshold_brier,
)
from sibyl.learning.alpha_event_ledger import kalshi_fee_cents

logger = logging.getLogger("nfl_props.score")

Row = dict[str, Any]


class Db(Protocol):
    """The read-only slice of ``SibylDatabase`` this script uses."""

    def fetch_all_dicts(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]: ...


def anchor_snapshot(
    rows: list[Row],
    kickoff: datetime,
    hours_before: float,
    *,
    census: dict[str, int] | None = None,
    ladder_id: str = "",
) -> list[Row] | None:
    """The ladder as it stood at T-``hours_before``, anchored PER TICKER (Ruling 27).

    One global ``max(captured_at)`` over the whole ladder assumed every rung sits on
    the same grid. Rungs do not: ``preferred_source_rows`` picks the source per TICKER,
    and the weekly backfill can 404 or return zero candles for individual rungs. So a
    mixed-grid ladder had every rung whose latest row was EARLIER than the ladder-wide
    max silently dropped — usually below the 4-rung eligibility bar, landing the whole
    ladder in ``skips["no_market"]`` with nothing in the census saying why.

    The cutoff is applied to ``observed_at``, NEVER ``captured_at`` (Ruling 31): the
    live capture's ``captured_at`` is an hour-truncated bucket, so a quote observed at
    15:07:30 carries 15:00:00 and would sneak past the 15:00 cutoff of every :00/:05
    kickoff — an anchor holding a price from seven minutes AFTER the anchor.

    Each ticker therefore contributes its own latest row at or before the cutoff.
    Nothing is dropped silently: a ticker with NO row at or before the cutoff
    contributes no rung and increments ``rungs_without_pre_anchor_quote`` (one WARNING
    per ladder, not per rung, so a cold week cannot drown the log), and a ladder whose
    chosen stamps are not all equal increments ``mixed_anchor_ladders``. A stale rung is
    still a real quote — but the reader has to be able to see HOW stale, which is what
    ``score_all``'s per-row ``anchor_spread_seconds``/``anchor_lag_max_seconds`` carry.

    Returns None only when NO ticker had a row at or before the cutoff (the caller's
    ``skip: no_anchor``).
    """
    cutoff = kickoff - timedelta(hours=hours_before)
    chosen: dict[str, Row] = {}
    seen: set[str] = set()
    for r in rows:
        ticker = str(r["ticker"])
        seen.add(ticker)
        if r["observed_at"] > cutoff:
            continue
        cur = chosen.get(ticker)
        if cur is None or r["observed_at"] > cur["observed_at"]:
            chosen[ticker] = r
    missing = len(seen) - len(chosen)
    if missing and not chosen:
        # the WHOLE ladder is unquoted at this anchor (routine at T-24h — most
        # ladders are not listed a day out); the caller records it as
        # skips["no_anchor"], so it is neither warned nor counted under the
        # PARTIAL-shred key below — mixing the two buried the signal that key exists for.
        logger.info(
            "anchor T-%sh: ladder=%s has no quote at or before the cutoff (no_anchor)",
            hours_before,
            ladder_id or "<unidentified>",
        )
        return None
    if missing:
        if census is not None:
            census["rungs_without_pre_anchor_quote"] = (
                census.get("rungs_without_pre_anchor_quote", 0) + missing
            )
        logger.warning(
            "anchor T-%sh: %d of %d rung(s) of ladder=%s have no quote at or before the "
            "cutoff — excluded from the anchor, counted",
            hours_before,
            missing,
            len(seen),
            ladder_id or "<unidentified>",
        )
    if not chosen:
        return None
    stamps = [r["observed_at"] for r in chosen.values()]
    if min(stamps) != max(stamps):
        if census is not None:
            census["mixed_anchor_ladders"] = census.get("mixed_anchor_ladders", 0) + 1
        logger.info(
            "anchor T-%sh: ladder=%s assembled from %d grids (spread %.0fs)",
            hours_before,
            ladder_id or "<unidentified>",
            len({s for s in stamps}),
            (max(stamps) - min(stamps)).total_seconds(),
        )
    return list(chosen.values())


def score_ladder(
    rungs: list[tuple[float, int, int]],
    realized: float,
    models: Mapping[str, ExceedanceModel],
    *,
    market: Ladder | None = None,
    market_eligible: bool | None = None,
    crps_floor: float | None = None,
) -> Row:
    """Score market vs models for one ladder. Default = Kalshi rungs (bid/ask cents); pass
    ``market``/``market_eligible`` explicitly for the sportsbook path (no bid/ask).

    ``crps_floor`` bounds the CRPS bottom sentinel: ``None`` for yardage (net yards can
    be negative and a realized negative is scored literally), ``0.0`` for counts.
    """
    out: Row = {"eligible": eligible(rungs) if market_eligible is None else market_eligible}
    mkt = market if market is not None else market_ladder_from_quotes(rungs)
    if mkt is None:
        out["eligible"] = False
        return out
    out["market_mtb"] = mean_threshold_brier(mkt, realized)
    out["market_crps"] = ladder_crps(mkt, realized, floor=crps_floor)
    for name, m in models.items():
        lad = Ladder(mkt.thresholds, np.clip(m.exceedance(mkt.thresholds), 0, 1))
        out[f"{name}_mtb"] = mean_threshold_brier(lad, realized)
        out[f"{name}_crps"] = ladder_crps(lad, realized, floor=crps_floor)
    return out


def game_cluster_bootstrap(
    per_game: dict[str, float], n_boot: int = 2000, seed: int = 0
) -> tuple[float, float, float]:
    vals = np.array(list(per_game.values()), dtype=float)
    if vals.size == 0:
        return float("nan"), float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    means = np.array([rng.choice(vals, size=vals.size, replace=True).mean() for _ in range(n_boot)])
    return float(vals.mean()), float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))


SLIPPAGE_BUFFER_CENTS = 1.0  # pre-registered conservative buffer (Task 12 §2) — pinned by test


def executable_ev(
    rungs: Sequence[tuple[float, int, int]],
    model_exceedance: np.ndarray,
    *,
    band: tuple[int, int] = (20, 80),
    max_spread: int = 5,
    census: dict[str, int] | None = None,
    ladder_id: str = "",
) -> float | None:
    """Best one-contract taker EV (cents) over the ladder, net of fee + buffer.

    UNFLOORED (Ruling 26). The return is the TRUE best net EV over the tradeable
    in-band rungs and may be NEGATIVE — the best trade this ladder offers can still
    lose money net of fee + slippage buffer, and that is exactly the fact the
    pre-registered STOP conjunct reads. Returning ``max(0, ...)`` (the pre-Ruling-26
    behaviour, ``best = 0.0`` seeded) made the statistic ``>= 0`` by construction, so
    the STOP's "executable taker-EV <= 0" leg could never fire: a null model with zero
    true edge reported +0.634¢ floored where the honest number was -0.079¢.

    ``None`` means NOTHING was tradeable — no rung survived the crossed/one-sided/
    spread guards with a price inside ``band`` — which is a different fact from "the
    best tradeable rung scored 0.0¢" and must never be collapsed into it. ``summarise``
    averages only the non-``None`` values and counts the rest.

    ``model_exceedance[i]`` MUST correspond to ``rungs[i]`` (same order); both are
    sorted together here so caller order cannot silently misalign them. The price
    band applies to whichever side would be BOUGHT (YES at ``ask``, NO at
    ``100 - bid``), so the pre-registered 20-80¢ rule binds on both sides.

    A CROSSED rung (``ask < bid``) is not tradeable, and its rejection is never
    silent: it increments ``census["crossed_rungs"]`` (when a census dict is given)
    and logs one identified WARNING. Without that, a payload reporting 0¢ cannot be
    told apart from one whose quotes were garbage. ``ladder_id`` is the player-game
    key the warning names — the rung tuples alone carry no identity.
    """
    if len(rungs) != len(model_exceedance):
        raise ValueError(
            f"rungs ({len(rungs)}) and model_exceedance ({len(model_exceedance)}) differ in length"
        )
    ordered = sorted(zip(rungs, model_exceedance, strict=True), key=lambda x: x[0][0])
    best: float | None = None
    for (t, bid, ask), p in ordered:
        # `ask < bid` is a CROSSED book: its spread is negative, so the max_spread
        # guard alone waves it through. Skip it so "tradeable" here means exactly
        # what ladder._two_sided means for the market ladder — and COUNT the skip.
        if ask < bid:
            if census is not None:
                census["crossed_rungs"] = census.get("crossed_rungs", 0) + 1
            logger.warning(
                "crossed rung skipped: ladder=%s threshold=%s bid=%d ask=%d (ask < bid)",
                ladder_id or "<unidentified>",
                t,
                bid,
                ask,
            )
            continue
        if bid <= 0 or ask >= 100 or (ask - bid) > max_spread:
            continue
        if band[0] <= ask <= band[1]:
            yes_ev = 100.0 * p - ask - kalshi_fee_cents(ask, 1) - SLIPPAGE_BUFFER_CENTS
            best = yes_ev if best is None else max(best, yes_ev)
        no_ask = 100 - bid
        if band[0] <= no_ask <= band[1]:
            no_ev = 100.0 * (1 - p) - no_ask - kalshi_fee_cents(no_ask, 1) - SLIPPAGE_BUFFER_CENTS
            best = no_ev if best is None else max(best, no_ev)
    return None if best is None else float(best)


# ---- SQL glue (integration-tested by running it) ----------------------------

# Ruling 16b: BOTH sources are read and the preference is applied in Python
# (`preferred_source_rows`). The old `WHERE s.source = 'candlestick'` made the
# in-season read return zero ladders — the weekly backfill only archives candles
# for markets it has not already seen, so a live-captured, settled ladder existed
# only as source='live' rows and the scorer could not see it.
_LADDERS_SQL = """
SELECT s.game_key, s.event_ticker, s.series, s.stat, s.gsis_id, s.player_key, s.ticker,
       s.floor_strike, s.yes_bid, s.yes_ask, s.captured_at, s.observed_at, s.source, r.result
FROM nfl_prop_ladder_snapshots s
LEFT JOIN nfl_prop_market_results r USING (ticker)
WHERE s.series = %s
"""
# Ruling 28: LEFT, not INNER. An INNER JOIN deleted every snapshot whose ticker has no
# nfl_prop_market_results row AT ALL before any census could see it — the sweep can only
# write a result for a ticker it saw go quiet, so a backfill-only or still-open ticker
# simply vanished, and "the scorer saw 0 ladders" was indistinguishable from "the
# scorer never got the rows". The NULL result is now counted and excluded in Python.
_KICKOFF_SQL = (
    "SELECT game_id, season, week, home_team, away_team, kickoff FROM games WHERE season = %s"
)
_STATS_SQL = (
    "SELECT gsis_id, game_id, season, week, {stat} AS y FROM player_game_stats WHERE season = %s"
)
_HISTORY_SQL = "SELECT gsis_id, season, week, {stat} AS y FROM player_game_stats WHERE season <= %s"
# Ruling 22: which GAMES have a box score at all. A ladder whose game is missing here
# cannot be scored (no box score ingested yet); a ladder whose game IS here but whose
# PLAYER is not played zero snaps' worth of the stat — realized 0, every rung settles
# NO. Conflating the two silently excised the low tail (RECYDS/REC/RSHYDS).
_BOX_SCORE_GAMES_SQL = "SELECT DISTINCT game_id FROM player_game_stats WHERE season = %s"

# `{stat}` is a COLUMN name, so it is `.format()`-interpolated rather than bound. Pin the
# legal values here: the series config is the only caller, but an allow-list is what makes
# that interpolation safe by construction rather than by trust.
_STAT_COLUMNS: frozenset[str] = frozenset(
    {
        "passing_yards",
        "receiving_yards",
        "rushing_yards",
        "receptions",
        "passing_tds",
        "touchdowns",
    }
)


def _check_stat(stat: str) -> None:
    if stat not in _STAT_COLUMNS:
        raise ValueError(f"unknown stat column {stat!r}; expected one of {sorted(_STAT_COLUMNS)}")


@dataclass(frozen=True)
class LadderKey:
    game_key: str
    gsis_id: str
    stat: str
    series: str


_DB_TO_KALSHI = {"LA": "LAR", "JAX": "JAC", "WAS": "WSH"}  # inverse of teams._TO_DB (Task 5)
#: DB codes a game_key may also spell as-is. Kalshi's own tickers spell Washington ``WAS``
#: (``KXNFLPASSYDS-26OCT19WASSF-…``; 0 of 120 prop game_keys on gmk use ``WSH``, 2026-10-19),
#: while the odds writer stamps ``WSH`` (``teams.FULL_NAME_TO_CODE``). A Washington game is
#: indexed under both, so neither source's ladders are skipped as ``no_kickoff``.
_ALSO_AS_DB = frozenset({"WAS"})
_MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


_SOURCES = ("candlestick", "live")  # preference order — candlestick supersedes live


def preferred_source_rows(rows: list[Row]) -> tuple[list[Row], Row]:
    """Per TICKER, keep the rows of the PREFERRED source: candlestick when that ticker
    has any candlestick row, else live (Ruling 16b).

    The two sources are the same ladder measured twice — the hourly capture's live
    quotes and the weekly backfill's candles — so mixing them inside one ticker would
    let `anchor_snapshot` pick a live row for one rung and a candle for the next.
    Every dropped row is COUNTED: `superseded_live_rows` (a live row a candle
    replaced) and `unknown_source_rows` (a source outside migration 064's CHECK —
    logged at WARNING, never silently kept).
    """
    with_candles = {r["ticker"] for r in rows if r.get("source") == "candlestick"}
    census: Row = {
        "tickers_candlestick": len(with_candles),
        "tickers_live": 0,
        "superseded_live_rows": 0,
        "unknown_source_rows": 0,
    }
    live_tickers: set[str] = set()
    kept: list[Row] = []
    for r in rows:
        src = r.get("source")
        if src not in _SOURCES:
            census["unknown_source_rows"] += 1
            logger.warning(
                "snapshot source %r outside %s for %s — row dropped, counted",
                src,
                list(_SOURCES),
                r.get("ticker"),
            )
            continue
        if r["ticker"] in with_candles:
            if src == "live":
                census["superseded_live_rows"] += 1
                continue
        else:
            live_tickers.add(r["ticker"])
        kept.append(r)
    census["tickers_live"] = len(live_tickers)
    return kept, census


ROTATED_OUT = "rotated_out"  # capture_nfl_prop_ladders.ROTATED_OUT — a 404 is terminal


def load_snapshots(db: Db, *, series: str) -> tuple[dict[LadderKey, list[Row]], int, int, Row]:
    """Snapshot rows grouped per ladder, one source per ticker (candlestick preferred).

    Returns (ladders, n_unresolved_rows, n_nonbinary_rows, census). Rows with gsis_id
    NULL or result not in {yes,no} are EXCLUDED here and COUNTED (scalar/void ladders
    are reported by scalar_void_table, never scored).

    ``census["excluded_by_result"]`` breaks the non-binary exclusions out BY RESULT, so
    ``rotated_out`` (Ruling 19: the market 404'd, the venue will never say how it
    settled) and ``scalar`` and the still-empty ``''`` are three visibly different
    things rather than one "no result" lump.

    A row whose ticker has NO result row at all (``result IS NULL`` off the LEFT JOIN,
    Ruling 28) is a FOURTH thing and gets its own two keys — ``no_result_row`` (rows)
    and ``no_result_row_tickers`` (distinct tickers, because one quiet ticker can carry
    hundreds of hourly rows). It is deliberately NOT folded into ``n_nonbinary_rows`` /
    ``excluded_by_result``, which stay the breakdown of rows that HAVE a result row, so
    ``sum(excluded_by_result.values()) == n_nonbinary_rows`` remains a checkable
    invariant. The ``gsis_id IS NULL`` check keeps precedence over both."""
    rows, census = preferred_source_rows(db.fetch_all_dicts(_LADDERS_SQL, (series,)))
    by_result: dict[str, int] = defaultdict(int)
    out: dict[LadderKey, list[Row]] = defaultdict(list)
    no_result_tickers: set[str] = set()
    unresolved = nonbinary = no_result = 0
    for r in rows:
        if r["gsis_id"] is None:
            unresolved += 1
            continue
        if r["result"] is None:
            no_result += 1
            no_result_tickers.add(str(r["ticker"]))
            continue
        if r["result"] not in ("yes", "no"):
            nonbinary += 1
            by_result[str(r["result"] or "")] += 1
            continue
        out[LadderKey(r["game_key"], r["gsis_id"], r["stat"], r["series"])].append(r)
    census["excluded_by_result"] = dict(by_result)
    census["no_result_row"] = no_result
    census["no_result_row_tickers"] = len(no_result_tickers)
    if no_result:
        logger.warning(
            "%d snapshot row(s) across %d ticker(s) have no nfl_prop_market_results row "
            "at all — excluded from scoring and counted (Ruling 28); the results sweep "
            "has not written a settlement for them yet",
            no_result,
            len(no_result_tickers),
        )
    if by_result.get(ROTATED_OUT):
        logger.warning(
            "%d snapshot row(s) excluded as %s — the market 404'd before it could be "
            "settled-read; counted, never folded into 'no result'",
            by_result[ROTATED_OUT],
            ROTATED_OUT,
        )
    return dict(out), unresolved, nonbinary, census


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


def box_score_games(db: Db, *, season: int) -> frozenset[str]:
    """game_ids that have ANY player_game_stats row for the season (Ruling 22)."""
    return frozenset(str(r["game_id"]) for r in db.fetch_all_dicts(_BOX_SCORE_GAMES_SQL, (season,)))


def realized_index(db: Db, *, season: int, stat: str) -> dict[tuple[str, str], float]:
    _check_stat(stat)
    rows = db.fetch_all_dicts(_STATS_SQL.format(stat=stat), (season,))
    return {(r["gsis_id"], r["game_id"]): float(r["y"]) for r in rows}


def history_index(db: Db, *, season: int, stat: str) -> dict[str, list[tuple[int, int, float]]]:
    """gsis_id → [(season, week, y)] ascending, seasons <= season (the caller filters
    strictly-earlier)."""
    _check_stat(stat)
    out: dict[str, list[tuple[int, int, float]]] = defaultdict(list)
    for r in db.fetch_all_dicts(_HISTORY_SQL.format(stat=stat), (season,)):
        out[r["gsis_id"]].append((int(r["season"]), int(r["week"]), float(r["y"])))
    for v in out.values():
        v.sort()
    return dict(out)


def _rungs_at(snap: list[Row]) -> list[tuple[float, int, int]]:
    return sorted((float(r["floor_strike"]), int(r["yes_bid"]), int(r["yes_ask"])) for r in snap)


def _season_week_of(game_id: str) -> tuple[int, int]:
    """nflverse game_id is '{season}_{week:02d}_{AWAY}_{HOME}'."""
    s, w, *_ = game_id.split("_")
    return int(s), int(w)


def _prior_history(
    hist: Mapping[str, list[tuple[int, int, float]]], gsis_id: str, game_id: str
) -> np.ndarray:
    """Strictly-earlier same-stat games (no same-game leakage), most recent 17."""
    game_season, game_week = _season_week_of(game_id)
    vals = [v for s, w, v in hist.get(gsis_id, []) if (s, w) < (game_season, game_week)]
    return np.array(vals[-17:], dtype=float)


def _baseline(
    history: np.ndarray, *, unit: str, prior_mean: float, prior_sd: float
) -> ExceedanceModel:
    if unit == "count":
        return empirical_count(history, prior_mean=prior_mean)
    return empirical_player(history, prior_mean=prior_mean, prior_sd=prior_sd)


def _crps_floor(unit: str) -> float | None:
    """Counts are bounded below at 0; yardage is not (a sack loss is negative)."""
    return 0.0 if unit == "count" else None


def score_all(
    ladders: Mapping[LadderKey, list[Row]],
    kick: Mapping[str, tuple[str, datetime]],
    realized: Mapping[tuple[str, str], float],
    hist: Mapping[str, list[tuple[int, int, float]]],
    *,
    anchor_hours: float,
    stat: str,
    unit: str,
    prior_mean: float,
    prior_sd: float,
    games_with_box_score: Collection[str] = (),
    census: dict[str, int] | None = None,
) -> list[Row]:
    """One row per ladder: game_key, game_id, gsis_id, stat, anchor_at, eligible,
    market_*/model_* scores, exec EV.

    ``games_with_box_score`` separates the two reasons a realized value can be missing
    (Ruling 22): the GAME has no box score yet (skip ``no_box_score``, counted) versus
    the game is ingested and the PLAYER has no row — zero targets/carries/dropbacks, so
    the realized stat IS 0 and every rung settles NO. Scoring only players who touched
    the ball would systematically drop the low tail. Empty default = fail closed:
    nothing is scored as a zero unless the game is provably present.

    ``census`` (optional) accumulates, across every ladder, executable_ev's crossed-rung
    rejections (``crossed_rungs``) and anchor_snapshot's per-ticker anchor accounting
    (``mixed_anchor_ladders``, ``rungs_without_pre_anchor_quote``), so the run payload
    can say how many quotes were unusable and how many rungs the anchor could not
    reach."""
    rows: list[Row] = []
    for key, snaps in ladders.items():
        stub = {"game_key": key.game_key, "gsis_id": key.gsis_id, "stat": key.stat}
        gk = kick.get(key.game_key)
        if gk is None:
            rows.append({**stub, "skip": "no_kickoff"})
            continue
        game_id, kickoff = gk
        y = realized.get((key.gsis_id, game_id))
        zero_involvement = False
        if y is None:
            if game_id not in games_with_box_score:
                rows.append({**stub, "skip": "no_box_score"})
                continue
            y, zero_involvement = 0.0, True
        ladder_id = f"{key.game_key}/{key.gsis_id}/{key.stat}"
        anchor = anchor_snapshot(
            snaps, kickoff, hours_before=anchor_hours, census=census, ladder_id=ladder_id
        )
        if anchor is None:
            rows.append({**stub, "skip": "no_anchor"})
            continue
        rungs = _rungs_at(anchor)
        stamps = [r["observed_at"] for r in anchor]
        model = _baseline(
            _prior_history(hist, key.gsis_id, game_id),
            unit=unit,
            prior_mean=prior_mean,
            prior_sd=prior_sd,
        )
        scores = score_ladder(
            rungs, realized=y, models={"empirical_player": model}, crps_floor=_crps_floor(unit)
        )
        row: Row = {
            **stub,
            "game_id": game_id,
            # Ruling 27: the anchor is assembled per ticker, so it can span grids. The
            # three fields are the honest description of ONE anchor: when the freshest
            # chosen rung was quoted, how far the STALEST chosen rung sits behind the
            # cutoff, and how wide the ladder's own stamps spread.
            "anchor_at": max(stamps).isoformat(),
            # the stamp basis travels with the value: anchor_at is the quote's
            # observed_at (real instant), NOT the hour-truncated captured_at bucket.
            "anchor_stamp_basis": "observed_at",
            "anchor_lag_max_seconds": (
                kickoff - timedelta(hours=anchor_hours) - min(stamps)
            ).total_seconds(),
            "anchor_spread_seconds": (max(stamps) - min(stamps)).total_seconds(),
            "realized": y,
            "zero_involvement": zero_involvement,
            "n_rungs": len(rungs),
            **scores,
        }
        if scores.get("eligible"):
            row["exec_ev_cents"] = executable_ev(
                rungs,
                model.exceedance(np.array([t for t, _, _ in rungs])),
                census=census,
                ladder_id=ladder_id,
            )
        rows.append(row)
    return rows


# Deliberately NO `gsis_id IS NOT NULL` / `game_key IS NOT NULL` predicate: an unjoinable
# row has to be COUNTED in the census, and a row filtered out in SQL is a row nothing
# downstream can see. The Kalshi path makes the same choice (load_snapshots counters).
_ODDS_SQL = """
SELECT captured_at, game_key, gsis_id, bookmaker, line, over_price, under_price
FROM nfl_prop_odds_lines
WHERE source = 'historical' AND stat = %s
"""


def sportsbook_ladders(
    db: Db, *, season: int, stat: str, anchor_hours: float, kick: Mapping[str, tuple[str, datetime]]
) -> tuple[dict[LadderKey, list[tuple[float, float]]], dict[str, int]]:
    """Ruling 1: per (game, player, stat) the reference book's alternate lines at the anchor,
    as (line, de-vigged P(over)) pairs. Reference book = most distinct lines (tie → draftkings,
    then the lexicographically larger name so an unordered SQL scan cannot change the answer).

    Returns ``(ladders, census)``. The census is the fail-closed accounting the Kalshi path
    gets from ``load_snapshots``' counters: nothing is dropped without being counted.
    ``rows``/``unresolved_player``/``unknown_game_key`` count ROWS; the deliberately
    different ``no_quote_at_or_before_anchor`` counts PLAYER-GAMES that had rows but none
    at or before the anchor — a row-count there would say nothing about how many ladders
    went missing.
    """
    rows = db.fetch_all_dicts(_ODDS_SQL, (stat,))
    by_key: dict[tuple[str, str], dict[str, dict[float, tuple[int, int, datetime]]]] = defaultdict(
        lambda: defaultdict(dict)
    )
    joinable: set[tuple[str, str]] = set()
    census = {
        "rows": len(rows),
        "unresolved_player": 0,
        "unknown_game_key": 0,
        "no_quote_at_or_before_anchor": 0,
        "ladders": 0,
    }
    for r in rows:
        if r["gsis_id"] is None:
            census["unresolved_player"] += 1
            continue
        gk = kick.get(r["game_key"]) if r["game_key"] is not None else None
        if gk is None:
            census["unknown_game_key"] += 1
            continue
        joinable.add((r["game_key"], r["gsis_id"]))
        cutoff = gk[1] - timedelta(hours=anchor_hours)
        if r["captured_at"] > cutoff:
            continue
        book = by_key[(r["game_key"], r["gsis_id"])][r["bookmaker"]]
        prev = book.get(float(r["line"]))
        if prev is None or r["captured_at"] > prev[2]:  # latest snapshot at/before the anchor
            book[float(r["line"])] = (int(r["over_price"]), int(r["under_price"]), r["captured_at"])
    census["no_quote_at_or_before_anchor"] = len(joinable - set(by_key))
    out: dict[LadderKey, list[tuple[float, float]]] = {}
    for (game_key, gsis_id), books in by_key.items():
        ref = max(books, key=lambda b: (len(books[b]), b == "draftkings", b))
        out[LadderKey(game_key, gsis_id, stat, "SPORTSBOOK")] = [
            (line, devig_over(o, u)) for line, (o, u, _) in sorted(books[ref].items())
        ]
    census["ladders"] = len(out)
    for bucket in ("unresolved_player", "unknown_game_key", "no_quote_at_or_before_anchor"):
        if census[bucket]:
            logger.warning(
                "sportsbook census (stat=%s, anchor=T-%sh): %s=%d — counted, not silently dropped",
                stat,
                anchor_hours,
                bucket,
                census[bucket],
            )
    return out, census


def score_all_sportsbook(
    ladders: Mapping[LadderKey, list[tuple[float, float]]],
    kick: Mapping[str, tuple[str, datetime]],
    realized: Mapping[tuple[str, str], float],
    hist: Mapping[str, list[tuple[int, int, float]]],
    *,
    stat: str,
    unit: str,
    prior_mean: float,
    prior_sd: float,
    games_with_box_score: Collection[str] = (),
) -> list[Row]:
    """Sportsbook twin of score_all: the market ladder is ladder_from_probs(pairs);
    eligible = ≥4 distinct lines; no exec EV. Same Ruling-22 zero-involvement rule."""
    rows: list[Row] = []
    for key, pairs in ladders.items():
        stub = {"game_key": key.game_key, "gsis_id": key.gsis_id, "stat": key.stat}
        gk = kick.get(key.game_key)
        if gk is None:
            rows.append({**stub, "skip": "no_kickoff"})
            continue
        game_id, _ = gk
        y = realized.get((key.gsis_id, game_id))
        zero_involvement = False
        if y is None:
            if game_id not in games_with_box_score:
                rows.append({**stub, "skip": "no_box_score"})
                continue
            y, zero_involvement = 0.0, True
        if not pairs:
            # mirrors score_all's "no_anchor": the key exists but carries no quote the
            # anchor could use, so it must appear in the skips dict, not vanish.
            rows.append({**stub, "skip": "no_anchor"})
            continue
        mkt = ladder_from_probs(pairs)
        model = _baseline(
            _prior_history(hist, key.gsis_id, game_id),
            unit=unit,
            prior_mean=prior_mean,
            prior_sd=prior_sd,
        )
        # placeholder cents so score_ladder's signature is satisfied; market is passed explicitly
        rungs = [(t, 1, 99) for t, _ in sorted(pairs)]
        scores = score_ladder(
            rungs,
            realized=y,
            models={"empirical_player": model},
            market=mkt,
            market_eligible=(mkt is not None and len({t for t, _ in pairs}) >= 4),
            crps_floor=_crps_floor(unit),
        )
        rows.append(
            {
                **stub,
                "game_id": game_id,
                "realized": y,
                "zero_involvement": zero_involvement,
                "n_rungs": len(pairs),
                **scores,
            }
        )
    return rows


def summarise(rows: list[Row], *, model: str = "empirical_player") -> Row:
    scored = [r for r in rows if r.get("eligible") and f"{model}_mtb" in r]
    per_game: dict[str, list[float]] = defaultdict(list)
    per_game_ev: dict[str, list[float]] = defaultdict(list)
    n_tradeable = 0
    for r in scored:
        per_game[r["game_id"]].append(r["market_mtb"] - r[f"{model}_mtb"])
        # the sportsbook path has no bid/ask, so its rows carry no EV at all — a
        # missing key must read as "unmeasured" (None), never as a 0¢ edge. Ruling 26
        # adds the second unmeasured shape: a PRESENT key whose value is None means the
        # Kalshi ladder had no in-band tradeable rung, which is likewise not a 0¢ edge.
        ev = r.get("exec_ev_cents")
        if ev is not None:
            n_tradeable += 1
            per_game_ev[r["game_id"]].append(float(ev))
    game_means = {g: float(np.mean(v)) for g, v in per_game.items()}
    mean, lo, hi = game_cluster_bootstrap(game_means)
    skips: dict[str, int] = defaultdict(int)
    for r in rows:
        if "skip" in r:
            skips[r["skip"]] += 1
        elif not r.get("eligible"):
            skips["no_market"] += 1
    crps_excess = [r["market_crps"] - r[f"{model}_crps"] for r in scored]
    return {
        "n_ladders": len(rows),
        "n_eligible": len(scored),
        "n_games": len(per_game),
        # Ruling 26: how many scored ladders actually had a tradeable in-band rung.
        # `executable_ev_mean_cents` averages over exactly these; without the count a
        # reader cannot tell a mean over 2 ladders from a mean over 200.
        "n_ladders_with_tradeable_rung": n_tradeable,
        # Ruling 22: scored at realized=0 because the game HAS a box score and the
        # player has no row in it. Counted so the low tail is visible, not implicit.
        "n_zero_involvement": sum(1 for r in rows if r.get("zero_involvement")),
        "skips": dict(skips),
        "market": {
            "mtb_mean": float(np.mean([r["market_mtb"] for r in scored])) if scored else None,
            "crps_mean": float(np.mean([r["market_crps"] for r in scored])) if scored else None,
        },
        "models": {
            model: {
                "mtb_excess_mean": mean,
                "mtb_excess_ci95": [lo, hi],
                "crps_excess_mean": float(np.mean(crps_excess)) if scored else None,
                # mean over GAMES of the per-game mean of the non-None per-ladder
                # values (Ruling 26); None when no ladder in the read was tradeable.
                "executable_ev_mean_cents": (
                    float(np.mean([np.mean(v) for v in per_game_ev.values()]))
                    if per_game_ev
                    else None
                ),
            }
        },
    }


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {raw!r}")
    return value


def cut_to_clusters(
    primary: list[Row],
    secondary: list[Row],
    kick: Mapping[str, tuple[str, datetime]],
    *,
    first_n: int | None = None,
    through_week: int | None = None,
) -> tuple[list[Row], list[Row], Row | None]:
    """Cut a read to the first ``first_n`` game clusters in kickoff order, or to the games
    of weeks ``<= through_week`` (prereg §5, 2026-10-19: the operator's "First 19, then week
    6"). With neither, the read is returned untouched and the cutoff is None.

    A game is a cluster when it has an ELIGIBLE ladder in the primary read; eligibility
    needs a settled result to exist, never its value, so the cut reads no outcome. Ties in
    kickoff are broken by game_id. The secondary (T-24h) read is cut to the primary read's
    clusters, plus its own census rows inside the span, so both anchors describe the same
    clusters. A game inside the cut with no eligible ladder keeps its skip and no_market
    rows, so the skip census covers the same span; a row whose game cannot be placed
    (no_kickoff) is kept and counted unplaceable.

    The cut applies to the scored rows only: every runner census and extras key stays
    season-wide (Kalshi: ``snapshot_census``, ``anchor_census``, ``crossed_rungs``,
    ``scalar_void``, ``n_unresolved_rows``, ``n_nonbinary_rows``; sportsbook:
    ``sportsbook_census``, ``crossed_rungs``, ``scalar_void``), and the cutoff record says
    so."""
    if first_n is None and through_week is None:
        return primary, secondary, None
    kickoff_of = {gid: ko for gid, ko in kick.values()}

    def game(r: Row) -> str | None:
        gid = r.get("game_id")
        if gid is not None:
            return str(gid)
        gk = kick.get(str(r.get("game_key")))
        return None if gk is None else gk[0]

    def in_weeks(g: str) -> bool:
        return through_week is None or _season_week_of(g)[1] <= through_week

    ordered = sorted(
        {g for r in primary if r.get("eligible") and (g := game(r)) is not None and in_weeks(g)},
        key=lambda g: (kickoff_of[g], g),
    )
    chosen = ordered if first_n is None else ordered[:first_n]
    picked = set(chosen)
    edge = (kickoff_of[chosen[-1]], chosen[-1]) if chosen else None

    def keep(r: Row) -> bool:
        g = game(r)
        if g is None:
            return True
        if not in_weeks(g):
            return False
        if r.get("eligible"):
            return g in picked
        if first_n is None:
            return True
        return edge is not None and (kickoff_of[g], g) <= edge

    kept = [r for r in primary if keep(r)]
    meta: Row = {
        "first_n_clusters": first_n,
        "through_week": through_week,
        "n_clusters": len(chosen),
        "games": chosen,
        "last_kickoff": None if edge is None else edge[0].isoformat(),
        "rows_outside_cutoff": len(primary) - len(kept),
        "unplaceable_rows": sum(1 for r in primary if game(r) is None),
        "census_scope": (
            "every runner census and extras key is season-wide, not cut "
            "(Kalshi: snapshot_census, anchor_census, crossed_rungs, scalar_void, "
            "n_unresolved_rows, n_nonbinary_rows; "
            "sportsbook: sportsbook_census, crossed_rungs, scalar_void)"
        ),
    }
    kept2 = [r for r in secondary if keep(r)]
    meta["secondary_rows_outside_cutoff"] = len(secondary) - len(kept2)
    return kept, kept2, meta


_SCALAR_SQL = """
SELECT r.ticker, r.event_ticker, r.result, r.expiration_value, r.settlement_value, r.close_time,
       s.gsis_id, s.game_key, s.stat, MAX(s.last_price) AS last_price
FROM nfl_prop_market_results r JOIN nfl_prop_ladder_snapshots s USING (ticker)
WHERE r.result = 'scalar' AND s.series = %s
GROUP BY 1,2,3,4,5,6,7,8,9
"""

_SCALAR_STATS_SQL = (
    "SELECT gsis_id, game_id, dropbacks, rush_attempts, targets "
    "FROM player_game_stats WHERE season = %s"
)


def scalar_void_table(
    db: Db, *, series: str, season: int, kick: Mapping[str, tuple[str, datetime]]
) -> list[Row]:
    """Every scalar-settled market × whether the player has a box-score row for that game (and
    dropbacks/touches). This is the empirical answer to 'what does an inactive vs
    active-no-snap player settle to'."""
    stats = {
        (r["gsis_id"], r["game_id"]): r for r in db.fetch_all_dicts(_SCALAR_STATS_SQL, (season,))
    }
    out: list[Row] = []
    for r in db.fetch_all_dicts(_SCALAR_SQL, (series,)):
        gk = kick.get(r["game_key"])
        pg = stats.get((r["gsis_id"], gk[0])) if gk and r["gsis_id"] else None
        out.append(
            {
                "ticker": r["ticker"],
                "had_stat_row": pg is not None,
                "dropbacks_or_touches": (
                    (pg["dropbacks"] + pg["rush_attempts"] + pg["targets"]) if pg else 0
                ),
                "expiration_value": r["expiration_value"],
                "settlement_value": r["settlement_value"],
                "last_price": r["last_price"],
            }
        )
    return out


def json_safe(value: Any) -> Any:
    """Recursively replace non-finite floats (NaN, ±inf) with None.

    ``game_cluster_bootstrap`` returns NaN for an empty read, and Python's ``json``
    happily writes a bare ``NaN``/``Infinity`` token — which is NOT JSON. Every strict
    parser (``jq``, ``json.loads(..., parse_constant=...)``, Go, PostgreSQL's
    ``jsonb``) rejects the file, so the ONE artifact an unmeasurable run exists to
    leave behind is the one no downstream reader can open. None says "unmeasurable",
    which is what the NaN meant.
    """
    if isinstance(value, Mapping):
        return {k: json_safe(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [json_safe(v) for v in value]
    if isinstance(value, float | np.floating):
        return None if not math.isfinite(float(value)) else float(value)
    return value


def _fmt_ev(v: float | None) -> str:
    """None = no ladder had an in-band rung: UNMEASURED, never rendered as a 0¢ edge."""
    return "unmeasured" if v is None else f"{v:.2f}¢"


def write_report(path: Path, payload: Row) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    safe = json_safe(payload)
    # allow_nan=False so a non-finite that json_safe somehow missed RAISES here rather
    # than silently writing an unparseable artifact (fail closed, never silent).
    path.write_text(json.dumps(safe, indent=2, default=str, allow_nan=False))
    md = path.with_suffix(".md")
    # the markdown reads the SAME sanitised payload, so the two artifacts of one run
    # cannot disagree (a `nan` in the prose beside a `null` in the JSON)
    payload = safe
    m = payload["models"]["empirical_player"]
    md.write_text(
        f"# Paired read — {payload['series']} season {payload['season']} ({payload['label']})\n\n"
        f"- anchor T-{payload['anchor_hours']}h · ladders {payload['n_ladders']} · "
        f"eligible {payload['n_eligible']} · games {payload['n_games']}\n"
        f"- market mean-threshold Brier {payload['market']['mtb_mean']}\n"
        f"- empirical_player excess {m['mtb_excess_mean']} "
        f"(95% game-cluster CI {m['mtb_excess_ci95']}), "
        f"exec EV {_fmt_ev(m['executable_ev_mean_cents'])} over "
        f"{payload.get('n_ladders_with_tradeable_rung', 0)} tradeable ladder(s)\n"
        f"- skips {payload['skips']} · scalar-settled markets {len(payload['scalar_void'])}\n"
        f"- verdict {payload.get('verdict', 'unknown')}\n"
    )


# position/season priors, keyed by the player_game_stats column the series scores
_PRIORS: dict[str, tuple[float, float]] = {
    "passing_yards": (215.0, 75.0),
    "receiving_yards": (45.0, 35.0),
    "rushing_yards": (40.0, 35.0),
    "receptions": (3.5, 2.5),
    "passing_tds": (1.4, 1.1),
    "touchdowns": (0.4, 0.6),
}


@dataclass(frozen=True)
class ScoreInputs:
    """The season-scoped joins both market sources score against, read once."""

    kick: dict[str, tuple[str, datetime]]
    realized: dict[tuple[str, str], float]
    hist: dict[str, list[tuple[int, int, float]]]
    box_score_games: frozenset[str]
    stat: str
    unit: str
    prior_mean: float
    prior_sd: float


def _run_kalshi(
    db: Db, inp: ScoreInputs, *, series: str, season: int, anchors: tuple[float, float]
) -> tuple[list[Row], list[Row], Row]:
    """Kalshi snapshots as the market. Returns (primary rows, secondary rows, payload extras)."""
    ladders, n_unresolved, n_nonbinary, snapshot_census = load_snapshots(db, series=series)

    def _score(hours: float) -> tuple[list[Row], dict[str, int]]:
        # seeded, not defaulted-on-read: a key absent from the payload cannot be told
        # apart from a check that never ran (the crypto crossed-rung lesson).
        census: dict[str, int] = {
            "crossed_rungs": 0,
            "mixed_anchor_ladders": 0,
            "rungs_without_pre_anchor_quote": 0,
        }
        scored = score_all(
            ladders,
            inp.kick,
            inp.realized,
            inp.hist,
            anchor_hours=hours,
            stat=inp.stat,
            unit=inp.unit,
            prior_mean=inp.prior_mean,
            prior_sd=inp.prior_sd,
            games_with_box_score=inp.box_score_games,
            census=census,
        )
        return scored, census

    primary, primary_census = _score(anchors[0])
    secondary, secondary_census = _score(anchors[1])
    anchor_keys = ("mixed_anchor_ladders", "rungs_without_pre_anchor_quote")
    extras: Row = {
        "n_unresolved_rows": n_unresolved,
        "n_nonbinary_rows": n_nonbinary,
        "snapshot_census": snapshot_census,
        "crossed_rungs": {
            "primary": primary_census["crossed_rungs"],
            "secondary": secondary_census["crossed_rungs"],
        },
        "anchor_census": {
            "primary": {k: primary_census[k] for k in anchor_keys},
            "secondary": {k: secondary_census[k] for k in anchor_keys},
        },
        "scalar_void": scalar_void_table(db, series=series, season=season, kick=inp.kick),
    }
    return primary, secondary, extras


def _run_sportsbook(
    db: Db, inp: ScoreInputs, *, season: int, anchors: tuple[float, float]
) -> tuple[list[Row], list[Row], Row]:
    """Ruling 1: sportsbook-implied ladders (de-vigged alternate lines) as the market.
    No bid/ask there, so no executable EV and no scalar-void table."""

    def _score(hours: float) -> tuple[list[Row], dict[str, int]]:
        books, census = sportsbook_ladders(
            db, season=season, stat=inp.stat, anchor_hours=hours, kick=inp.kick
        )
        scored = score_all_sportsbook(
            books,
            inp.kick,
            inp.realized,
            inp.hist,
            stat=inp.stat,
            unit=inp.unit,
            prior_mean=inp.prior_mean,
            prior_sd=inp.prior_sd,
            games_with_box_score=inp.box_score_games,
        )
        return scored, census

    primary, primary_census = _score(anchors[0])
    secondary, secondary_census = _score(anchors[1])
    extras: Row = {
        "scalar_void": [],
        "sportsbook_census": {"primary": primary_census, "secondary": secondary_census},
        # NULL-means-unmeasurable, never a default bucket: nfl_prop_odds_lines carries
        # American over/under prices, not a two-sided book, so this path calls
        # executable_ev zero times and "0 crossed rungs" would assert a check that
        # never ran. Mirrors executable_ev_mean_cents being None here.
        "crossed_rungs": {"primary": None, "secondary": None},
    }
    return primary, secondary, extras


def verdict(payload: Row) -> str:
    """``unmeasurable`` when no ladder survived eligibility to be scored.

    A read of zero ladders is not a STOP and not a GO — it says the instrument
    produced nothing, and the payload has to say so in its own words rather than
    leave a reader to infer it from ``n_ladders: 0`` under a GO/STOP heading.
    """
    # n_eligible, not n_ladders: n_ladders counts skipped rows too, so a week whose
    # every ladder was skipped (e.g. no_box_score because the pbp ingest did not run)
    # would otherwise read "measurable" with nothing scored — the same silent zero one
    # layer up.
    return "unmeasurable" if not payload.get("n_eligible") else "measurable"


def exit_code(payload: Row) -> int:
    """2 = DETECTION (an unmeasurable read), 0 = a read that produced ladders."""
    return 2 if verdict(payload) == "unmeasurable" else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--season", type=int, default=2026)
    ap.add_argument("--series", default="KXNFLPASSYDS")
    ap.add_argument("--anchor-hours", type=float, default=2.0)
    ap.add_argument("--secondary-anchor-hours", type=float, default=24.0)
    ap.add_argument("--label", default="preseason")
    ap.add_argument("--out", default=None)
    ap.add_argument("--market-source", choices=("kalshi", "sportsbook"), default="kalshi")
    # Two separate looks (prereg §5, 2026-10-19), never one: both together would be an
    # unregistered third read. _positive_int rejects any N < 1 before a read starts, so 0
    # reads nothing at all and a negative N cannot slice the read from the end.
    cut = ap.add_mutually_exclusive_group()
    cut.add_argument(
        "--first-n-clusters",
        type=_positive_int,
        default=None,
        help="read only the first N game clusters in kickoff order (prereg §5, 2026-10-19)",
    )
    cut.add_argument(
        "--through-week",
        type=_positive_int,
        default=None,
        help="read only the games of weeks <= W (prereg §5, 2026-10-19)",
    )
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO)
    from sibyl.domains.nfl_props.series import load_series

    spec = load_series()[args.series]
    prior_mean, prior_sd = _PRIORS[spec.stat]
    db = SibylDatabase.from_env()
    payload: Row = {
        "season": args.season,
        "series": args.series,
        "label": args.label,
        "anchor_hours": args.anchor_hours,
        "market_source": args.market_source,
    }
    inp = ScoreInputs(
        kick=kickoff_index(db, season=args.season),
        realized=realized_index(db, season=args.season, stat=spec.stat),
        hist=history_index(db, season=args.season, stat=spec.stat),
        box_score_games=box_score_games(db, season=args.season),
        stat=spec.stat,
        unit=spec.unit,
        prior_mean=prior_mean,
        prior_sd=prior_sd,
    )
    anchors = (args.anchor_hours, args.secondary_anchor_hours)
    if args.market_source == "kalshi":
        rows, rows2, extras = _run_kalshi(
            db, inp, series=args.series, season=args.season, anchors=anchors
        )
    else:
        rows, rows2, extras = _run_sportsbook(db, inp, season=args.season, anchors=anchors)
    rows, rows2, payload["cutoff"] = cut_to_clusters(
        rows, rows2, inp.kick, first_n=args.first_n_clusters, through_week=args.through_week
    )
    payload.update(extras)
    payload.update(summarise(rows))
    payload["secondary_anchor"] = {
        "anchor_hours": args.secondary_anchor_hours,
        **summarise(rows2),
    }
    payload["rows"] = rows
    payload["verdict"] = verdict(payload)
    out = Path(args.out or f"reports/nfl_props/paired_read_{args.season}_{args.label}.json")
    write_report(out, payload)
    logger.info(
        "wrote %s: %s",
        out,
        {k: payload[k] for k in ("n_ladders", "n_eligible", "n_games", "skips", "verdict")},
    )
    code = exit_code(payload)
    if code:
        logger.error(
            "paired read UNMEASURABLE: 0 ladders for series=%s season=%s "
            "(skips=%s, unresolved_rows=%s, nonbinary_rows=%s, sources=%s) — "
            "wrote %s so the empty read is on the record, exiting %d",
            args.series,
            args.season,
            payload.get("skips"),
            payload.get("n_unresolved_rows"),
            payload.get("n_nonbinary_rows"),
            payload.get("snapshot_census"),
            out,
            code,
        )
    sys.exit(code)


if __name__ == "__main__":
    main()
