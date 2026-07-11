"""Tests for the MLB historical odds backfill (capture-and-store only)."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pandas as pd

from sibyl.domains.mlb.ingestion.odds_backfill import (
    MLBOddsBackfillConfig,
    MLBOddsBackfiller,
)


def _event(home="New York Yankees", away="Boston Red Sox"):
    return {
        "id": "ev1",
        "commence_time": "2026-07-11T23:05:00Z",
        "home_team": home,
        "away_team": away,
        "bookmakers": [
            {
                "key": "draftkings",
                "markets": [
                    {
                        "key": "h2h",
                        "last_update": "2026-07-11T10:29:00Z",
                        "outcomes": [
                            {"name": home, "price": -145},
                            {"name": away, "price": +125},
                        ],
                    },
                    {
                        "key": "totals",
                        "last_update": "2026-07-11T10:29:00Z",
                        "outcomes": [
                            {"name": "Over", "price": -110, "point": 8.5},
                            {"name": "Under", "price": -110, "point": 8.5},
                        ],
                    },
                ],
            }
        ],
    }


class TestBilling:
    def test_cost_per_snapshot(self):
        # Historical = 10 x markets x regions (verified live on the NFL
        # backfill: 3 markets = 30, 2 = 20).
        assert MLBOddsBackfillConfig().cost_per_snapshot == 20
        assert MLBOddsBackfillConfig(markets=("h2h",)).cost_per_snapshot == 10

    def test_default_markets_exclude_spreads(self):
        # Moneyline is the traded signal; runline adds 10/day for little.
        assert MLBOddsBackfillConfig().markets == ("h2h", "totals")


class TestParsing:
    def test_parse_rows_lossless(self):
        bf = MLBOddsBackfiller(MLBOddsBackfillConfig(api_key="k"))
        rows = bf.parse_rows([_event()], "2026-07-11T10:30:00Z")
        assert len(rows) == 2  # one per market
        h2h = next(r for r in rows if r["market_type"] == "h2h")
        assert h2h["home_ml"] == -145 and h2h["away_ml"] == 125
        assert h2h["home_team"] == "New York Yankees"  # API name verbatim
        assert h2h["game_id"] is None  # resolution deferred to wiring time
        tot = next(r for r in rows if r["market_type"] == "totals")
        assert tot["over_under"] == 8.5
        assert tot["over_price"] == -110 and tot["under_price"] == -110

    def test_snapshot_ts_pregame_for_all_slates(self):
        bf = MLBOddsBackfiller(MLBOddsBackfillConfig(api_key="k"))
        # 10:30 UTC = 06:30 ET, before the earliest first pitch (~13:05 ET).
        assert bf.snapshot_ts(date(2026, 7, 11)) == "2026-07-11T10:30:00Z"


class TestBackfillLoop:
    @staticmethod
    def _db(done_days=(), game_days=None):
        """Mock MLBDatabase: dispatch fetch_dataframe by query text."""
        db = MagicMock()

        def fetch_dataframe(query, params=None):
            if "mlb_odds_backfill_days" in query:
                return pd.DataFrame({"day": list(done_days)})
            if "mlb_games" in query:
                if game_days is None:
                    return pd.DataFrame({"game_date": []})  # None-path via empty
                return pd.DataFrame({"game_date": list(game_days)})
            return pd.DataFrame()

        db.fetch_dataframe.side_effect = fetch_dataframe
        return db

    def _bf(self, done_days=(), game_days=None):
        bf = MLBOddsBackfiller(MLBOddsBackfillConfig(api_key="k", credit_floor=50))
        bf.db = self._db(done_days, game_days)
        return bf

    def test_resumable_skips_ledgered_days(self):
        days = [date(2026, 7, 1), date(2026, 7, 2)]
        bf = self._bf(done_days=[date(2026, 7, 1)], game_days=days)
        with (
            patch.object(bf, "preflight_credits"),
            patch.object(bf, "fetch_snapshot", return_value=[]) as fetch,
        ):
            bf.backfill(date(2026, 7, 1), date(2026, 7, 2))
            fetch.assert_called_once()  # only Jul 2; Jul 1 in the ledger

    def test_dark_days_never_billed(self):
        # Panel round: the API bills FULL price for empty snapshots — the
        # All-Star break alone would waste ~80 credits without this filter.
        game_days = [date(2026, 7, 1), date(2026, 7, 4)]
        bf = self._bf(game_days=game_days)
        with (
            patch.object(bf, "preflight_credits"),
            patch.object(bf, "fetch_snapshot", return_value=[]) as fetch,
        ):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 4))
            assert fetch.call_count == 2  # Jul 2-3 dark, skipped pre-HTTP
            assert result["days_skipped_dark"] == 2

    def test_completed_day_lands_in_ledger(self):
        days = [date(2026, 7, 1)]
        bf = self._bf(game_days=days)
        with (
            patch.object(bf, "preflight_credits"),
            patch.object(bf, "fetch_snapshot", return_value=[_event()]),
        ):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 1))
            assert result["days_captured"] == 1
            # DDL mentions the ledger table too — count only INSERTs.
            ledger_calls = [
                c
                for c in bf.db.execute.call_args_list
                if "INSERT INTO mlb_odds_backfill_days" in str(c.args[0])
            ]
            assert len(ledger_calls) == 1

    def test_run_budget_stops(self):
        days = [date(2026, 7, d) for d in range(1, 11)]
        bf = self._bf(game_days=days)
        with (
            patch.object(bf, "preflight_credits"),
            patch.object(bf, "fetch_snapshot", return_value=[]),
        ):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 10), max_credits=45)
            assert result["days_captured"] == 2  # 40 spent; 3rd would exceed 45
            assert result["stop_reason"] == "run_budget"

    def test_credit_floor_stops(self):
        days = [date(2026, 7, d) for d in range(1, 11)]
        bf = self._bf(game_days=days)

        def fetch(day):
            bf.credits_remaining = 60  # next call would land below floor 50
            return []

        with (
            patch.object(bf, "preflight_credits"),
            patch.object(bf, "fetch_snapshot", side_effect=fetch),
        ):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 10))
            assert result["days_captured"] == 1
            assert result["stop_reason"] == "credit_floor"

    @staticmethod
    def _http_error(code):
        import httpx

        resp = httpx.Response(code, request=httpx.Request("GET", "http://x"))
        return httpx.HTTPStatusError(str(code), request=resp.request, response=resp)

    def test_auth_rejection_stops_run(self):
        days = [date(2026, 7, d) for d in range(1, 11)]
        bf = self._bf(game_days=days)
        with (
            patch.object(bf, "preflight_credits"),
            patch.object(bf, "fetch_snapshot", side_effect=self._http_error(401)),
        ):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 10))
            assert result["days_captured"] == 0
            assert result["stop_reason"] == "auth"

    def test_server_error_stops_run_not_skip_storm(self):
        # Panel round (Gemini CRITICAL): a systematic 5xx outage must END
        # the run — skip-and-continue would blast through the whole range.
        days = [date(2026, 7, d) for d in range(1, 11)]
        bf = self._bf(game_days=days)
        with (
            patch.object(bf, "preflight_credits"),
            patch.object(bf, "fetch_snapshot", side_effect=self._http_error(500)),
            patch("sibyl.domains.mlb.ingestion.odds_backfill.time.sleep"),
        ):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 10))
            assert result["days_captured"] == 0
            assert result["stop_reason"] == "server_error"

    def test_422_skips_single_day_and_continues(self):
        days = [date(2026, 7, 1), date(2026, 7, 2)]
        bf = self._bf(game_days=days)
        calls = iter([self._http_error(422), []])

        def fetch(day):
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item

        with (
            patch.object(bf, "preflight_credits"),
            patch.object(bf, "fetch_snapshot", side_effect=fetch),
        ):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 2))
            assert result["days_captured"] == 1  # day 1 rejected, day 2 captured

    def test_rate_limit_retries_same_day(self):
        days = [date(2026, 7, 1)]
        bf = self._bf(game_days=days)
        calls = iter([self._http_error(429), []])

        def fetch(day):
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item

        with (
            patch.object(bf, "preflight_credits"),
            patch.object(bf, "fetch_snapshot", side_effect=fetch),
            patch("sibyl.domains.mlb.ingestion.odds_backfill.time.sleep"),
        ):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 1))
            assert result["days_captured"] == 1  # same day succeeded on retry
