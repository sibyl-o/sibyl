"""MLB historical odds capture — The Odds API daily opening snapshots.

Capture-and-store ONLY (ADR-025 backlog): the MLB market features stay
unwired until they earn inclusion as a gated iteration candidate; this
module builds the substrate the NFL campaign proved valuable (#1248:
OPENING lines are the serve-parity signal — one 10:30 UTC snapshot per day
captures every game of the slate before anything has started).

Design choices (mirror the lessons, not the code, of the NFL ingester):
- LOSSLESS storage into ``mlb_odds_history``: The Odds API's full team
  names and event ids are stored verbatim with a NULLABLE ``game_id`` —
  resolution against ``mlb_games`` abbreviations happens at feature-wiring
  time, never at capture time (a bad mapping must not lose paid data).
- Historical calls bill 10 credits x markets x regions and return ALL
  events at the snapshot instant; h2h+totals at one region = 20 credits
  per day-snapshot.
- Resumable: days already present in the table are skipped, so a crashed
  or budget-stopped run re-invokes cleanly.
- Budget-aware: stops when the API's live ``x-requests-remaining`` header
  would drop below the floor — the header is the truth, not local math.
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx

logger = logging.getLogger(__name__)

ODDS_API_BASE = "https://api.the-odds-api.com/v4"
SPORT = "baseball_mlb"
DEFAULT_MARKETS = ("h2h", "totals")
DEFAULT_REGION = "us"
# 10:30 UTC = 06:30 ET — after overnight line posting, before any first pitch.
SNAPSHOT_HOUR_UTC = 10
SNAPSHOT_MINUTE_UTC = 30

_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS mlb_odds_history (
  captured_at   TIMESTAMPTZ NOT NULL,
  event_id      TEXT NOT NULL,
  commence_time TIMESTAMPTZ,
  home_team     TEXT NOT NULL,
  away_team     TEXT NOT NULL,
  bookmaker     TEXT NOT NULL,
  market_type   TEXT NOT NULL,
  home_ml       DOUBLE PRECISION,
  away_ml       DOUBLE PRECISION,
  over_under    DOUBLE PRECISION,
  over_price    DOUBLE PRECISION,
  under_price   DOUBLE PRECISION,
  last_update   TIMESTAMPTZ,
  snapshot_label TEXT NOT NULL DEFAULT '1030z',
  game_id       TEXT,
  PRIMARY KEY (captured_at, event_id, bookmaker, market_type)
);
CREATE INDEX IF NOT EXISTS idx_mlb_odds_commence ON mlb_odds_history(commence_time);
-- Completion ledger: a day is DONE only when its full fetch+store committed.
-- (Presence of odds rows is NOT a completion signal — a crash mid-store
-- would otherwise leave a partial day marked done forever.)
CREATE TABLE IF NOT EXISTS mlb_odds_backfill_days (
  day          DATE PRIMARY KEY,
  captured_at  TIMESTAMPTZ NOT NULL,
  events       INTEGER NOT NULL,
  rows_stored  INTEGER NOT NULL
);
"""


@dataclass
class MLBOddsBackfillConfig:
    api_key: str = ""
    markets: tuple[str, ...] = DEFAULT_MARKETS
    region: str = DEFAULT_REGION
    credit_floor: int = 50  # never spend below this remaining balance
    timeout: float = 30.0

    @classmethod
    def from_env(cls) -> MLBOddsBackfillConfig:
        return cls(api_key=os.getenv("ODDS_API_KEY", ""))

    @property
    def cost_per_snapshot(self) -> int:
        # Historical: 10 credits x markets x regions per call.
        return 10 * len(self.markets) * len(self.region.split(","))


class MLBOddsBackfiller:
    """Daily-opening-snapshot historical backfill for MLB."""

    def __init__(self, config: MLBOddsBackfillConfig | None = None, db: Any = None) -> None:
        self.config = config or MLBOddsBackfillConfig.from_env()
        self.db = db
        self.credits_remaining: int | None = None

    def ensure_table(self) -> None:
        if self.db is not None:
            self.db.execute(_TABLE_DDL)

    def days_already_captured(self) -> set[date]:
        """Completed days per the LEDGER (not odds-row presence — a crash
        mid-store must not mask a partial day as done). fetch_dataframe is
        MLBDatabase's query method — never assume fetch_all/fetch_one exist
        (the routing_health phantom-method bug, ADR-025)."""
        if self.db is None:
            return set()
        df = self.db.fetch_dataframe("SELECT day FROM mlb_odds_backfill_days")
        if df is None or len(df) == 0:
            return set()
        return {d if isinstance(d, date) else d.date() for d in df["day"]}

    def scheduled_game_days(self, start: date, end: date) -> set[date] | None:
        """Days with at least one scheduled game per mlb_games — the API
        bills the FULL snapshot cost for EMPTY days (All-Star break, dark
        days), so never call it when the schedule says no games. Returns
        None when the schedule is unavailable (fail-open: better to bill
        than to silently skip real days)."""
        if self.db is None:
            return None
        try:
            df = self.db.fetch_dataframe(
                "SELECT DISTINCT game_date FROM mlb_games WHERE game_date BETWEEN %s AND %s",
                (start, end),
            )
        except Exception:  # noqa: BLE001 — SAFETY: fail-open to capture
            logger.warning("schedule query failed — capturing all days", exc_info=True)
            return None
        if df is None or len(df) == 0:
            return None
        return {d if isinstance(d, date) else d.date() for d in df["game_date"]}

    def snapshot_ts(self, day: date) -> str:
        return datetime(
            day.year, day.month, day.day, SNAPSHOT_HOUR_UTC, SNAPSHOT_MINUTE_UTC, tzinfo=UTC
        ).strftime("%Y-%m-%dT%H:%M:%SZ")

    def fetch_snapshot(self, day: date) -> list[dict[str, Any]]:
        """One historical call: all MLB events at the day's opening instant."""
        if not self.config.api_key:
            raise ValueError("ODDS_API_KEY is required")
        url = f"{ODDS_API_BASE}/historical/sports/{SPORT}/odds"
        params = {
            "apiKey": self.config.api_key,
            "regions": self.config.region,
            "markets": ",".join(self.config.markets),
            "oddsFormat": "american",
            "date": self.snapshot_ts(day),
        }
        resp = httpx.get(url, params=params, timeout=self.config.timeout)
        remaining = resp.headers.get("x-requests-remaining")
        if remaining is not None:
            try:
                self.credits_remaining = int(float(remaining))
            except (TypeError, ValueError):
                logger.warning("malformed x-requests-remaining header: %r", remaining)
        resp.raise_for_status()
        payload = resp.json()
        data = payload.get("data", [])
        return data if isinstance(data, list) else []

    def preflight_credits(self) -> None:
        """Initialize credits_remaining from the FREE /v4/sports endpoint so
        the floor guard protects call #1 too (otherwise the first paid call
        runs unguarded)."""
        try:
            resp = httpx.get(
                f"{ODDS_API_BASE}/sports/",
                params={"apiKey": self.config.api_key},
                timeout=self.config.timeout,
            )
            remaining = resp.headers.get("x-requests-remaining")
            if remaining is not None:
                self.credits_remaining = int(float(remaining))
        except Exception:  # noqa: BLE001 — SAFETY: preflight is best-effort
            logger.warning("credit preflight failed — first call runs unguarded")

    def parse_rows(self, events: list[dict[str, Any]], captured_at: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for ev in events:
            home, away = ev.get("home_team"), ev.get("away_team")
            if not home or not away or not ev.get("id"):
                continue
            for bm in ev.get("bookmakers", []):
                for market in bm.get("markets", []):
                    row: dict[str, Any] = {
                        "captured_at": captured_at,
                        "event_id": ev["id"],
                        "commence_time": ev.get("commence_time"),
                        "home_team": home,
                        "away_team": away,
                        "bookmaker": bm.get("key", "unknown"),
                        "market_type": market.get("key", "unknown"),
                        "home_ml": None,
                        "away_ml": None,
                        "over_under": None,
                        "over_price": None,
                        "under_price": None,
                        "last_update": market.get("last_update"),
                        "snapshot_label": "1030z",
                        "game_id": None,
                    }
                    for outcome in market.get("outcomes", []):
                        name, price = outcome.get("name"), outcome.get("price")
                        point = outcome.get("point")
                        if market.get("key") == "h2h":
                            if name == home:
                                row["home_ml"] = price
                            elif name == away:
                                row["away_ml"] = price
                        elif market.get("key") == "totals":
                            row["over_under"] = point
                            if name == "Over":
                                row["over_price"] = price
                            elif name == "Under":
                                row["under_price"] = price
                    rows.append(row)
        return rows

    def store_rows(self, rows: list[dict[str, Any]]) -> int:
        if self.db is None or not rows:
            return 0
        query = """
            INSERT INTO mlb_odds_history (
                captured_at, event_id, commence_time, home_team, away_team,
                bookmaker, market_type, home_ml, away_ml,
                over_under, over_price, under_price, last_update,
                snapshot_label, game_id
            ) VALUES (
                %(captured_at)s, %(event_id)s, %(commence_time)s,
                %(home_team)s, %(away_team)s, %(bookmaker)s, %(market_type)s,
                %(home_ml)s, %(away_ml)s, %(over_under)s, %(over_price)s,
                %(under_price)s, %(last_update)s, %(snapshot_label)s,
                %(game_id)s
            )
            ON CONFLICT (captured_at, event_id, bookmaker, market_type)
            DO NOTHING
        """
        # One transaction per day: a crash mid-day must not strand a
        # partial capture behind the completion ledger.
        self.db.execute_many_dicts(query, rows)
        return len(rows)

    def mark_day_done(self, day: date, captured_at: str, events: int, rows: int) -> None:
        if self.db is None:
            return
        self.db.execute(
            """INSERT INTO mlb_odds_backfill_days (day, captured_at, events, rows_stored)
               VALUES (%s, %s, %s, %s) ON CONFLICT (day) DO NOTHING""",
            (day, captured_at, events, rows),
        )

    def backfill(self, start: date, end: date, max_credits: int | None = None) -> dict[str, int]:
        """Capture one 10:30Z snapshot per SCHEDULED game day in [start, end].

        Ordering oldest-first; ledger-resumable; never calls the API for a
        day the mlb_games schedule says is empty (the API bills full price
        for empty snapshots — All-Star break alone would waste ~80 credits).

        Stop conditions: 401/403 (dead key) ends the RUN; 429 retries the
        SAME day (bounded, honoring Retry-After); 5xx/timeouts retry once
        then end the RUN (a systematic outage must not skip-storm through
        the remaining range); 404/422 skips the day (bad snapshot request).
        """
        self.ensure_table()
        self.preflight_credits()
        done = self.days_already_captured()
        game_days = self.scheduled_game_days(start, end)
        cost = self.config.cost_per_snapshot
        spent = 0
        days_captured = 0
        days_skipped_dark = 0
        rows_stored = 0
        stop_reason = "range_complete"
        day = start
        while day <= end:
            if day in done:
                day += timedelta(days=1)
                continue
            if game_days is not None and day not in game_days:
                days_skipped_dark += 1
                day += timedelta(days=1)
                continue
            if max_credits is not None and spent + cost > max_credits:
                stop_reason = "run_budget"
                break
            if self.credits_remaining is not None and (
                self.credits_remaining - cost < self.config.credit_floor
            ):
                stop_reason = "credit_floor"
                break

            events: list[dict[str, Any]] | None = None
            attempts = 0
            while attempts < 3:
                attempts += 1
                try:
                    events = self.fetch_snapshot(day)
                    break
                except httpx.HTTPStatusError as exc:
                    code = exc.response.status_code
                    if code in (401, 403):
                        logger.error("key rejected (%d) — stopping run", code)
                        stop_reason = "auth"
                        break
                    if code == 429:
                        retry_after = float(exc.response.headers.get("retry-after", 5))
                        logger.warning("rate limited — sleeping %.0fs", retry_after)
                        time.sleep(min(retry_after, 60.0))
                        continue
                    if code in (404, 422):
                        logger.warning("snapshot %s rejected (%d) — skipping day", day, code)
                        stop_reason = "skip_day"
                        break
                    # 5xx: one retry, then end the run (no skip-storm).
                    if attempts >= 2:
                        logger.error("server error (%d) persists — stopping run", code)
                        stop_reason = "server_error"
                        break
                    time.sleep(5.0)
                except httpx.HTTPError as exc:
                    if attempts >= 2:
                        logger.error("transport error persists (%s) — stopping run", exc)
                        stop_reason = "transport_error"
                        break
                    time.sleep(5.0)

            if stop_reason in ("auth", "server_error", "transport_error"):
                break
            if events is None:
                if stop_reason == "skip_day":
                    stop_reason = "range_complete"
                    day += timedelta(days=1)
                    continue
                stop_reason = "retry_exhausted"
                break

            captured_at = self.snapshot_ts(day)
            n_rows = self.store_rows(self.parse_rows(events, captured_at))
            self.mark_day_done(day, captured_at, len(events), n_rows)
            rows_stored += n_rows
            spent += cost
            days_captured += 1
            if not events:
                logger.warning("scheduled day %s returned ZERO events (billed %d)", day, cost)
            logger.info(
                "captured %s: %d events, %d rows (spent=%d, remaining=%s)",
                day,
                len(events),
                n_rows,
                spent,
                self.credits_remaining,
            )
            day += timedelta(days=1)
        return {
            "days_captured": days_captured,
            "days_skipped_dark": days_skipped_dark,
            "rows_stored": rows_stored,
            "credits_spent": spent,
            "credits_remaining": self.credits_remaining
            if self.credits_remaining is not None
            else -1,
            "stop_reason": stop_reason,  # type: ignore[dict-item]
        }
