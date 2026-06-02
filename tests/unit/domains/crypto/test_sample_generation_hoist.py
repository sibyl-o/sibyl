"""Regression guard for the 2026-06-02 sample-gen extract-hoist perf fix.

`generate_samples` used to call the full ~214-feature `extractor.extract()`
once per (strike × expiry) grid cell — ~40× redundant on the default 10×4 grid
(>4h + 9GB cohort retrains). The fix hoists extract() to once-per-timestamp and
recomputes ONLY the cheap strike/expiry-dependent contract features per cell.

That is correctness-safe ONLY IF `extract()` is invariant to the contract spec
except for `_contract_features`. THIS TEST PINS THAT INVARIANT: if someone adds
a strike/expiry-dependent feature outside `_contract_features`, the hoist would
silently produce wrong (stale) values for it — and this test fails loudly.

No torch (the extractor is numpy/pandas), so it runs in every shard.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

# The ONLY features allowed to vary with the contract spec — everything the
# hoist recomputes per cell. Mirrors _contract_features' output keys.
_CONTRACT_FEATURES = {"moneyness", "tte_days", "norm_distance", "iv_rv_gap"}


def _prices(n: int = 200) -> pd.DataFrame:
    rng = np.random.RandomState(7)
    close = 50000 + np.cumsum(rng.randn(n) * 50)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC"),
            "open": close,
            "high": close + 100,
            "low": close - 100,
            "close": close,
            "volume": rng.randint(1, 100, n).astype(float),
        }
    )


def _meta(strike: int, days: int, as_of: datetime) -> ContractMetadata:
    e = as_of + timedelta(days=days)
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=f"TRAIN-BTC-{strike}-{days}d",
        extra={
            "asset": "BTC",
            "strike": strike,
            "expiry_year": e.year,
            "expiry_month": e.month,
            "expiry_day": e.day,
        },
    )


def _differing_keys(a: dict, b: dict) -> set[str]:
    diff = set()
    for k in a:
        if k not in b:
            continue
        av, bv = a[k], b[k]
        if isinstance(av, float) and isinstance(bv, float) and np.isnan(av) and np.isnan(bv):
            continue
        if av != bv:
            diff.add(k)
    return diff


class TestExtractHoistInvariant:
    def test_only_contract_features_vary_with_strike_and_expiry(self) -> None:
        """The load-bearing invariant: across two metas differing in BOTH strike
        and expiry, ONLY _contract_features may differ."""
        ext = CryptoFeatureExtractor(interval="1h")
        prices = _prices()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()

        f1 = ext.extract(prices, _meta(48000, 1, as_of), as_of)
        f2 = ext.extract(prices, _meta(52000, 30, as_of), as_of)

        diff = _differing_keys(f1, f2)
        assert diff <= _CONTRACT_FEATURES, (
            f"extract() varies with the contract spec OUTSIDE _contract_features: "
            f"{sorted(diff - _CONTRACT_FEATURES)} — the sample-gen hoist would "
            f"produce stale values for these. Either the feature is misplaced or "
            f"the hoist must be revisited."
        )

    def test_contract_features_actually_vary(self) -> None:
        """Sanity: the strike/expiry-dependent features DO change (so the
        per-cell recompute is doing real work, not a no-op)."""
        ext = CryptoFeatureExtractor(interval="1h")
        prices = _prices()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        f1 = ext.extract(prices, _meta(48000, 1, as_of), as_of)
        f2 = ext.extract(prices, _meta(52000, 30, as_of), as_of)
        # moneyness depends on strike; tte_days on expiry — both must differ.
        assert f1["moneyness"] != f2["moneyness"]
        assert f1["tte_days"] != f2["tte_days"]

    def test_same_meta_is_deterministic(self) -> None:
        """Identical inputs → identical features (the shared block is stable)."""
        ext = CryptoFeatureExtractor(interval="1h")
        prices = _prices()
        as_of = prices["timestamp"].iloc[-1].to_pydatetime()
        m = _meta(50000, 7, as_of)
        assert (
            _differing_keys(ext.extract(prices, m, as_of), ext.extract(prices, m, as_of)) == set()
        )
