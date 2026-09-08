#!/usr/bin/env python3
"""Targeted odds backfill — fetches only missing opening/closing snapshots.

Queries the games table for games without odds_history coverage,
computes the needed snapshot dates, and fetches them from The Odds API
historical endpoint.

Requires a paid Odds API plan (historical endpoint access).

Snapshot dates are derived backwards from kickoff (opening = kickoff−7d,
closing = kickoff−1d), so an IN-SEASON run's needed-list is mostly dates that
have not happened yet. ``run_backfill(..., max_snapshot_date=...)`` defaults to
today (UTC) and drops those — without it the weekly in-season timer
(``deploy/scripts/nfl-odds-backfill.sh``) would spend ~140 calls/week on
snapshots the historical endpoint cannot serve.

Usage:
    # Backfill everything missing (2020-2025)
    uv run python -m sibyl.domains.nfl.ingestion.backfill_odds

    # Specific seasons
    uv run python -m sibyl.domains.nfl.ingestion.backfill_odds --seasons 2025

    # Dry run (show what would be fetched, no API calls)
    uv run python -m sibyl.domains.nfl.ingestion.backfill_odds --dry-run

    # Resume after interruption (skips dates already fetched)
    uv run python -m sibyl.domains.nfl.ingestion.backfill_odds --resume

Environment:
    ODDS_API_KEY — required, from https://the-odds-api.com
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx


# Bootstrap .env early (before sibyl imports that might read os.environ)
def _find_and_load_env() -> None:
    """Walk up from this file to find .env in the project root.

    In test mode (SIBYL_TEST_MODE=1), only DB_* keys are injected.
    """
    test_mode = os.environ.get("SIBYL_TEST_MODE") == "1"
    p = Path(__file__).resolve().parent
    for _ in range(10):
        env = p / ".env"
        if env.is_file():
            for line in env.read_text().splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, _, v = line.partition("=")
                    k_s = k.strip()
                    if k_s not in os.environ:
                        if test_mode and not k_s.startswith("DB_"):
                            continue
                        os.environ[k_s] = v.strip()
            return
        p = p.parent


_find_and_load_env()

from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig  # noqa: E402
from sibyl.domains.nfl.ingestion.odds_ingest import (  # noqa: E402
    ODDS_API_BASE,
    ODDS_API_TEAM_MAP,
    SPORT,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# Progress file for resumption
PROGRESS_FILE = Path(__file__).parent / ".odds_backfill_progress.json"

DEFAULT_BOOKMAKERS = [
    "draftkings",
    "fanduel",
    "betmgm",
    "caesars",
    "pinnacle",
    "betrivers",
    "williamhill_us",
    "betus",
    "bovada",
    "betonlineag",
]
# spreads + totals ONLY (no h2h): The Odds API bills historical snapshots at
# 10 credits x markets x regions — h2h adds 50% cost and feeds NOTHING (the
# NFL market features read home_spread/over_under only; closing moneylines
# already arrive free via nflverse in games.home/away_moneyline). Verified
# 2026-07-10: 3 markets = 30 credits/call, 2 markets = 20.
DEFAULT_MARKETS = ["spreads", "totals"]


def get_missing_snapshot_dates(
    db: NFLDatabase,
    seasons: list[int],
) -> list[tuple[str, str]]:
    """Find (snapshot_date, label) pairs we need to fetch.

    Returns a deduplicated list of (date_str, 'opening'|'closing') tuples
    for games that have no odds_history coverage.
    """
    query = """
        WITH missing_games AS (
            SELECT g.game_id, g.kickoff::date as gameday
            FROM games g
            LEFT JOIN (
                SELECT DISTINCT game_id
                FROM odds_history
                WHERE market_type IN ('opening', 'closing')
            ) o ON g.game_id = o.game_id
            WHERE g.season = ANY(%s)
              AND g.kickoff IS NOT NULL
              AND o.game_id IS NULL
        )
        SELECT DISTINCT
            (gameday - 7)::text as snapshot_date,
            'opening' as label
        FROM missing_games
        UNION
        SELECT DISTINCT
            (gameday - 1)::text as snapshot_date,
            'closing' as label
        FROM missing_games
        ORDER BY snapshot_date, label
    """
    df = db.fetch_dataframe(query, (seasons,))
    return [(row["snapshot_date"], row["label"]) for _, row in df.iterrows()]


def load_progress() -> set[str]:
    """Load previously completed snapshot dates from progress file."""
    if PROGRESS_FILE.exists():
        data = json.loads(PROGRESS_FILE.read_text())
        return set(data.get("completed", []))
    return set()


def save_progress(completed: set[str]) -> None:
    """Save completed snapshot dates for resumption."""
    PROGRESS_FILE.write_text(json.dumps({"completed": sorted(completed)}))


def resolve_game_id(
    db: NFLDatabase,
    home_full: str,
    away_full: str,
    commence: str,
) -> str | None:
    """Resolve Odds API team names to a game_id in our DB."""
    home_abbr = ODDS_API_TEAM_MAP.get(home_full)
    away_abbr = ODDS_API_TEAM_MAP.get(away_full)
    if not home_abbr or not away_abbr:
        return None

    result = db.fetch_one(
        """
        SELECT game_id FROM games
        WHERE home_team = %s AND away_team = %s
          AND kickoff::date BETWEEN (%s::date - INTERVAL '1 day')
                                AND (%s::date + INTERVAL '1 day')
        LIMIT 1
        """,
        (home_abbr, away_abbr, commence, commence),
    )
    return str(result[0]) if result else None


def parse_event_odds(
    db: NFLDatabase,
    event: dict,
    label: str,
    captured_at: datetime,
) -> list[dict]:
    """Parse a single event's odds into rows for odds_history."""
    home_team = event.get("home_team", "")
    away_team = event.get("away_team", "")
    commence = event.get("commence_time", "")

    game_id = resolve_game_id(db, home_team, away_team, commence)
    if not game_id:
        return []

    rows = []
    for book in event.get("bookmakers", []):
        bookmaker_key = book.get("key", "")
        last_update = book.get("last_update")

        row = {
            "captured_at": captured_at,
            "game_id": game_id,
            "bookmaker": bookmaker_key,
            "market_type": label,
            "last_update": last_update,
            "home_spread": None,
            "away_spread": None,
            "home_spread_price": None,
            "away_spread_price": None,
            "over_under": None,
            "over_price": None,
            "under_price": None,
            "home_moneyline": None,
            "away_moneyline": None,
        }

        for market in book.get("markets", []):
            market_key = market.get("key", "")
            outcomes = {o["name"]: o for o in market.get("outcomes", [])}

            if market_key == "spreads":
                home_out = outcomes.get(home_team, {})
                away_out = outcomes.get(away_team, {})
                row["home_spread"] = home_out.get("point")
                row["away_spread"] = away_out.get("point")
                row["home_spread_price"] = home_out.get("price")
                row["away_spread_price"] = away_out.get("price")
            elif market_key == "totals":
                over_out = outcomes.get("Over", {})
                under_out = outcomes.get("Under", {})
                row["over_under"] = over_out.get("point")
                row["over_price"] = over_out.get("price")
                row["under_price"] = under_out.get("price")
            elif market_key == "h2h":
                home_out = outcomes.get(home_team, {})
                away_out = outcomes.get(away_team, {})
                row["home_moneyline"] = home_out.get("price")
                row["away_moneyline"] = away_out.get("price")

        rows.append(row)

    return rows


def store_odds_rows(db: NFLDatabase, rows: list[dict]) -> int:
    """Upsert odds rows into odds_history. Returns count stored."""
    if not rows:
        return 0

    query = """
        INSERT INTO odds_history (
            captured_at, game_id, bookmaker, market_type,
            home_spread, away_spread, home_spread_price, away_spread_price,
            over_under, over_price, under_price,
            home_moneyline, away_moneyline, last_update
        ) VALUES (
            %(captured_at)s, %(game_id)s, %(bookmaker)s, %(market_type)s,
            %(home_spread)s, %(away_spread)s,
            %(home_spread_price)s, %(away_spread_price)s,
            %(over_under)s, %(over_price)s, %(under_price)s,
            %(home_moneyline)s, %(away_moneyline)s, %(last_update)s
        )
        ON CONFLICT (captured_at, game_id, bookmaker, market_type)
        DO UPDATE SET
            home_spread = EXCLUDED.home_spread,
            away_spread = EXCLUDED.away_spread,
            home_spread_price = EXCLUDED.home_spread_price,
            away_spread_price = EXCLUDED.away_spread_price,
            over_under = EXCLUDED.over_under,
            over_price = EXCLUDED.over_price,
            under_price = EXCLUDED.under_price,
            home_moneyline = EXCLUDED.home_moneyline,
            away_moneyline = EXCLUDED.away_moneyline,
            last_update = EXCLUDED.last_update
    """
    stored = 0
    for row in rows:
        try:
            db.execute(query, row)
            stored += 1
        except Exception:
            logger.debug("Failed to store row for %s", row.get("game_id"), exc_info=True)
    return stored


async def fetch_snapshot(
    client: httpx.AsyncClient,
    api_key: str,
    snapshot_date: str,
    *,
    _retry_count: int = 0,
    _max_retries: int = 3,
) -> list[dict]:
    """Fetch historical odds for a single date. Returns list of events."""
    url = f"{ODDS_API_BASE}/historical/sports/{SPORT}/odds"
    params = {
        "apiKey": api_key,
        "regions": "us",
        "markets": ",".join(DEFAULT_MARKETS),
        "bookmakers": ",".join(DEFAULT_BOOKMAKERS),
        "oddsFormat": "american",
        "dateFormat": "iso",
        "date": f"{snapshot_date}T12:00:00Z",
    }

    try:
        response = await client.get(url, params=params)

        remaining = response.headers.get("x-requests-remaining", "?")
        used = response.headers.get("x-requests-used", "?")

        if response.status_code == 422:
            logger.warning(
                "  No data for %s (422 — date out of range). Remaining: %s",
                snapshot_date,
                remaining,
            )
            return []

        if response.status_code == 401:
            logger.error(
                "  Auth error (401) — check API plan supports historical. Remaining: %s",
                remaining,
            )
            return []

        if response.status_code == 429:
            if _retry_count >= _max_retries:
                logger.error(
                    "  Rate limited (429) after %d retries for %s — giving up",
                    _max_retries,
                    snapshot_date,
                )
                return []
            wait_secs = 60 * (2**_retry_count)  # Exponential backoff: 60, 120, 240s
            logger.warning(
                "  Rate limited (429). Waiting %ds (retry %d/%d)...",
                wait_secs,
                _retry_count + 1,
                _max_retries,
            )
            await asyncio.sleep(wait_secs)
            return await fetch_snapshot(
                client,
                api_key,
                snapshot_date,
                _retry_count=_retry_count + 1,
                _max_retries=_max_retries,
            )

        response.raise_for_status()
        payload = response.json()
        events: list[dict] = payload.get("data", [])

        logger.info(
            "  Fetched %s: %d events, %d bookmakers | credits: %s used, %s remaining",
            snapshot_date,
            len(events),
            sum(len(e.get("bookmakers", [])) for e in events),
            used,
            remaining,
        )
        return events

    except httpx.HTTPStatusError as exc:
        logger.warning(
            "  HTTP %d for %s: %s",
            exc.response.status_code,
            snapshot_date,
            exc.response.text[:200],
        )
        return []
    except httpx.RequestError as exc:
        logger.warning("  Request error for %s: %s", snapshot_date, exc)
        return []


async def run_backfill(
    seasons: list[int],
    dry_run: bool = False,
    resume: bool = False,
    max_snapshot_date: str | None = None,
) -> None:
    """Main backfill loop.

    ``max_snapshot_date`` (``YYYY-MM-DD``, default = today in UTC) is the
    newest snapshot date this run will ask the historical endpoint for.
    """
    api_key = os.environ.get("ODDS_API_KEY", "")
    if not api_key:
        logger.error("ODDS_API_KEY not set. Add it to .env or environment.")
        sys.exit(1)

    db = NFLDatabase(NFLDatabaseConfig.from_env())

    # Find what's missing
    needed = get_missing_snapshot_dates(db, seasons)
    logger.info(
        "Found %d snapshot dates to fetch for seasons %s",
        len(needed),
        seasons,
    )

    # Never ask for a snapshot that hasn't happened yet. The needed dates are
    # derived BACKWARDS from kickoff (opening = kickoff−7d, closing =
    # kickoff−1d), so mid-season most of them are still in the future — the
    # historical endpoint cannot serve those, and each attempt still bills the
    # per-call credit. Before this filter a weekly in-season run would have
    # burned ~140 calls/week on dates that do not exist yet (verified
    # 2026-09-08: 146 needed for season 2026, only 5 were <= today).
    # Default = today (UTC): the filter is a no-op for a genuinely historical
    # backfill and only bites the in-season case.
    cutoff = max_snapshot_date or datetime.now(UTC).date().isoformat()
    future = [(d, lab) for d, lab in needed if d > cutoff]
    if future:
        needed = [(d, lab) for d, lab in needed if d <= cutoff]
        logger.info(
            "Deferred %d snapshot date(s) after cutoff %s (not yet observable); %d remain",
            len(future),
            cutoff,
            len(needed),
        )

    if not needed:
        if future:
            # NOT "fully covered" — the remaining work is simply not fetchable
            # yet. Saying otherwise is how a starved feature stays invisible.
            logger.info(
                "Nothing fetchable yet: all %d remaining snapshot date(s) are after %s",
                len(future),
                cutoff,
            )
        else:
            logger.info("All games already have odds coverage!")
        db.close()
        return

    # Load resume progress
    completed: set[str] = set()
    if resume:
        completed = load_progress()
        before = len(needed)
        needed = [(d, lab) for d, lab in needed if f"{d}_{lab}" not in completed]
        logger.info("Resuming: %d already done, %d remaining", before - len(needed), len(needed))

    # Cost estimate
    api_calls = len(needed)
    credits_cost = api_calls * 10
    logger.info(
        "API calls needed: %d (≈%d credits). Estimated time: %d min",
        api_calls,
        credits_cost,
        max(1, api_calls * 2 // 60),
    )

    if dry_run:
        logger.info("DRY RUN — would fetch these dates:")
        for snapshot_date, label in needed[:20]:
            logger.info("  %s (%s)", snapshot_date, label)
        if len(needed) > 20:
            logger.info("  ... and %d more", len(needed) - 20)

        # Show per-season breakdown
        by_season: dict[str, int] = {}
        for snapshot_date, _ in needed:
            yr = snapshot_date[:4]
            by_season[yr] = by_season.get(yr, 0) + 1
        for yr in sorted(by_season):
            logger.info(
                "  Season ~%s: %d calls (%d credits)",
                yr,
                by_season[yr],
                by_season[yr] * 10,
            )

        db.close()
        return

    # Fetch and store
    total_rows = 0
    total_games_covered = 0

    async with httpx.AsyncClient(
        headers={"User-Agent": "Sibyl-NFL/1.0"},
        timeout=httpx.Timeout(30.0),
    ) as client:
        for i, (snapshot_date, label) in enumerate(needed, 1):
            progress_key = f"{snapshot_date}_{label}"
            logger.info(
                "[%d/%d] Fetching %s snapshot for %s...",
                i,
                len(needed),
                label,
                snapshot_date,
            )

            events = await fetch_snapshot(client, api_key, snapshot_date)

            captured_at = datetime.fromisoformat(f"{snapshot_date}T12:00:00+00:00")

            batch_rows = 0
            batch_games = set()
            for event in events:
                rows = parse_event_odds(db, event, label, captured_at)
                stored = store_odds_rows(db, rows)
                batch_rows += stored
                if stored > 0:
                    batch_games.add(rows[0]["game_id"] if rows else None)

            total_rows += batch_rows
            total_games_covered += len(batch_games)

            # Save progress
            completed.add(progress_key)
            if i % 10 == 0:
                save_progress(completed)

            # Rate limit: 1 request per second minimum
            await asyncio.sleep(1.2)

    # Final progress save
    save_progress(completed)

    logger.info(
        "Backfill complete: %d rows stored, ~%d games covered across %d API calls",
        total_rows,
        total_games_covered,
        len(needed),
    )

    # Final coverage report
    df = db.fetch_dataframe("""
        SELECT
            SUBSTRING(game_id FROM 1 FOR 4)::int as season,
            COUNT(DISTINCT game_id) as games_with_odds
        FROM odds_history
        WHERE market_type IN ('opening', 'closing')
        GROUP BY 1 ORDER BY 1
    """)
    total_df = db.fetch_dataframe("""
        SELECT season, COUNT(*) as total
        FROM games WHERE season BETWEEN 2020 AND 2025
        GROUP BY 1 ORDER BY 1
    """)
    merged = df.merge(total_df, on="season", how="right").fillna(0)
    logger.info("Final coverage:")
    for _, row in merged.iterrows():
        pct = 100 * row["games_with_odds"] / row["total"] if row["total"] > 0 else 0
        logger.info(
            "  %d: %d/%d games (%.0f%%)",
            int(row["season"]),
            int(row["games_with_odds"]),
            int(row["total"]),
            pct,
        )

    db.close()

    # Clean up progress file on success
    if PROGRESS_FILE.exists():
        PROGRESS_FILE.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill missing odds_history data from The Odds API"
    )
    parser.add_argument(
        "--seasons",
        type=int,
        nargs="+",
        default=[2020, 2021, 2022, 2023, 2024, 2025],
        help="Seasons to backfill (default: 2020-2025)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be fetched without making API calls",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume from previous interrupted run",
    )
    args = parser.parse_args()

    asyncio.run(
        run_backfill(
            seasons=args.seasons,
            dry_run=args.dry_run,
            resume=args.resume,
        )
    )


if __name__ == "__main__":
    main()
