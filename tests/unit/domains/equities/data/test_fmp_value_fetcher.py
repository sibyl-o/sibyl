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
