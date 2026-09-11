#!/usr/bin/env python3
"""Resumable: backfill every settled Kalshi NFL prop market still inside the
venue's ~2-3-month retention window (spec P0-4, corrected 2026-08-29 — there is
NO 2025 history; Kalshi rotates settled markets out of the public API).

/events?series_ticker&status=settled  →  /markets?event_ticker  →  hourly
candlesticks per market (source='candlestick', one row per candle close)  →
nfl_prop_market_results (result yes|no|scalar, expiration_value,
settlement_value, settlement_ts). An IN-SEASON event that lists but returns zero
markets and has no candlestick row on disk is the rotation signature — counted as
``lost_events``, logged at WARNING, never treated as done. One already archived is
``archived_events`` (not a loss); one from another season is never fetched.
Rate: authenticated client (20 r/s). Run weekly (Tue, after the capture) so the
archive stays complete for whatever the hourly capture missed.

``--resume`` skips tickers that already carry THIS script's own output — a
``source='candlestick'`` row in nfl_prop_ladder_snapshots (Ruling 16a). It
deliberately does NOT key on nfl_prop_market_results: the hourly capture's
results sweep writes a result row within ~1h of every settlement, so a
result-keyed done-set marks every in-season market done before the Tuesday
backfill ever runs, and no candlestick history is ever archived. The done-set
is unscoped by season because nfl_prop_ladder_snapshots carries no `season`
column (the ticker's season lives in the ticker text; migration 064).

Exit codes: 0 ok · 1 BREAKAGE (an API/DB error on any series) · 2 DETECTION —
either an in-season event was LOST (no markets, nothing archived), or in-season
events not proven archived were listed and the run wrote nothing AND skipped
nothing (a fully caught-up run skips, which is work, not a silent empty). Other
seasons' events never count: pre-season the settled listing is nothing but last
season's leftovers. See ``exit_code``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime

from sibyl.db import SibylDatabase
from sibyl.domains.nfl_props.parser import PropTicker, event_ticker_season, parse_prop_ticker
from sibyl.domains.nfl_props.players import PlayerResolver
from sibyl.domains.nfl_props.series import PropSeries, load_series, series_for_season
from sibyl.domains.nfl_props.store import (
    LadderSnapshot,
    MarketResult,
    write_results,
    write_snapshots,
    write_unresolved,
)
from sibyl.exchanges.kalshi.auth import KalshiAuth
from sibyl.exchanges.kalshi.client import KalshiClient

logger = logging.getLogger("nfl_props.backfill")


@dataclass
class BackfillStats:
    events: int = 0
    markets: int = 0
    candles: int = 0
    skipped: int = 0
    unparsed: int = 0
    unresolved: int = 0
    no_candles: int = 0
    # In-season (or unparseable-ticker) listed event with zero markets. Partitioned
    # by `archived_events` + `lost_events` below — see `exit_code`.
    empty_events: int = 0
    # …of which: this script had ALREADY archived candlestick rows for the event
    # before the venue rotated its markets out (post-season tail shape) — not a loss.
    archived_events: int = 0
    # …of which: no candlestick row exists for the event — rotated out before we
    # ever archived it. THE rotation signature.
    lost_events: int = 0
    # An event from ANOTHER season (last season's games outlive their markets in the
    # settled listing; parsed off the event ticker, never fetched). Not this run's
    # concern, so not part of the signature `exit_code` reads — see its docstring.
    other_season_events: int = 0
    # Event tickers the grammar could not classify. Treated as in-season (they
    # stay in the detection pool) but counted apart so a venue-side grammar drift
    # reads as itself in the stats line rather than as a rotation loss.
    unclassified_events: int = 0
    errors: int = 0


def _cents(sub: dict | None, key: str = "close_dollars") -> int:
    try:
        return int(round(float((sub or {}).get(key, 0) or 0) * 100))
    except (TypeError, ValueError):
        return 0


def _int_fp(v) -> int:
    try:
        return int(float(v or 0))
    except (TypeError, ValueError):
        return 0


def _ts(s: str | int | float | None) -> datetime | None:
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


def candles_to_snapshots(
    candles: list[dict], *, ticker: PropTicker, gsis_id: str | None, status: str
) -> list[LadderSnapshot]:
    out: list[LadderSnapshot] = []
    for c in candles:
        ts = c.get("end_period_ts")
        if ts is None:
            continue
        # the candle CLOSE is both the bucket and the observation instant — there is no
        # capture lag to record for a historical candle (Ruling 31), so the two stamps
        # are equal here and differ only on the live path.
        close = datetime.fromtimestamp(int(ts), tz=UTC)
        out.append(
            LadderSnapshot(
                captured_at=close,
                observed_at=close,
                ticker=ticker.raw,
                event_ticker=ticker.event_ticker,
                series=ticker.series,
                stat=ticker.stat,
                player_key=ticker.player_key,
                gsis_id=gsis_id,
                game_key=ticker.game_key,
                floor_strike=ticker.floor_strike,
                yes_bid=_cents(c.get("yes_bid")),
                yes_ask=_cents(c.get("yes_ask")),
                yes_bid_size=0,
                yes_ask_size=0,
                last_price=_cents(c.get("price")),
                volume=_int_fp(c.get("volume_fp")),
                open_interest=_int_fp(c.get("open_interest_fp")),
                status=status,
                source="candlestick",
            )
        )
    return out


def market_to_result(m: dict) -> MarketResult:
    return MarketResult(
        ticker=m["ticker"],
        event_ticker=m.get("event_ticker", ""),
        result=str(m.get("result") or ""),
        expiration_value=m.get("expiration_value"),
        settlement_value=m.get("settlement_value"),
        settled_at=_ts(m.get("settlement_ts")),
        close_time=_ts(m.get("close_time")),
    )


async def backfill_series(
    client,
    db,
    *,
    series_ticker: str,
    season: int,
    series: dict[str, PropSeries],
    resolver: PlayerResolver,
    done: set[str],
    archived: set[str] | None = None,
) -> BackfillStats:
    """One series. ``done`` = market tickers this script already archived;
    ``archived`` = EVENT tickers with any candlestick row on disk (the archive-
    aware half of the rotation signature, see :func:`exit_code`)."""
    archived = archived or set()
    st = BackfillStats()
    events = await client.get_events(series_ticker=series_ticker, status="settled")
    for ev in events:
        st.events += 1
        raw_event_ticker = str(ev["event_ticker"])
        # Canonical form for classification and the archive lookup: the rows on
        # disk carry the parser's reconstructed (uppercased) event ticker, so a
        # listing that ever came back lower/mixed-case would otherwise read as
        # LOST (panel 2026-09-07 round 2). The venue call keeps the raw value.
        event_ticker = raw_event_ticker.upper()
        # Season is an EVENT property, read off the ticker BEFORE any market
        # fetch. gmk 2026-09-01 / 09-07 (pre-season, --season 2026): KXNFLREC
        # listed 161 settled events, every one a 25NOV/25DEC game whose markets
        # Kalshi had rotated out — events=161, markets=0, skipped=0 read as
        # "this season's markets rotated out" and paged for a loss that never
        # happened. Another season's event is counted on its own, never fetched
        # (its markets would only have been skipped anyway), and stays out of
        # the detection. An unparseable ticker falls through as in-season: the
        # guard fails toward alarm, never away from it.
        ev_season = event_ticker_season(event_ticker)
        if ev_season is None:
            # Counted so a grammar drift shows up as itself in the stats line;
            # still treated as in-season below (fail toward alarm, never away).
            st.unclassified_events += 1
        elif ev_season != season:
            st.other_season_events += 1
            logger.debug(
                "%s: season %d (backfilling %d) — ignored", event_ticker, ev_season, season
            )
            continue
        markets = await client.get_markets(event_ticker=raw_event_ticker)
        if not markets:
            st.empty_events += 1
            if event_ticker in archived:
                # Archived on an earlier run, rotated out since: the post-season
                # tail shape (every settled event of a finished season, all
                # already on disk). Not a loss. Summarised per series below.
                st.archived_events += 1
                logger.debug("%s: archived earlier, markets rotated out since", event_ticker)
            else:
                st.lost_events += 1
                logger.warning(
                    "%s lists but has no retrievable markets and nothing archived — LOST "
                    "(rotated out before capture, or its markets never produced a candle)%s",
                    event_ticker,
                    "" if ev_season is not None else " [ticker did not classify — grammar drift?]",
                )
            continue
        for m in markets:
            st.markets += 1
            if m["ticker"] in done:
                st.skipped += 1
                continue
            t = parse_prop_ticker(m["ticker"], series)
            if t is None:
                st.unparsed += 1
                logger.warning("unparsed settled ticker %s", m["ticker"])
                continue
            if t.season != season:
                # another season's market inside the window (e.g. Jan playoffs) — not an error
                st.skipped += 1
                continue
            gsis = resolver.resolve(t)
            if gsis is None:
                st.unresolved += 1
                write_unresolved(db, t.season, t.team, t.player_key, resolver.last_reason)
                # still record the ladder (gsis_id NULL) so the price history is not lost; NOT done
            open_ts, close_ts = _ts(m.get("open_time")), _ts(m.get("close_time"))
            if open_ts is None or close_ts is None or close_ts <= open_ts:
                st.errors += 1
                logger.error(
                    "%s: missing/invalid open_time/close_time — skipped, will retry", m["ticker"]
                )
                continue
            try:
                candles = await client.get_candlesticks(
                    series_ticker,
                    m["ticker"],
                    start_ts=int(open_ts.timestamp()),
                    end_ts=int(close_ts.timestamp()),
                    period_interval=60,
                )
            except Exception as exc:  # noqa: BLE001 — count + continue; exit code carries it
                st.errors += 1
                logger.error("%s: candlesticks failed: %s", m["ticker"], exc)
                continue
            rows = candles_to_snapshots(
                candles, ticker=t, gsis_id=gsis, status=str(m.get("status", ""))
            )
            if not rows:
                st.no_candles += 1
                logger.warning(
                    "%s: zero candles in [%s, %s] — not marked done", m["ticker"], open_ts, close_ts
                )
                continue
            st.candles += write_snapshots(db, rows)
            res = market_to_result(m)
            write_results(db, [res])
            if res.result in ("yes", "no", "scalar") and gsis is not None:
                done.add(m["ticker"])
    if st.other_season_events:
        logger.info(
            "%s: %d other-season event(s) ignored (backfilling %d)",
            series_ticker,
            st.other_season_events,
            season,
        )
    if st.archived_events:
        logger.info(
            "%s: %d event(s) archived earlier whose markets have since rotated out — not a loss",
            series_ticker,
            st.archived_events,
        )
    return st


# Ruling 16a: the done-set is THIS script's own output — a candlestick row — not a
# settlement result. The hourly capture's results sweep writes nfl_prop_market_results
# within ~1h of settlement, so keying on `result <> ''` marked every in-season market
# done before the weekly backfill could archive a single candle. Unscoped by season:
# nfl_prop_ladder_snapshots has no `season` column (migration 064).
# Ruling 30: `AND gsis_id IS NOT NULL`. A ticker archived while its player was still
# unresolvable (a rookie missing from rosters_weekly) was marked done forever by its own
# NULL-gsis_id candlestick rows, so the weekly re-run never retried it and the ladder
# stayed unjoinable. Retrying it costs one candlestick call a week and the store's
# conditional upsert REPAIRS the existing rows in place once the player resolves.
_RESUME_DONE_SQL = (
    "SELECT DISTINCT ticker FROM nfl_prop_ladder_snapshots "
    "WHERE source = 'candlestick' AND gsis_id IS NOT NULL"
)
# Event-level archive presence for the rotation signature. Deliberately NOT
# filtered on gsis_id: an event whose candles are on disk under an unresolved
# player was still archived — the rows exist and are repaired in place later.
_ARCHIVED_EVENTS_SQL = (
    "SELECT DISTINCT event_ticker FROM nfl_prop_ladder_snapshots WHERE source = 'candlestick'"
)


def exit_code(st: BackfillStats) -> int:
    """0 ok · 1 BREAKAGE (an API/DB error) · 2 DETECTION (ran clean, wrote nothing).

    The repo's contract is 1 = broken, 2 = detected, so an API error is a 1 — it used
    to be folded into the 2 and read as "the venue rotated the market out" (Ruling 23).
    ``skipped`` counts as work: a caught-up ``--resume`` run legitimately writes zero
    candles because every market already has its candlestick history, and that must
    not read as the rotation signature either (Ruling 16a).

    The detection is scoped to the season being backfilled and is archive-aware:

    * ``other_season_events`` never count. Pre-season, every settled event under a
      series can be a stub from LAST season (gmk 2026-09-07: KXNFLREC 161/161), and
      reading that as "this season's markets rotated out" exited 2 and paged for a
      loss that never happened.
    * ``lost_events`` — an in-season event with no markets AND no candlestick row on
      disk — is a loss whatever else the run did: it trips 2 even beside skipped or
      written markets, so a caught-up run cannot mask it (panel 2026-09-07).
    * ``archived_events`` — no markets, but rows on disk — are not a loss. Without
      this, the finished season's tail (every event a stub, all already archived)
      would page weekly from ~Apr until the ``--season`` bump.
    * The silent-run signature is kept for the remainder: in-season events not
      proven archived, nothing written, nothing skipped.

    Accepted limits (panel 2026-09-07 round 2, documented rather than built): "archived"
    means at least ONE candlestick row for the event — a partially archived event whose
    remaining markets rotated out reads as archived, because no market inventory
    survives rotation; and a market that legitimately never produced a candle and was
    later removed reads as LOST for as long as its event stays in the settled listing.
    Both need a persisted per-market inventory to distinguish, which does not exist.
    """
    if st.errors > 0:
        return 1
    if st.lost_events > 0:
        return 2
    silent_pool = st.events - st.other_season_events - st.archived_events
    return 2 if (silent_pool > 0 and st.candles == 0 and st.skipped == 0) else 0


async def _main(args: argparse.Namespace) -> int:
    series = load_series()
    wanted = args.series.split(",") if args.series else series_for_season(series, args.season)
    client = KalshiClient(KalshiAuth.from_env())
    db = SibylDatabase.from_env()
    done = {r[0] for r in db.fetch_all(_RESUME_DONE_SQL)} if args.resume else set()
    # Always, resume or not: whether an event was archived is a fact about the
    # archive, and the rotation signature reads it (see `exit_code`).
    archived = {str(r[0]).upper() for r in db.fetch_all(_ARCHIVED_EVENTS_SQL) if r[0]}
    codes: list[int] = []
    try:
        for s in wanted:
            st = await backfill_series(
                client,
                db,
                series_ticker=s,
                season=args.season,
                series=series,
                resolver=PlayerResolver(db),
                done=done,
                archived=archived,
            )
            logger.info("%s: %s", s, st)
            codes.append(exit_code(st))
    finally:
        await client.close()
    # NOT max(): 1 (breakage) outranks 2 (detection), and max() would report a
    # detection while a series was erroring — the louder signal must win.
    return 1 if 1 in codes else (2 if 2 in codes else 0)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--season", type=int, default=2026)
    ap.add_argument(
        "--series", default="", help="comma list; default = all series configured for --season"
    )
    ap.add_argument("--resume", action="store_true")
    logging.basicConfig(level=logging.INFO)
    sys.exit(asyncio.run(_main(ap.parse_args())))


if __name__ == "__main__":
    main()
