#!/usr/bin/env python3
"""Hourly oneshot: capture every OPEN Kalshi NFL player-prop rung with its real
two-sided quote into nfl_prop_ladder_snapshots (spec P0-3). Record-only.

Exit codes: 0 ok · 1 BREAKAGE — the API/DB was unreachable, or the results sweep
could not read one or more tickers (``sweep_errors``, Ruling 29) · 2 DETECTION,
in two distinct branches:

* markets were listed but NOTHING was written (parser/config drift; the
  dead-producer lesson: a healthy timer with an empty table must not look green);
* NO markets were listed at all AND a kickoff exists within 7 days — in season,
  an empty prop slate means the series config or the venue changed under us.
  Out of season an empty slate is the correct answer, not a detection: it is
  simply a WARNING and exit 0 (Ruling 32), or the hourly timer pages ~4,000
  times between February and August.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sibyl.db import SibylDatabase
from sibyl.domains.nfl_props.parser import parse_prop_ticker
from sibyl.domains.nfl_props.players import PlayerResolver
from sibyl.domains.nfl_props.series import PropSeries, load_series, series_for_season
from sibyl.domains.nfl_props.store import (
    LadderSnapshot,
    MarketResult,
    MarketTerms,
    write_results,
    write_snapshots,
    write_terms,
    write_unresolved,
)
from sibyl.exchanges.kalshi.auth import KalshiAuth
from sibyl.exchanges.kalshi.client import ContractNotFoundError, KalshiClient

logger = logging.getLogger("nfl_props.capture")


@dataclass
class CaptureStats:
    markets: int = 0
    written: int = 0
    unparsed: int = 0
    unresolved: int = 0
    results_swept: int = 0
    rotated_out: int = 0
    sweep_errors: int = 0
    # rules text -> nfl_prop_market_terms (migration 075). NON-FATAL by design: the
    # snapshots are committed first, and a terms failure is logged and counted here,
    # never raised and never in the exit code.
    terms_written: int = 0  # distinct (ticker, rules_sha256) rows sent
    terms_missing: int = 0  # parsed markets carrying neither rules field: no row
    terms_failed: int = 0  # rows lost to a failed terms write


@dataclass
class SweepStats:
    """What the results sweep did. ``rotated_out`` is a TERMINAL outcome, not an error.

    ``errors`` is NOT: it counts tickers the sweep could not read at all (the blanket
    ``except Exception`` — a timeout, a 500, an auth failure). Before Ruling 29 those
    were logged and then dropped on the floor, so a sweep that failed on every single
    ticker still exited 0 and the timer looked green while the settlement archive went
    unwritten. ``_main`` folds this into ``CaptureStats.sweep_errors`` and the exit code
    is 1 (BREAKAGE outranks the 2 of a DETECTION).
    """

    written: int = 0
    rotated_out: int = 0
    errors: int = 0


async def capture_once(
    client,
    db,
    *,
    series: dict[str, PropSeries],
    season: int,
    now: datetime,
    resolver: PlayerResolver,
    status: str = "open",
    clock: Callable[[], datetime] | None = None,
) -> CaptureStats:
    stats = CaptureStats()
    rows: list[LadderSnapshot] = []
    terms: list[MarketTerms] = []
    cache: dict[str, str | None] = {}
    # TWO stamps (Ruling 31). `stamp` is the hour-truncated BUCKET: it is the PK's
    # idempotency key, so a re-run inside the hour conflicts instead of duplicating.
    # `now` is the REAL observation instant — the timer fires at :07, so a quote read
    # at 15:07:30 buckets to 15:00:00 and would otherwise pass the scorer's `<= 15:00`
    # T-2h cutoff for every :00/:05 kickoff, i.e. the anchor could read a price from
    # AFTER the anchor. Only the bucket may be truncated.
    stamp = now.replace(minute=0, second=0, microsecond=0)
    # observed_at is sampled PER RESPONSE, not once at run start (panel pass 2): the
    # run begins at :07 but a slow series can be read minutes later, and a quote read
    # at :22 stamped :07 would sneak past a :20/:25 kickoff's T-2h cutoff — the same
    # leak Ruling 31 closed for the hour bucket, one layer down. `clock` is injectable
    # so tests pin exact stamps; None = the real clock.
    tick = clock or (lambda: datetime.now(UTC))
    for s in series_for_season(series, season):
        # The ONE opt-in caller of the listing's rules text: the default listing is pinned
        # byte-identical because kalshi_reindex.py hashes it (see parse_market_listing).
        markets = await client.get_markets(series_ticker=s, status=status, with_rules=True)
        read_at = tick()
        for m in markets:
            stats.markets += 1
            t = parse_prop_ticker(m["ticker"], series)
            if t is None:
                stats.unparsed += 1
                logger.warning("unparsed prop ticker %s", m["ticker"])
                continue
            key = f"{t.season}:{t.team}:{t.player_key}"
            if key not in cache:
                cache[key] = resolver.resolve(t)
                if cache[key] is None:
                    stats.unresolved += 1
                    write_unresolved(db, t.season, t.team, t.player_key, resolver.last_reason)
            fs = m.get("floor_strike")
            rows.append(
                LadderSnapshot(
                    captured_at=stamp,
                    observed_at=read_at,
                    ticker=t.raw,
                    event_ticker=str(m.get("event_ticker") or t.event_ticker),
                    series=t.series,
                    stat=t.stat,
                    player_key=t.player_key,
                    gsis_id=cache[key],
                    game_key=t.game_key,
                    floor_strike=float(fs) if fs is not None else t.floor_strike,
                    # `or 0`, not a dict default: the venue sends the KEY with a
                    # null VALUE for an untraded rung, and `int(None)` is a TypeError
                    # that kills the whole hour's capture over one dead strike.
                    yes_bid=int(m.get("yes_bid") or 0),
                    yes_ask=int(m.get("yes_ask") or 0),
                    yes_bid_size=int(m.get("yes_bid_size") or 0),
                    yes_ask_size=int(m.get("yes_ask_size") or 0),
                    last_price=int(m.get("last_price") or 0),
                    volume=int(m.get("volume") or 0),
                    open_interest=int(m.get("open_interest") or 0),
                    status=str(m.get("status", "")),
                    source="live",
                )
            )
            rp, rs = m.get("rules_primary"), m.get("rules_secondary")
            if rp is None and rs is None:
                stats.terms_missing += 1
            else:
                terms.append(
                    MarketTerms(
                        ticker=t.raw,
                        event_ticker=str(m.get("event_ticker") or t.event_ticker),
                        rules_primary=rp,
                        rules_secondary=rs,
                        observed_at=read_at,
                    )
                )
    stats.written = write_snapshots(db, rows)
    # AFTER the snapshots commit, on its own connection: the terms are a record beside
    # the capture, and a failure to write them (075 not applied, a bad row) must not cost
    # the hour's quotes. Logged and counted, never raised.
    try:
        stats.terms_written = write_terms(db, terms)
    except Exception:  # noqa: BLE001 — non-fatal by design; counted in terms_failed
        stats.terms_failed = len(terms)
        logger.exception("terms write failed for %d rows; snapshots are committed", len(terms))
    if stats.terms_missing:
        logger.warning("%d listed markets carried no rules text", stats.terms_missing)
    return stats


# One kickoff inside this window is what makes an empty prop slate a DETECTION rather
# than the off-season's correct answer. 7 days: Kalshi lists a week's props around the
# preceding weekend, so a Tuesday with no kickoff for 7 days has nothing to list.
IN_SEASON_LOOKAHEAD_DAYS = 7

_IN_SEASON_SQL = "SELECT 1 FROM games WHERE kickoff BETWEEN %s AND %s LIMIT 1"


def _in_season(db, now: datetime) -> bool:
    """Is there an NFL kickoff within the next ``IN_SEASON_LOOKAHEAD_DAYS``?

    Read from `games` — the schedule table — rather than a hard-coded month range, so a
    schedule change, an international week or a playoff round cannot silently move the
    season boundary out from under the detection.
    """
    rows = db.fetch_all_dicts(_IN_SEASON_SQL, (now, now + timedelta(days=IN_SEASON_LOOKAHEAD_DAYS)))
    if rows:
        return True
    # Can't-answer is NOT off-season (panel pass 2): an EMPTY games table does not
    # fail the query, it answers [] — and an unloaded schedule must not license the
    # hourly capture to exit 0 through a real in-season empty slate. If the schedule
    # holds nothing within ±180 days either, treat the slate as IN season so the
    # empty read stays a detection (fail toward paging, never toward silence).
    wide = db.fetch_all_dicts(
        _IN_SEASON_SQL, (now - timedelta(days=180), now + timedelta(days=180))
    )
    if not wide:
        logger.warning(
            "games has no kickoff within +/-180 days — schedule unloaded/empty; "
            "treating as IN season so an empty slate stays a detection"
        )
        return True
    return False


def exit_code(stats: CaptureStats, *, in_season: bool) -> int:
    """1 = BREAKAGE · 2 = DETECTION · 0 = ok.

    ``sweep_errors`` is checked FIRST (Ruling 29): the repo's contract is that 1 means
    something is broken and 2 means something was detected, so a sweep that could not
    read the venue must not be reported as a clean capture just because the snapshot
    write succeeded.

    ``markets == 0`` is a DETECTION only when a kickoff is within
    ``IN_SEASON_LOOKAHEAD_DAYS`` (Ruling 32). Off season the venue lists no prop
    markets because there are none to list — that is the instrument working, and
    paging on it every hour from February to August is how an alarm gets muted before
    the one hour it matters. It still WARNS, so the run is never silent.

    ``markets > 0 and written == 0`` stays a DETECTION in or out of season: rows were
    listed and none reached the table, which is drift no season explains.
    """
    if stats.sweep_errors > 0:
        return 1
    if stats.markets == 0:
        if in_season:
            return 2
        logger.warning(
            "no open prop markets listed; no kickoff within %d days — off-season, "
            "not a detection (exit 0)",
            IN_SEASON_LOOKAHEAD_DAYS,
        )
        return 0
    return 2 if stats.written == 0 else 0


# Ruling 18: only QUIET tickers are swept. The hourly capture lists OPEN markets
# only, so a ticker whose most recent live snapshot is older than SWEEP_QUIET_HOURS
# has dropped off the open list — i.e. it has closed. Without the HAVING clause the
# sweep called get_market on every open market (5-10k in-season), hourly, to learn
# nothing: an open market has no result by definition.
_UNRESOLVED_RESULTS_SQL = """
SELECT s.ticker, MIN(s.captured_at) AS first_seen, MAX(s.captured_at) AS last_seen
FROM nfl_prop_ladder_snapshots s
LEFT JOIN nfl_prop_market_results r USING (ticker)
WHERE (r.ticker IS NULL OR r.result = '') AND s.source = 'live'
GROUP BY s.ticker
HAVING MAX(s.captured_at) < %s
"""

SWEEP_QUIET_HOURS = 3  # a ticker absent from the last 3 hourly captures has closed

# A terminal `result` that is NOT a Kalshi settlement: the market 404'd, so the venue
# will never tell us how it settled. Written once so the ticker leaves the candidate
# set; the scorer excludes it and counts it under its own census key (Ruling 19).
ROTATED_OUT = "rotated_out"

RESULT_STALE_DAYS = (
    45  # Kalshi rotates settled markets out of its API at ~60-90 days (verified 2026-08-29)
)


async def sweep_results(client, db, *, now: datetime) -> SweepStats:
    """Harvest `result`/`settlement_ts` for every QUIET snapshotted ticker with no result.

    Kalshi is the settlement authority but only for ~2-3 months; after that the
    market 404s and nfl_prop_market_results is the ONLY record. So every capture
    run also sweeps: a ticker still unresolved 45 days after first sight is logged
    at WARNING (page-worthy) — 15+ days before rotation.

    Candidates are gated on quiet (Ruling 18): a ticker whose latest ``source='live'``
    snapshot is older than ``SWEEP_QUIET_HOURS`` is one the hourly open-market listing
    stopped returning, i.e. it closed. Everything still open is skipped — polling it
    can only ever return the empty result it already has.
    """
    cutoff = now - timedelta(hours=SWEEP_QUIET_HOURS)
    rows = db.fetch_all_dicts(_UNRESOLVED_RESULTS_SQL, (cutoff,))
    out: list[MarketResult] = []
    rotated = errors = 0
    for r in rows:
        age_days = (now - r["first_seen"]).days
        try:
            m = await client.get_market(r["ticker"])
        except ContractNotFoundError:
            # A 404 is AUTHORITATIVE rotated-out (the crypto settlement reconciler makes
            # the same call). Without a terminal row the ticker stays a candidate and is
            # re-polled every hour forever, and the archive never says what became of it.
            rotated += 1
            logger.warning(
                "results sweep: %s 404s after %d days — rotated out of the Kalshi API; "
                "writing terminal result='%s'",
                r["ticker"],
                age_days,
                ROTATED_OUT,
            )
            out.append(
                MarketResult(
                    ticker=str(r["ticker"]),
                    event_ticker="",
                    result=ROTATED_OUT,
                    expiration_value=None,
                    settlement_value=None,
                    settled_at=None,
                    close_time=None,
                )
            )
            continue
        except Exception as exc:  # noqa: BLE001 — count + continue; the ticker stays a candidate
            errors += 1
            logger.error(
                "results sweep: %s unreadable after %d days: %s", r["ticker"], age_days, exc
            )
            continue
        if str(m.get("result") or "") not in ("yes", "no", "scalar"):
            if age_days >= RESULT_STALE_DAYS:
                logger.warning(
                    "results sweep: %s unresolved for %d days (>= %d days) — rotation imminent",
                    r["ticker"],
                    age_days,
                    RESULT_STALE_DAYS,
                )
            continue
        out.append(
            MarketResult(
                ticker=str(m["ticker"]),
                event_ticker=str(m.get("event_ticker") or ""),
                result=str(m["result"]),
                expiration_value=m.get("expiration_value"),
                settlement_value=m.get("settlement_value"),
                settled_at=_parse_ts(m.get("settlement_ts")),
                close_time=_parse_ts(m.get("close_time")),
            )
        )
    return SweepStats(written=write_results(db, out), rotated_out=rotated, errors=errors)


def _parse_ts(s: str | int | float | None) -> datetime | None:
    """Kalshi timestamp → aware UTC datetime, accepting BOTH shapes.

    The live API returns ISO strings (``2026-09-11T03:40:00Z``) and that is what the
    fixtures copy, but ``parse_market_listing`` passes ``settlement_ts`` through
    untouched and the venue also serves it as an INT EPOCH (see
    ``tests/unit/exchanges/kalshi/test_client.py``: ``"settlement_ts": 1789999999``).
    Accepting only one shape means the other becomes an unhandled ValueError inside
    the sweep. Falsy (None, "", 0) is unset — epoch 0 is never a real settlement.
    """
    if not s:
        return None
    if isinstance(s, int | float) and not isinstance(s, bool):
        return datetime.fromtimestamp(float(s), tz=UTC)
    d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)  # naive == UTC, never local


async def _main(args: argparse.Namespace) -> int:
    series = load_series()
    client = KalshiClient(KalshiAuth.from_env())
    try:
        db = SibylDatabase.from_env()
        now = datetime.now(UTC)
        stats = await capture_once(
            client,
            db,
            series=series,
            season=args.season,
            now=now,
            resolver=PlayerResolver(db),
            status=args.status,
        )
        sweep = await sweep_results(client, db, now=now)
        stats.results_swept, stats.rotated_out = sweep.written, sweep.rotated_out
        stats.sweep_errors = sweep.errors
        # asked only when it can change the verdict, and INSIDE the try: a schedule
        # query that fails is breakage (1), not a licence to assume off-season.
        in_season = _in_season(db, now) if stats.markets == 0 else True
    except Exception:  # noqa: BLE001 — a oneshot must report, not raise into systemd silently
        logger.exception("capture failed")
        return 1
    finally:
        await client.close()
    logger.info("capture: %s (in_season=%s)", stats, in_season)
    return exit_code(stats, in_season=in_season)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--season", type=int, required=True)
    ap.add_argument("--status", default="open")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    sys.exit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
