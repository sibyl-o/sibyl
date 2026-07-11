#!/usr/bin/env python3
"""Run the MLB historical opening-odds backfill (The Odds API).

Usage (on gmk, /etc/sibyl/env sourced for ODDS_API_KEY + DB creds):
    uv run python scripts/backfill_mlb_odds.py --start 2026-03-25 --end 2026-07-11
    uv run python scripts/backfill_mlb_odds.py --start 2025-03-27 --end 2025-09-28 \
        --max-credits 1100

One opening snapshot per day (10:30 UTC), h2h+totals = 20 credits/day.
Resumable; stops at the credit floor (default 50) or --max-credits.
"""

from __future__ import annotations

import argparse
import logging
from datetime import UTC, date

from sibyl.domains.mlb.db import MLBDatabase
from sibyl.domains.mlb.ingestion.odds_backfill import MLBOddsBackfiller

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", type=date.fromisoformat)
    ap.add_argument("--end", type=date.fromisoformat)
    ap.add_argument("--today", action="store_true", help="capture today's snapshot only")
    ap.add_argument("--max-credits", type=int, default=None)
    args = ap.parse_args()

    if args.today:
        from datetime import datetime

        today = datetime.now(UTC).date()
        start = end = today
    elif args.start and args.end:
        start, end = args.start, args.end
    else:
        ap.error("provide --today or both --start and --end")

    backfiller = MLBOddsBackfiller(db=MLBDatabase())
    result = backfiller.backfill(start, end, max_credits=args.max_credits)
    print(
        f"DONE days={result['days_captured']} rows={result['rows_stored']} "
        f"spent={result['credits_spent']} remaining={result['credits_remaining']}"
    )


if __name__ == "__main__":
    main()
