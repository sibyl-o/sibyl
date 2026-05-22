"""Tests for FMPValueFetcher.compute_signals — focused on the field
migration discovered during the 2026-05-21 gmk deploy.

Three feature names are load-bearing for the equities trainer's value
pipeline AND for the festina fundamentals producer; field-level
regressions here have downstream model-accuracy impact rather than
just artifact-level coverage gaps.
"""

from __future__ import annotations

import math

from sibyl.domains.equities.data.fmp_value_fetcher import FMPValueFetcher


def _fmp_payload(
    *,
    ratios_ttm: dict | None = None,
    metrics_ttm: dict | None = None,
) -> dict:
    """Build a minimal FMP fetch() payload — all other endpoints empty."""
    return {
        "dcf": {},
        "enterprise_values": [],
        "dividends": [],
        "ratios_ttm": ratios_ttm or {},
        "metrics_ttm": metrics_ttm or {},
        "owner_earnings": [],
        "ratings": {},
    }


class TestFieldMigration:
    """FMP relocated FCF yield + ROE + ROA from /ratios-ttm to /key-metrics-ttm
    sometime before 2026-05. The fetcher must read each from whichever
    endpoint has the value, defending against silent NaN-replacement of
    downstream model features.

    Live FMP behavior on 2026-05-21 for AAPL:
      ratios_ttm.returnOnEquityTTM        → None
      ratios_ttm.freeCashFlowYieldTTM     → None
      metrics_ttm.returnOnEquityTTM       → 1.4669
      metrics_ttm.freeCashFlowYieldTTM    → 0.02887
    """

    def test_roe_falls_back_to_metrics_ttm(self):
        data = _fmp_payload(
            ratios_ttm={"returnOnEquityTTM": None},
            metrics_ttm={"returnOnEquityTTM": 1.47},
        )
        feats = FMPValueFetcher.compute_signals(data)
        assert feats["fmp_roe_ttm"] == 1.47

    def test_roa_falls_back_to_metrics_ttm(self):
        data = _fmp_payload(
            ratios_ttm={"returnOnAssetsTTM": None},
            metrics_ttm={"returnOnAssetsTTM": 0.33},
        )
        feats = FMPValueFetcher.compute_signals(data)
        assert feats["fmp_roa_ttm"] == 0.33

    def test_fcf_yield_falls_back_to_metrics_ttm(self):
        data = _fmp_payload(
            ratios_ttm={
                "freeCashFlowYieldTTM": None,
                # The pre-fix fetcher fell back to per-share dollar amount
                # which is a different semantic (300x scale error for AAPL).
                # Producing 8.78 here would be a regression.
                "freeCashFlowPerShareTTM": 8.78,
            },
            metrics_ttm={"freeCashFlowYieldTTM": 0.029},
        )
        feats = FMPValueFetcher.compute_signals(data)
        # Must be the yield (~3%), not the per-share dollar amount.
        assert feats["fmp_fcf_yield_ttm"] == 0.029

    def test_ratios_ttm_still_wins_when_present(self):
        # Old data should keep working: if FMP ever restores the ratios-ttm
        # fields for a ticker (or some thinly-covered names retain the
        # old schema), the primary lookup wins over the metrics fallback.
        data = _fmp_payload(
            ratios_ttm={"returnOnEquityTTM": 0.18},
            metrics_ttm={"returnOnEquityTTM": 999.0},  # ignored
        )
        feats = FMPValueFetcher.compute_signals(data)
        assert feats["fmp_roe_ttm"] == 0.18

    def test_no_fallback_to_per_share_anymore(self):
        # Even if FMP someday drops both endpoints' yield fields, we
        # must NOT silently substitute the per-share amount — that's
        # the 2026-05 bug. NaN is the correct answer.
        data = _fmp_payload(
            ratios_ttm={
                "freeCashFlowYieldTTM": None,
                "freeCashFlowPerShareTTM": 8.78,
            },
            metrics_ttm={"freeCashFlowYieldTTM": None},
        )
        feats = FMPValueFetcher.compute_signals(data)
        assert math.isnan(feats["fmp_fcf_yield_ttm"]), (
            "Don't fall back to per-share — wrong semantic, 300x scale error"
        )

    def test_all_missing_returns_nan(self):
        # Total absence (some thinly-covered tickers): NaN is correct.
        data = _fmp_payload(ratios_ttm={}, metrics_ttm={})
        feats = FMPValueFetcher.compute_signals(data)
        assert math.isnan(feats["fmp_roe_ttm"])
        assert math.isnan(feats["fmp_roa_ttm"])
        assert math.isnan(feats["fmp_fcf_yield_ttm"])


# ------------------------------------------------------------------ #
#  fetch_historical_annual (PIT backfill for training, task #70)     #
# ------------------------------------------------------------------ #


class TestHistoricalAnnual:
    """Catches the 2026-05-21 retrain finding: #326's wire-up worked
    correctly but feature_health still showed 100% NaN because the
    fmp_value parquet only had today's snapshot. Training panel dates
    going back to 2020 had no fmp_value coverage → PIT walker correctly
    returned None → features pruned.

    The fix is data, not code: fetch /ratios?period=annual + /key-metrics
    ?period=annual to get 10y of fiscal-year-end values, save them at
    their actual dates. Trainer's PIT walker then has historical data
    to pull from.
    """

    def test_historical_returns_one_row_per_period(self):
        """Mock the _get path so we don't hit the network — verify the
        shape transformation from API → parquet row dicts."""
        import asyncio
        from unittest.mock import patch

        ratios_response = [
            {"date": "2025-09-27", "grossProfitMargin": 0.46, "netProfitMargin": 0.24},
            {"date": "2024-09-28", "grossProfitMargin": 0.44, "netProfitMargin": 0.23},
        ]
        metrics_response = [
            {
                "date": "2025-09-27",
                "returnOnEquity": 1.467,
                "returnOnAssets": 0.330,
                "freeCashFlowYield": 0.029,
                "evToEBITDA": 22.0,
                "netDebtToEBITDA": 0.6,
            },
            {
                "date": "2024-09-28",
                "returnOnEquity": 1.404,
                "returnOnAssets": 0.302,
                "freeCashFlowYield": 0.031,
                "evToEBITDA": 21.0,
                "netDebtToEBITDA": 0.5,
            },
        ]

        async def _fake_get(path, **params):
            if "/ratios" in path and "ttm" not in path:
                return ratios_response
            if "/key-metrics" in path and "ttm" not in path:
                return metrics_response
            return []

        f = FMPValueFetcher(api_key="test")
        with patch.object(f, "_get", side_effect=_fake_get):
            rows = asyncio.run(f.fetch_historical_annual("AAPL", limit=10))

        # 2 fiscal years × merged ratios + metrics = 2 dated rows
        assert len(rows) == 2
        # Sorted oldest → newest (PIT-walker-friendly ordering)
        assert rows[0]["date"] == "2024-09-28"
        assert rows[1]["date"] == "2025-09-27"
        # The 3 features that motivated #304 + the whole chain
        assert rows[1]["fmp_roe_ttm"] == 1.467
        assert rows[1]["fmp_roa_ttm"] == 0.330
        assert rows[1]["fmp_fcf_yield_ttm"] == 0.029
        # Plus the margin pair from /ratios
        assert rows[1]["fmp_gross_margin_ttm"] == 0.46
        assert rows[1]["fmp_net_margin_ttm"] == 0.24

    def test_historical_handles_partial_responses(self):
        """If one endpoint returns nothing (FMP outage, quota hit), the
        other should still produce rows. Critical for graceful
        degradation during a re-ingest sweep that hits a rate limit
        mid-flight.
        """
        import asyncio
        from unittest.mock import patch

        ratios_response = [{"date": "2025-09-27", "grossProfitMargin": 0.46}]
        # Metrics fails → empty list

        async def _fake_get(path, **params):
            if "/ratios" in path and "ttm" not in path:
                return ratios_response
            return []  # everything else empty

        f = FMPValueFetcher(api_key="test")
        with patch.object(f, "_get", side_effect=_fake_get):
            rows = asyncio.run(f.fetch_historical_annual("AAPL", limit=10))

        assert len(rows) == 1
        assert rows[0]["date"] == "2025-09-27"
        assert rows[0]["fmp_gross_margin_ttm"] == 0.46
        # ROE/FCF-yield absent — extractor's NaN-default fills in the trainer
        assert "fmp_roe_ttm" not in rows[0]

    def test_historical_empty_when_both_endpoints_empty(self):
        import asyncio
        from unittest.mock import patch

        f = FMPValueFetcher(api_key="test")
        with patch.object(f, "_get", side_effect=lambda *a, **k: []):
            rows = asyncio.run(f.fetch_historical_annual("AAPL", limit=10))
        assert rows == []
