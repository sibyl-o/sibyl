"""Golden-value parity + wiring tests for ``compute_gkx_features``.

The ``gkx_*`` firm-characteristic block used to live inline ONLY in
``EquitiesModelTrainer._build_feature_panel`` (trainer.py). The score-time
paths (live ``model._extract_features``, offline ``ValueScorer.score``, the
Festina ``score_equities_v7_impl``) never computed it, so every live
prediction served those features as NaN — ~28% of v7's trained importance,
the classic present-at-train / NaN-at-serve skew.

``compute_gkx_features`` is now the single source of truth. These tests pin:
  1. PARITY — the shared builder reproduces the old inline trainer block
     byte-for-byte on fixed inputs (so the trainer refactor cannot silently
     change training behaviour). This is the PR merge gate.
  2. WIRING — the builder returns ``gkx_``-prefixed keys, no-ops on empty
     input, and honours the SPY / market-returns dependency the same way the
     trainer did (>20 SPY rows → risk features present; thin SPY → NaN).
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.firm_characteristics import (
    SECTOR_RELATIVE_BASES,
    FirmCharacteristicsCalculator,
    apply_sector_relative,
    compute_gkx_features,
    compute_sector_medians,
)


def _price_df_with_date(n: int = 320, seed: int = 7) -> pd.DataFrame:
    """OHLCV frame WITH a ``date`` column (how trainer/score paths pass it)."""
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-01-02", periods=n)
    close = 100.0 * np.cumprod(1 + rng.normal(0.0004, 0.016, n))
    volume = rng.integers(500_000, 20_000_000, size=n).astype(float)
    return pd.DataFrame(
        {
            "date": dates,
            "close": close,
            "volume": volume,
            "high": close * (1 + rng.uniform(0, 0.02, n)),
            "low": close * (1 - rng.uniform(0, 0.02, n)),
        }
    )


def _spy_df(n: int = 320, seed: int = 11) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-01-02", periods=n)
    close = 400.0 * np.cumprod(1 + rng.normal(0.0003, 0.010, n))
    return pd.DataFrame({"date": dates, "close": close})


def _fundamentals() -> dict[str, float]:
    return {
        "market_cap": 5e10,
        "book_equity": 2e10,
        "net_income": 5e9,
        "operating_cash_flow": 6e9,
        "revenue": 8e10,
        "total_debt": 1e10,
        "total_assets": 6e10,
        "ebitda": 1.2e10,
        "enterprise_value": 5.8e10,
        "shares_outstanding": 1e9,
        "gross_profit": 4e10,
        "operating_income": 1.5e10,
    }


def _inline_trainer_gkx(
    prices_pit: pd.DataFrame,
    fund_dict: dict[str, float],
    ticker: str,
    dt: pd.Timestamp,
    spy_prices: pd.DataFrame,
) -> dict[str, float]:
    """Verbatim replica of the OLD inline trainer block (trainer.py:1578-1596).

    Kept here as the golden reference so the shared builder is provably
    behaviour-identical. If someone changes the builder's math, this test
    fails — which is the point.
    """
    calc = FirmCharacteristicsCalculator()
    gkx_prices = prices_pit.copy()
    gkx_prices = gkx_prices.set_index(pd.DatetimeIndex(gkx_prices["date"]))
    spy_rets = None
    if not spy_prices.empty:
        spy = spy_prices[spy_prices["date"] <= dt].sort_values("date")
        if len(spy) > 20:
            spy_rets = spy.set_index("date")["close"].pct_change().dropna()
    result = calc.compute_all(
        gkx_prices,
        fund_dict or {},
        ticker,
        str(dt.date()) if hasattr(dt, "date") else str(dt),
        market_returns=spy_rets,
    )
    return {f"gkx_{k}": v for k, v in result.characteristics.items()}


class TestGkxBuilderParity:
    def test_matches_inline_trainer_block_exactly(self) -> None:
        """Shared builder == old inline trainer block, key-by-key (merge gate)."""
        prices = _price_df_with_date()
        spy = _spy_df()
        fund = _fundamentals()
        dt = prices["date"].iloc[-1]
        as_of = str(dt.date())

        golden = _inline_trainer_gkx(prices, fund, "AAPL", dt, spy)
        shared = compute_gkx_features(prices, fund, "AAPL", as_of, spy_prices=spy)

        assert set(shared.keys()) == set(golden.keys()), "gkx key set diverged"
        assert golden, "expected a non-empty gkx feature set for a liquid ticker"
        for k in golden:
            a, b = golden[k], shared[k]
            if a is None or (isinstance(a, float) and np.isnan(a)):
                assert b is None or (isinstance(b, float) and np.isnan(b)), f"{k} nan-mismatch"
            else:
                np.testing.assert_allclose(b, a, rtol=1e-12, atol=1e-12, err_msg=k)

    def test_all_keys_gkx_prefixed(self) -> None:
        out = compute_gkx_features(_price_df_with_date(), _fundamentals(), "AAPL", "2024-01-01")
        assert out, "expected features for a liquid ticker"
        assert all(k.startswith("gkx_") for k in out)

    def test_empty_prices_returns_empty(self) -> None:
        assert compute_gkx_features(None, {}, "AAPL", "2024-01-01") == {}
        assert compute_gkx_features(pd.DataFrame(), {}, "AAPL", "2024-01-01") == {}

    def test_spy_dependent_risk_features_present_with_spy(self) -> None:
        """With >20 SPY rows, beta-family risk features compute (non-NaN)."""
        prices = _price_df_with_date()
        spy = _spy_df()
        as_of = str(prices["date"].iloc[-1].date())
        out = compute_gkx_features(prices, _fundamentals(), "AAPL", as_of, spy_prices=spy)
        # gkx_beta is the canonical SPY-dependent feature.
        assert "gkx_beta" in out
        assert out["gkx_beta"] is not None and not np.isnan(out["gkx_beta"])

    def test_risk_features_nan_without_spy(self) -> None:
        """No SPY → beta-family NaN, but non-risk gkx still computed."""
        prices = _price_df_with_date()
        as_of = str(prices["date"].iloc[-1].date())
        out = compute_gkx_features(prices, _fundamentals(), "AAPL", as_of, spy_prices=None)
        assert out, "non-risk gkx features should still be present without SPY"
        # beta requires market returns → NaN when SPY absent.
        assert "gkx_beta" in out
        assert out["gkx_beta"] is None or np.isnan(out["gkx_beta"])

    def test_thin_spy_treated_as_absent(self) -> None:
        """<=20 SPY rows → market_returns None → beta NaN (matches trainer guard)."""
        prices = _price_df_with_date()
        spy_thin = _spy_df(n=15)
        as_of = str(prices["date"].iloc[-1].date())
        out = compute_gkx_features(prices, _fundamentals(), "AAPL", as_of, spy_prices=spy_thin)
        assert "gkx_beta" in out
        assert out["gkx_beta"] is None or np.isnan(out["gkx_beta"])


class TestSectorRelative:
    """Cohort sector-median sr_* features (PR2).

    Reproduces the trainer's per-(date, sector) recipe at score time: the
    batch scorers have the full cohort, so a per-sector median over that
    cohort (group>=5) matches training. Before this, sr_* (~11% of v7
    importance) was NaN in production.
    """

    def _sector_map(self, n_tech: int, n_fin: int) -> dict[str, str]:
        m = {f"T{i}": "Technology" for i in range(n_tech)}
        m.update({f"F{i}": "Financials" for i in range(n_fin)})
        return m

    def _rows(self, n_tech: int, n_fin: int) -> dict[str, dict[str, float]]:
        # pe_ratio increasing per ticker so medians are predictable.
        rows: dict[str, dict[str, float]] = {}
        for i in range(n_tech):
            rows[f"T{i}"] = {"pe_ratio": float(10 + i), "roic": 0.10 + 0.01 * i}
        for i in range(n_fin):
            rows[f"F{i}"] = {"pe_ratio": float(20 + i), "roic": 0.05 + 0.01 * i}
        return rows

    def test_median_only_for_groups_ge_5(self) -> None:
        """Sector with <5 tickers gets no median; >=5 does."""
        rows = self._rows(n_tech=6, n_fin=3)  # tech qualifies, financials don't
        smap = self._sector_map(6, 3)
        meds = compute_sector_medians(rows, smap)
        assert "Technology" in meds
        assert "Financials" not in meds  # only 3 tickers < 5 floor
        # tech pe_ratio = 10..15 → median 12.5
        assert meds["Technology"]["pe_ratio"] == pytest.approx(12.5)

    def test_apply_subtracts_sector_median(self) -> None:
        rows = self._rows(n_tech=6, n_fin=0)
        smap = self._sector_map(6, 0)
        meds = compute_sector_medians(rows, smap)
        # T0 pe_ratio=10, sector median=12.5 → sr_pe_ratio = -2.5
        sr = apply_sector_relative(rows["T0"], "T0", smap, meds)
        assert sr["sr_pe_ratio"] == pytest.approx(10.0 - 12.5)

    def test_sub5_sector_yields_no_sr_keys(self) -> None:
        rows = self._rows(n_tech=0, n_fin=3)
        smap = self._sector_map(0, 3)
        meds = compute_sector_medians(rows, smap)
        sr = apply_sector_relative(rows["F0"], "F0", smap, meds)
        assert sr == {}  # no median for a sub-5 sector → no sr_* features

    def test_unknown_sector_yields_no_sr(self) -> None:
        rows = self._rows(n_tech=6, n_fin=0)
        smap = self._sector_map(6, 0)
        meds = compute_sector_medians(rows, smap)
        # ticker not in sector_map
        sr = apply_sector_relative({"pe_ratio": 11.0}, "UNKNOWN", smap, meds)
        assert sr == {}

    def test_nan_base_excluded_from_median(self) -> None:
        rows = self._rows(n_tech=6, n_fin=0)
        rows["T0"]["pe_ratio"] = float("nan")  # one NaN
        smap = self._sector_map(6, 0)
        meds = compute_sector_medians(rows, smap)
        # 5 valid values (11..15) → median 13.0; NaN row excluded
        assert meds["Technology"]["pe_ratio"] == pytest.approx(13.0)

    def test_bases_constant_matches_trainer(self) -> None:
        """The local SECTOR_RELATIVE_BASES must match the trainer's list."""
        from sibyl.domains.equities.trainer import EquitiesModelTrainer

        assert list(SECTOR_RELATIVE_BASES) == EquitiesModelTrainer.SECTOR_RELATIVE_BASES
