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
    def _bf(self, remaining=1000):
        bf = MLBOddsBackfiller(MLBOddsBackfillConfig(api_key="k", credit_floor=50))
        bf.db = MagicMock()
        bf.db.fetch_dataframe.return_value = pd.DataFrame({"d": []})
        return bf

    def test_resumable_skips_captured_days(self):
        bf = self._bf()
        bf.db.fetch_dataframe.return_value = pd.DataFrame({"d": [date(2026, 7, 1)]})
        with patch.object(bf, "fetch_snapshot", return_value=[]) as fetch:
            bf.backfill(date(2026, 7, 1), date(2026, 7, 2))
            fetch.assert_called_once()  # only Jul 2; Jul 1 skipped

    def test_run_budget_stops(self):
        bf = self._bf()
        with patch.object(bf, "fetch_snapshot", return_value=[]):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 10), max_credits=45)
            assert result["days_captured"] == 2  # 40 spent; 3rd would exceed 45
            assert result["credits_spent"] == 40

    def test_credit_floor_stops(self):
        bf = self._bf()

        def fetch(day):
            bf.credits_remaining = 60  # next call would land below floor 50
            return []

        with patch.object(bf, "fetch_snapshot", side_effect=fetch):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 10))
            # first call runs (remaining unknown), second sees 60-20 < 50 → stop
            assert result["days_captured"] == 1

    def test_auth_rejection_stops_run(self):
        import httpx

        bf = self._bf()
        resp = httpx.Response(401, request=httpx.Request("GET", "http://x"))
        err = httpx.HTTPStatusError("401", request=resp.request, response=resp)
        with patch.object(bf, "fetch_snapshot", side_effect=err):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 10))
            assert result["days_captured"] == 0

    def test_transient_failure_skips_day_and_continues(self):
        import httpx

        bf = self._bf()
        resp = httpx.Response(500, request=httpx.Request("GET", "http://x"))
        err = httpx.HTTPStatusError("500", request=resp.request, response=resp)
        calls = iter([err, []])

        def fetch(day):
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item

        with patch.object(bf, "fetch_snapshot", side_effect=fetch):
            result = bf.backfill(date(2026, 7, 1), date(2026, 7, 2))
            assert result["days_captured"] == 1  # day 1 failed, day 2 captured
