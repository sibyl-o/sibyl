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

Three outcomes, never two (``SnapshotResult``): a snapshot the venue SERVED
with zero events is a terminal answer and is remembered so it is not re-billed
weekly forever; a snapshot that FAILED (auth, 5xx, transport, exhausted 429s)
stays retryable and makes the run exit non-zero via ``BackfillFailed``, so the
unit's ``OnFailure=`` actually fires.

Coverage is per-LABEL: a game missing only its ``opening`` row is still
offered the kickoff−7d snapshot, even though its ``closing`` row landed. The
old predicate treated the two as one unit, which made the row
``market_features.py`` actually reads unreachable for any game whose closing
snapshot arrived first.

Usage:
    # Backfill everything missing (every season in `games` from 2020 up —
    # DERIVED from the schedule, so the current season is never excluded)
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
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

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
DEFAULT_REGIONS = ["us"]
# DERIVED, never hardcoded: the billing rule is 10 credits x markets x regions,
# so the constant has to move when DEFAULT_MARKETS does. It did not, and the
# run log understated its own cost by exactly 2x — measured live 2026-09-08,
# 3,815 -> 3,895 credits used across 5 calls (20/call, not the logged 10).
CREDITS_PER_CALL = 10 * len(DEFAULT_MARKETS) * len(DEFAULT_REGIONS)

# A FLOOR, not a moving target: the earliest season this backfill has ever been
# pointed at. It does not rot, because it does not track the calendar.
EARLIEST_BACKFILL_SEASON = 2020


def resolve_seasons(db: NFLDatabase, seasons: list[int] | None) -> list[int]:
    """The seasons this run will target — DERIVED from the schedule, not typed.

    ``None`` means "every season the schedule knows about, from
    ``EARLIEST_BACKFILL_SEASON`` up". The default used to be the literal list
    ``[2020..2025]``, so a bare invocation could not touch season 2026 — the
    season the weekly timer exists to serve — and every September would need a
    human to notice and edit it.

    Asking ``games`` rather than the clock is what makes this rot-proof, and it
    needs no fourth copy of the NFL season-year rule (Sep-Dec = this calendar
    year, Jan-Feb = the previous one). That rule answers "which season does
    this GAME DATE belong to"; it is the wrong instrument for "which seasons
    have work", where the schedule itself is the authority and already carries
    the answer as a column.
    """
    if seasons is not None:
        return sorted(set(seasons))
    df = db.fetch_dataframe(
        "SELECT DISTINCT season FROM games WHERE season >= %s ORDER BY season",
        (EARLIEST_BACKFILL_SEASON,),
    )
    return [int(row["season"]) for _, row in df.iterrows()]


class BackfillFailed(RuntimeError):
    """At least one snapshot was requested and did not come back.

    Raised at the END of a run (after progress and the coverage report are
    durable) so a partial outage still keeps whatever it managed to fetch,
    while the process still exits non-zero. Before this existed every failure
    class — expired key, 5xx, network, exhausted 429 — was flattened into an
    empty event list, so the weekly unit went green while writing nothing:
    the same silent success this whole timer exists to end.
    """


SnapshotOutcome = Literal["ok", "unavailable", "failed"]


@dataclass(frozen=True)
class SnapshotResult:
    """What one historical call actually did — three outcomes, not two.

    ``ok``           HTTP 200. ``events`` may legitimately be EMPTY: that is
                     the venue's answer, not a fault, and history does not
                     change, so it is terminal (see ``load_empty_snapshots``).
    ``unavailable``  HTTP 422, the endpoint's "I cannot serve that date".
                     Deliberately neither fatal nor terminal — the request
                     instant is hardcoded to 12:00Z while the timer fires at
                     11:00Z, so a same-day 422 can become servable next week;
                     recording it as terminal would lose that snapshot for
                     good, and paging on it would page forever.
    ``failed``       Auth, exhausted 429s, other HTTP status, transport. The
                     call did not happen. Never terminal, always retryable,
                     and the run exits non-zero.
    """

    outcome: SnapshotOutcome
    events: list[dict]
    reason: str = ""

    @property
    def failed(self) -> bool:
        return self.outcome == "failed"

    @property
    def served_nothing(self) -> bool:
        """A 200 that carried zero events — the only terminal empty."""
        return self.outcome == "ok" and not self.events


@dataclass(frozen=True)
class StoreResult:
    """Rows written vs rows that raised. A write failure is NOT a store."""

    stored: int
    failed: int


def get_missing_snapshot_dates(
    db: NFLDatabase,
    seasons: list[int],
) -> list[tuple[str, str]]:
    """Find (snapshot_date, label) pairs we need to fetch.

    Returns a deduplicated list of (date_str, 'opening'|'closing') tuples for
    games missing THAT label — not for games missing both.

    Coverage is per-label because the labels are separately consumed and
    separately produced. ``features/market_features.py`` filters on
    ``market_type = 'opening'`` alone, so the opening row is the one this whole
    producer exists for; but the two labels come from two different snapshot
    dates (kickoff−7d and kickoff−1d) and therefore two different API calls,
    either of which can fail on its own.

    The predicate used to be "the game has NO row in ('opening','closing')",
    which made the two labels one indivisible unit: the moment EITHER landed,
    the game left the missing set and NEITHER date was ever offered again. A
    game holding only a closing row could never have its opening line fetched
    — precisely the row the consumer reads. It also quietly defeated the
    retry semantics: a run where the opening fetch failed and the closing one
    succeeded dropped the game from the missing set, so the failure stayed
    retryable in principle and became unreachable in practice.

    Per-label coverage cannot cost more calls than the coarse version in the
    common case: a game missing BOTH labels contributes the same two dates it
    always did, and the UNION still dedupes across games. The only dates it
    adds are the per-label gaps that were previously unrequestable.
    """
    query = """
        WITH scheduled AS (
            SELECT g.game_id, g.kickoff::date as gameday
            FROM games g
            WHERE g.season = ANY(%s)
              AND g.kickoff IS NOT NULL
        ),
        covered AS (
            SELECT DISTINCT game_id, market_type
            FROM odds_history
            WHERE market_type IN ('opening', 'closing')
        )
        SELECT DISTINCT
            (s.gameday - 7)::text as snapshot_date,
            'opening' as label
        FROM scheduled s
        LEFT JOIN covered c
               ON c.game_id = s.game_id AND c.market_type = 'opening'
        WHERE c.game_id IS NULL
        UNION
        SELECT DISTINCT
            (s.gameday - 1)::text as snapshot_date,
            'closing' as label
        FROM scheduled s
        LEFT JOIN covered c
               ON c.game_id = s.game_id AND c.market_type = 'closing'
        WHERE c.game_id IS NULL
        ORDER BY snapshot_date, label
    """
    df = db.fetch_dataframe(query, (seasons,))
    return [(row["snapshot_date"], row["label"]) for _, row in df.iterrows()]


def _read_progress() -> dict[str, Any]:
    """Raw progress document, or {} when absent/unreadable."""
    if not PROGRESS_FILE.exists():
        return {}
    try:
        data = json.loads(PROGRESS_FILE.read_text())
    except (OSError, ValueError):
        logger.warning("Progress file %s unreadable — starting clean", PROGRESS_FILE)
        return {}
    return data if isinstance(data, dict) else {}


def load_progress() -> set[str]:
    """Snapshot keys an INTERRUPTED run already fetched (resumption only).

    Cleared once a run completes — it answers "where was I?", nothing more.
    """
    return set(_read_progress().get("completed", []))


def load_empty_snapshots() -> set[str]:
    """Snapshot keys the venue SERVED with zero events — a terminal answer.

    The idempotency guard everywhere else is row presence
    (``get_missing_snapshot_dates``), which a zero-event snapshot can never
    satisfy: the date stays "missing" and gets re-billed at CREDITS_PER_CALL
    every single week, forever, to learn the same nothing. Historical
    snapshots are immutable, so one successful empty answer is final.

    Deliberately narrow. Only an HTTP 200 with an empty event list lands here
    — never a failed fetch (that must stay retryable, or this becomes the
    silent-success bug again), never a 422 (see ``SnapshotResult``), and never
    "events arrived but none resolved to a game_id", which is a mapping gap
    in ``resolve_game_id``, not an answer from the venue.

    (The MLB sibling solves the same problem with a PG ledger table,
    ``mlb_odds_backfill_days``; here the run's own progress file is already
    the state store, so it needs no migration to carry one more key.)
    """
    return set(_read_progress().get("empty", []))


def save_progress(completed: set[str], empty: set[str] | None = None) -> None:
    """Persist run state.

    ``empty=None`` preserves whatever terminal record is already on disk, so
    a caller that only knows about resumption cannot erase it.
    """
    if empty is None:
        empty = load_empty_snapshots()
    PROGRESS_FILE.write_text(json.dumps({"completed": sorted(completed), "empty": sorted(empty)}))


def clear_completed_progress(empty: set[str]) -> None:
    """End-of-run cleanup: drop the resumption half, KEEP the terminal half.

    The old code unlinked the whole file on success, which is precisely what
    made a zero-event date non-convergent — the only record that it had been
    answered died with the run that answered it.
    """
    if empty:
        save_progress(set(), empty)
    elif PROGRESS_FILE.exists():
        PROGRESS_FILE.unlink()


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


def store_odds_rows(db: NFLDatabase, rows: list[dict]) -> StoreResult:
    """Upsert odds rows into odds_history.

    Returns stored AND failed counts. A row that raised is not a row that
    landed: it used to be logged at DEBUG (invisible under the unit's default
    level) and silently omitted from the count, so a run that stored nothing
    at all still reported success.
    """
    if not rows:
        return StoreResult(0, 0)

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
    failed = 0
    for row in rows:
        try:
            db.execute(query, row)
            stored += 1
        except Exception:
            failed += 1
            # NFLDatabase.execute takes a fresh connection and commits per
            # call, so one bad row cannot poison the rest — keep going, but
            # loudly, and let the caller fail the run.
            logger.error(
                "Failed to store %s row for game %s (%s) — NOT counted as stored",
                row.get("market_type"),
                row.get("game_id"),
                row.get("bookmaker"),
                exc_info=True,
            )
    return StoreResult(stored, failed)


async def fetch_snapshot(
    client: httpx.AsyncClient,
    api_key: str,
    snapshot_date: str,
    *,
    _retry_count: int = 0,
    _max_retries: int = 3,
) -> SnapshotResult:
    """Fetch historical odds for a single date.

    Returns a ``SnapshotResult``, not a bare list: "the venue served this
    date and had nothing" and "the call did not happen" are different facts,
    and collapsing them into ``[]`` is what let an expired ODDS_API_KEY
    produce a green weekly run that wrote nothing.
    """
    url = f"{ODDS_API_BASE}/historical/sports/{SPORT}/odds"
    params = {
        "apiKey": api_key,
        "regions": ",".join(DEFAULT_REGIONS),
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
            return SnapshotResult("unavailable", [], "http_422")

        if response.status_code == 401:
            logger.error(
                "  Auth error (401) — check API plan supports historical. Remaining: %s",
                remaining,
            )
            return SnapshotResult("failed", [], "auth")

        if response.status_code == 429:
            if _retry_count >= _max_retries:
                logger.error(
                    "  Rate limited (429) after %d retries for %s — giving up",
                    _max_retries,
                    snapshot_date,
                )
                return SnapshotResult("failed", [], "rate_limited")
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
        return SnapshotResult("ok", events)

    except httpx.HTTPStatusError as exc:
        logger.warning(
            "  HTTP %d for %s: %s",
            exc.response.status_code,
            snapshot_date,
            exc.response.text[:200],
        )
        return SnapshotResult("failed", [], f"http_{exc.response.status_code}")
    except httpx.RequestError as exc:
        logger.warning("  Request error for %s: %s", snapshot_date, exc)
        return SnapshotResult("failed", [], "network")


async def run_backfill(
    seasons: list[int] | None = None,
    dry_run: bool = False,
    resume: bool = False,
    max_snapshot_date: str | None = None,
) -> None:
    """Main backfill loop.

    ``seasons=None`` (the default) targets every season the schedule holds
    from ``EARLIEST_BACKFILL_SEASON`` up — see ``resolve_seasons``.

    ``max_snapshot_date`` (``YYYY-MM-DD``, default = today in UTC) is the
    newest snapshot date this run will ask the historical endpoint for.

    Raises ``BackfillFailed`` if any requested snapshot could not be fetched
    or stored, so an expired key or a prolonged outage exits non-zero instead
    of reporting a green run that wrote nothing.
    """
    api_key = os.environ.get("ODDS_API_KEY", "")
    if not api_key:
        logger.error("ODDS_API_KEY not set. Add it to .env or environment.")
        sys.exit(1)

    db = NFLDatabase(NFLDatabaseConfig.from_env())

    requested = seasons
    seasons = resolve_seasons(db, seasons)
    if not seasons:
        # An empty schedule is not full coverage. Claiming otherwise is the
        # same silent success this unit exists to end — get_missing_snapshot_
        # dates() would return nothing and the run would sign off green while
        # the real story is that sibyl-ingest-nfl has not populated `games`.
        # Loud, but not a page: a fresh dev database looks exactly like this.
        if requested is None:
            logger.warning(
                "No seasons >= %d in `games` — the schedule is EMPTY, not covered. "
                "Run the NFL schedule ingest first (sibyl-ingest-nfl.service).",
                EARLIEST_BACKFILL_SEASON,
            )
        else:
            logger.warning("No seasons requested (%r) — nothing to do.", requested)
        db.close()
        return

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

    # Drop dates the venue has already answered with zero events. Coverage
    # (`get_missing_snapshot_dates`) can never record such an answer — there
    # is no row to record it WITH — so without this the date is "missing"
    # again next Tuesday, and every Tuesday after that, at CREDITS_PER_CALL
    # a time. Loaded unconditionally, NOT gated on `resume`: it is a fact
    # about the venue's history, not about this run's interruption.
    empty_terminal = load_empty_snapshots()
    skipped_empty = 0
    if empty_terminal:
        before = len(needed)
        needed = [(d, lab) for d, lab in needed if f"{d}_{lab}" not in empty_terminal]
        skipped_empty = before - len(needed)
        if skipped_empty:
            logger.info(
                "Skipping %d snapshot date(s) already SERVED with zero events "
                "(terminal — delete %s to re-ask)",
                skipped_empty,
                PROGRESS_FILE,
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
        elif skipped_empty:
            # Also not "fully covered": the venue answered, and had nothing.
            logger.info(
                "Nothing left to fetch: all %d remaining snapshot date(s) already "
                "returned zero events",
                skipped_empty,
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
    credits_cost = api_calls * CREDITS_PER_CALL
    logger.info(
        "API calls needed: %d (≈%d credits at %d/call). Estimated time: %d min",
        api_calls,
        credits_cost,
        CREDITS_PER_CALL,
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
                by_season[yr] * CREDITS_PER_CALL,
            )

        db.close()
        return

    # Fetch and store
    total_rows = 0
    total_games_covered = 0
    failures: list[str] = []
    unavailable: list[str] = []
    write_failures = 0
    # Calls this run actually placed. NOT len(needed) — an auth abort leaves
    # the tail unattempted — and NOT len(completed), which under --resume also
    # holds keys an EARLIER run finished.
    calls_placed = 0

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

            result = await fetch_snapshot(client, api_key, snapshot_date)
            calls_placed += 1

            if result.failed:
                # NOT marked complete: a failed fetch stays retryable, both
                # within this run's --resume file and on next week's run.
                failures.append(f"{snapshot_date} ({label}): {result.reason}")
                if result.reason == "auth":
                    # Nothing in this run can fix a rejected key, and every
                    # further call is a doomed request against the same
                    # credentials. Stop; the exit code carries the alarm.
                    logger.error(
                        "Aborting run after auth failure — %d of %d snapshot(s) unattempted",
                        len(needed) - i,
                        len(needed),
                    )
                    break
                await asyncio.sleep(1.2)
                continue

            if result.outcome == "unavailable":
                # The endpoint refused the date (422). Retryable, not fatal —
                # see SnapshotResult.
                unavailable.append(f"{snapshot_date} ({label})")
                await asyncio.sleep(1.2)
                continue

            captured_at = datetime.fromisoformat(f"{snapshot_date}T12:00:00+00:00")

            batch_rows = 0
            batch_games = set()
            for event in result.events:
                rows = parse_event_odds(db, event, label, captured_at)
                store = store_odds_rows(db, rows)
                batch_rows += store.stored
                write_failures += store.failed
                if store.stored > 0:
                    batch_games.add(rows[0]["game_id"] if rows else None)

            total_rows += batch_rows
            total_games_covered += len(batch_games)

            if result.served_nothing:
                logger.warning(
                    "  %s (%s): served with ZERO events — recording terminal so the "
                    "weekly run stops re-billing %d credits for the same answer",
                    snapshot_date,
                    label,
                    CREDITS_PER_CALL,
                )
                empty_terminal.add(progress_key)

            # Save progress
            completed.add(progress_key)
            if i % 10 == 0:
                save_progress(completed, empty_terminal)

            # Rate limit: 1 request per second minimum
            await asyncio.sleep(1.2)

    # Final progress save
    save_progress(completed, empty_terminal)

    logger.info(
        "Backfill %s: %d rows stored, ~%d games covered across %d API call(s) "
        "of %d planned; %d failed",
        "complete" if not failures else "INCOMPLETE",
        total_rows,
        total_games_covered,
        calls_placed,
        len(needed),
        len(failures),
    )
    if unavailable:
        logger.warning(
            "%d snapshot date(s) unavailable (422) — retryable next run: %s",
            len(unavailable),
            ", ".join(unavailable[:10]),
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
    # Report on exactly the seasons THIS RUN processed. The window used to be
    # the literal `BETWEEN 2020 AND 2025`, so a 2026 run's "Final coverage"
    # block could not see the season it had just backfilled: it reported
    # success against a range that excluded the work. Binding `seasons` makes
    # the report an account of the run rather than a second hardcoded guess.
    total_df = db.fetch_dataframe(
        """
        SELECT season, COUNT(*) as total
        FROM games WHERE season = ANY(%s)
        GROUP BY 1 ORDER BY 1
    """,
        (seasons,),
    )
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

    # Clean up the RESUMPTION half of the progress file; the terminal record
    # of zero-event snapshots has to outlive the run that earned it.
    clear_completed_progress(empty_terminal)

    if failures or write_failures:
        raise BackfillFailed(
            f"{len(failures)} snapshot fetch failure(s), {write_failures} row write failure(s)"
            + (f" — {'; '.join(failures[:10])}" if failures else "")
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Backfill missing odds_history data from The Odds API"
    )
    parser.add_argument(
        "--seasons",
        type=int,
        nargs="+",
        default=None,
        help=(
            "Seasons to backfill (default: every season in `games` from "
            f"{EARLIEST_BACKFILL_SEASON} up — derived, so it cannot exclude "
            "the current season the way the old hardcoded 2020-2025 did)"
        ),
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

    try:
        asyncio.run(
            run_backfill(
                seasons=args.seasons,
                dry_run=args.dry_run,
                resume=args.resume,
            )
        )
    except BackfillFailed as exc:
        logger.error("Backfill FAILED: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
