"""Typed rows + idempotent PG writers for the prop observer (migrations 064, 075).

Writers take a ``db`` with ``get_connection()`` (``sibyl.db.SibylDatabase``)
so unit tests inject a fake; nothing here opens its own connection.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import astuple, dataclass
from datetime import datetime

from psycopg2.extras import execute_values

_SOURCES = ("live", "candlestick")


@dataclass(frozen=True)
class LadderSnapshot:
    """One rung at one capture. FIELD ORDER IS THE `_SNAP_SQL` COLUMN ORDER —
    ``write_snapshots`` ships ``astuple(row)`` positionally, so reordering a field here
    silently writes every value into the wrong column (pinned by test).

    Two stamps, deliberately (Ruling 31): ``captured_at`` is the hour-truncated BUCKET
    that makes a re-run inside the hour conflict instead of duplicate, and
    ``observed_at`` is the real instant the quote was read. The scorer's anchor cutoff
    reads ``observed_at``; only the bucket may be truncated.
    """

    captured_at: datetime
    observed_at: datetime
    ticker: str
    event_ticker: str
    series: str
    stat: str
    player_key: str
    gsis_id: str | None
    game_key: str
    floor_strike: float
    yes_bid: int
    yes_ask: int
    yes_bid_size: int
    yes_ask_size: int
    last_price: int
    volume: int
    open_interest: int
    status: str
    source: str


@dataclass(frozen=True)
class MarketResult:
    ticker: str
    event_ticker: str
    result: str
    expiration_value: str | None
    settlement_value: str | None
    settled_at: datetime | None
    close_time: datetime | None


_SNAP_SQL = """
INSERT INTO nfl_prop_ladder_snapshots
    (captured_at, observed_at, ticker, event_ticker, series, stat, player_key, gsis_id,
     game_key, floor_strike, yes_bid, yes_ask, yes_bid_size, yes_ask_size, last_price,
     volume, open_interest, status, source)
VALUES %s
ON CONFLICT (captured_at, ticker, source) DO UPDATE SET gsis_id = EXCLUDED.gsis_id
WHERE nfl_prop_ladder_snapshots.gsis_id IS NULL AND EXCLUDED.gsis_id IS NOT NULL
"""
# Ruling 30: DO NOTHING let a NULL-gsis_id row shadow the resolved one FOREVER. The
# weekly backfill writes candlestick rows before the player resolves (a rookie not yet
# in rosters_weekly), and the next week's re-run — now able to resolve him — conflicted
# on (captured_at, ticker, source) and was discarded, so the ladder stayed unjoinable
# and the scorer counted it under n_unresolved_rows every week thereafter.
#
# The WHERE clause is what keeps the exit-2 detection alive: PostgreSQL counts a
# DO UPDATE row in rowcount, so an unconditional SET would make a same-hour re-run
# report "N rows written" and the capture could never detect a dead producer. With the
# clause, rowcount = inserts + REPAIRS (NULL -> resolved) only.

_RESULT_SQL = """
INSERT INTO nfl_prop_market_results
    (ticker, event_ticker, result, expiration_value, settlement_value, settled_at, close_time)
VALUES %s
ON CONFLICT (ticker) DO UPDATE SET
    result = CASE
        WHEN EXCLUDED.result = 'rotated_out'
             AND nfl_prop_market_results.result IN ('yes', 'no', 'scalar')
            THEN nfl_prop_market_results.result
        WHEN EXCLUDED.result IN ('yes', 'no', 'scalar', 'rotated_out') THEN EXCLUDED.result
        ELSE nfl_prop_market_results.result END,
    event_ticker = CASE
        WHEN EXCLUDED.event_ticker = '' THEN nfl_prop_market_results.event_ticker
        ELSE EXCLUDED.event_ticker END,
    expiration_value = COALESCE(EXCLUDED.expiration_value,
                                nfl_prop_market_results.expiration_value),
    settlement_value = COALESCE(EXCLUDED.settlement_value,
                                nfl_prop_market_results.settlement_value),
    settled_at = COALESCE(EXCLUDED.settled_at, nfl_prop_market_results.settled_at),
    close_time = COALESCE(EXCLUDED.close_time, nfl_prop_market_results.close_time),
    fetched_at = NOW()
"""
# The upsert must never REGRESS a settlement. Two writers land here — the hourly sweep
# and the weekly backfill — and either can re-read a market whose payload has since gone
# empty (rotated out mid-flight, a partial listing). Unconditional SETs would overwrite
# a recorded 'yes' with '' and a settled_at with NULL, and this table is the ONLY durable
# record once Kalshi drops the market. So: a terminal `result` only ever replaces another
# terminal one, an empty `event_ticker` never overwrites a known one, and every nullable
# column keeps its existing value when the incoming one is NULL.


@dataclass(frozen=True)
class MarketTerms:
    """One market's rules text as one listing response showed it (migration 075).

    ``rules_primary`` / ``rules_secondary`` are the venue's strings verbatim, ``None`` when
    the key was absent or the value not a string. ``observed_at`` is that response's read
    time; :func:`write_terms` sends it as both ``observed_at`` and ``last_seen_at``.
    """

    ticker: str
    event_ticker: str | None
    rules_primary: str | None
    rules_secondary: str | None
    observed_at: datetime


def rules_sha256(rules_primary: str | None, rules_secondary: str | None) -> str:
    """THE identity of one version of a market's terms (migration 075's ``rules_sha256``).

    sha256 hex of ``json.dumps([rules_primary, rules_secondary], ensure_ascii=False)``
    encoded UTF-8. The JSON list keeps ``None`` (``null``) apart from ``""`` and the two
    fields apart from each other (``("ab", "")`` is not ``("a", "b")``). Computed here and
    nowhere else.
    """
    payload = json.dumps([rules_primary, rules_secondary], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_TERMS_SQL = """
INSERT INTO nfl_prop_market_terms
    (ticker, event_ticker, rules_primary, rules_secondary, rules_sha256, observed_at, last_seen_at)
VALUES %s
ON CONFLICT (ticker, rules_sha256) DO UPDATE SET
    last_seen_at = GREATEST(nfl_prop_market_terms.last_seen_at, EXCLUDED.last_seen_at)
"""
# The conflict key is the text's identity, so a repeat sighting of the SAME text only moves
# last_seen_at forward. observed_at (the first sighting) and the text are never rewritten:
# a changed text has a different rules_sha256 and lands as a second row for the ticker,
# which is the only record that the venue edited it (the API serves the current text only).
# GREATEST, not EXCLUDED: an older read landing late must not move last_seen_at backwards.

_UNRESOLVED_SQL = """
INSERT INTO nfl_props_unresolved_players (season, team, player_key, reason)
VALUES (%s, %s, %s, %s)
ON CONFLICT (season, team, player_key) DO UPDATE SET reason = EXCLUDED.reason, last_seen = NOW()
"""


def write_snapshots(db, rows: list[LadderSnapshot]) -> int:
    if not rows:
        return 0
    for r in rows:
        if r.source not in _SOURCES:
            raise ValueError(f"bad source {r.source!r} for {r.ticker}")
        if r.captured_at.tzinfo is None:
            raise ValueError(f"naive captured_at for {r.ticker}")
        # same rule for the anchor-bearing stamp: a naive datetime here would be read
        # as local time by psycopg2 and could silently move a quote across the cutoff.
        if r.observed_at.tzinfo is None:
            raise ValueError(f"naive observed_at for {r.ticker}")
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            # ONE statement (page_size = len(rows)) so cur.rowcount is the true
            # number of rows INSERTED — a re-run that conflicts on every row
            # returns 0, which exit_code() must see (rows sent != rows written).
            # Under Ruling 30's conditional upsert the count is inserts + REPAIRS
            # (a row whose gsis_id was NULL and is now resolved); a re-run inside
            # the same hour with IDENTICAL rows still returns 0, because the WHERE
            # clause matches nothing — the detection is preserved by construction.
            # Dedupe on the PK INSIDE the batch, last wins: with DO UPDATE, PostgreSQL
            # raises "ON CONFLICT DO UPDATE command cannot affect row a second time"
            # when one statement proposes the same (captured_at, ticker, source)
            # twice (verified on pg16 2026-08-30) — DO NOTHING used to swallow that
            # silently. A paginated get_markets overlap must not abort the hour.
            unique: dict[tuple, LadderSnapshot] = {}
            for r in rows:
                unique[(r.captured_at, r.ticker, r.source)] = r
            batch = [astuple(r) for r in unique.values()]
            execute_values(cur, _SNAP_SQL, batch, page_size=max(len(batch), 1))
            inserted = int(cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0)
        conn.commit()
    return inserted


def write_results(db, rows: list[MarketResult]) -> int:
    if not rows:
        return 0
    # Same intra-batch rule as write_snapshots: a DO UPDATE cannot touch one row
    # twice in a statement, so dedupe on the PK (ticker), last wins. Unreachable by
    # today's callers (the sweep GROUPs by ticker; the backfill writes batches of 1)
    # -- this closes the asymmetry before a future caller finds it the hard way.
    unique = {r.ticker: r for r in rows}
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            execute_values(cur, _RESULT_SQL, [astuple(r) for r in unique.values()], page_size=500)
        conn.commit()
    return len(unique)


def write_unresolved(db, season: int, team: str, player_key: str, reason: str) -> None:
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(_UNRESOLVED_SQL, (season, team, player_key, reason))
        conn.commit()


def write_terms(db, rows: list[MarketTerms]) -> int:
    """Upsert rules-text versions into ``nfl_prop_market_terms``; returns rows SENT.

    Its own connection and commit, so a failure here cannot roll back the snapshots the
    capture committed before calling it. The return is the number of distinct
    (ticker, rules_sha256) rows sent: new versions plus refreshed ``last_seen_at``.
    """
    if not rows:
        return 0
    for r in rows:
        if r.observed_at.tzinfo is None:
            raise ValueError(f"naive observed_at for {r.ticker}")
    # One statement cannot DO UPDATE the same row twice (see write_snapshots), so merge a
    # repeat inside the batch, keeping its first sighting and its last.
    merged: dict[tuple[str, str], list] = {}
    for r in rows:
        key = (r.ticker, rules_sha256(r.rules_primary, r.rules_secondary))
        if key in merged:
            cur_row = merged[key]
            cur_row[5] = min(cur_row[5], r.observed_at)
            cur_row[6] = max(cur_row[6], r.observed_at)
        else:
            merged[key] = [
                r.ticker,
                r.event_ticker,
                r.rules_primary,
                r.rules_secondary,
                key[1],
                r.observed_at,
                r.observed_at,
            ]
    batch = [tuple(v) for v in merged.values()]
    with db.get_connection() as conn:
        with conn.cursor() as cur:
            execute_values(cur, _TERMS_SQL, batch, page_size=max(len(batch), 1))
        conn.commit()
    return len(batch)
