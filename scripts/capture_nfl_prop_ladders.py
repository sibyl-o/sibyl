#!/usr/bin/env python3
"""Hourly oneshot: capture every OPEN Kalshi NFL player-prop rung with its real
two-sided quote into nfl_prop_ladder_snapshots (spec P0-3). Record-only.

Exit codes: 0 ok · 1 API/DB unreachable · 2 DETECTION — markets were listed but
nothing was written (parser/config drift; the dead-producer lesson: a healthy
timer with an empty table must not look green).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sibyl.db import SibylDatabase
from sibyl.domains.nfl_props.parser import parse_prop_ticker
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

logger = logging.getLogger("nfl_props.capture")


@dataclass
class CaptureStats:
    markets: int = 0
    written: int = 0
    unparsed: int = 0
    unresolved: int = 0
    results_swept: int = 0


async def capture_once(
    client,
    db,
    *,
    series: dict[str, PropSeries],
    season: int,
    now: datetime,
    resolver: PlayerResolver,
    status: str = "open",
) -> CaptureStats:
    stats = CaptureStats()
    rows: list[LadderSnapshot] = []
    cache: dict[str, str | None] = {}
    stamp = now.replace(
        minute=0, second=0, microsecond=0
    )  # hour-truncated: a re-run inside the hour conflicts, never duplicates
    for s in series_for_season(series, season):
        markets = await client.get_markets(series_ticker=s, status=status)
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
                    ticker=t.raw,
                    event_ticker=str(m.get("event_ticker") or t.event_ticker),
                    series=t.series,
                    stat=t.stat,
                    player_key=t.player_key,
                    gsis_id=cache[key],
                    game_key=t.game_key,
                    floor_strike=float(fs) if fs is not None else t.floor_strike,
                    yes_bid=int(m.get("yes_bid", 0)),
                    yes_ask=int(m.get("yes_ask", 0)),
                    yes_bid_size=int(m.get("yes_bid_size", 0)),
                    yes_ask_size=int(m.get("yes_ask_size", 0)),
                    last_price=int(m.get("last_price", 0)),
                    volume=int(m.get("volume", 0)),
                    open_interest=int(m.get("open_interest", 0)),
                    status=str(m.get("status", "")),
                    source="live",
                )
            )
    stats.written = write_snapshots(db, rows)
    return stats


def exit_code(stats: CaptureStats) -> int:
    # Both conditions are DETECTIONS: an empty slate on a capture run, or listed
    # markets that produced no new rows (a fresh hour must always insert).
    return 2 if stats.markets == 0 or stats.written == 0 else 0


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

RESULT_STALE_DAYS = (
    45  # Kalshi rotates settled markets out of its API at ~60-90 days (verified 2026-08-29)
)


async def sweep_results(client, db, *, now: datetime) -> int:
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
    for r in rows:
        age_days = (now - r["first_seen"]).days
        try:
            m = await client.get_market(r["ticker"])
        except Exception as exc:  # noqa: BLE001 — a 404 here IS the rotation event; must be loud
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
    return write_results(db, out)


def _parse_ts(s: str | None) -> datetime | None:
    if not s:
        return None
    d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return (d if d.tzinfo else d.replace(tzinfo=UTC)).astimezone(UTC)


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
        stats.results_swept = await sweep_results(client, db, now=now)
    except Exception:  # noqa: BLE001 — a oneshot must report, not raise into systemd silently
        logger.exception("capture failed")
        return 1
    finally:
        await client.close()
    logger.info("capture: %s", stats)
    return exit_code(stats)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--season", type=int, required=True)
    ap.add_argument("--status", default="open")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    sys.exit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
