"""A cross-sectional ranker must be trained on actual cross-sections.

`_build_feature_matrix` used to subsample dates INSIDE the per-ticker loop:

    all_dates = fwd_return.index.tolist()   # this ticker's OWN index
    sample_dates = all_dates[::step]        # positional, so per-ticker PHASE

The slice starts at each ticker's own first date, so two names that listed a day
apart land in different phase classes and NEVER co-occur. The groups a
cross-sectional LambdaRank ranker trains on — and that `compute_rank_ic` scores —
were therefore an emergent accident of listing dates and halt patterns.

Measured on the live store before the fix: the median sampled date carried 27 names
out of 439, against a model DEPLOYED to rank the full universe. v7's own registered
metrics carried the signature and nobody divided them: n_test 17,070 / n_periods 148
= 115 names per period. Fixing the phase moved rank IC 0.1237 -> 0.0563 and the
information ratio 0.72 -> 1.88 (ADR-028).

These tests pin the PROPERTY — names actually co-occur — rather than the mechanism,
so a future rewrite of the calendar construction still has to produce cross-sections.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig

# ETFs the regime provider would try to fit an HMM on; kept empty so the synthetic
# fixture cannot hang. Mirrors TestWeeklySampling in test_trainer.py.
_SKIP = {
    "SPY", "XLK", "XLF", "XLE", "XLV", "XLI",
    "XLY", "XLP", "XLU", "XLRE", "XLC", "XLB",
}  # fmt: skip

_LOAD_METHODS = [
    "load_fundamentals", "load_earnings", "load_insider_txns", "load_analyses",
    "load_news", "load_institutional", "load_short_interest", "load_estimates",
    "load_options_flow", "load_congressional", "load_price_targets",
    "load_financial_scores", "load_peers", "load_grades", "load_growth",
]  # fmt: skip


def _prices(n_days: int, *, offset: int = 0, seed: int = 0) -> pd.DataFrame:
    """A price frame starting `offset` business days after the common epoch.

    The OFFSET is the whole point: it is what put two tickers into different phase
    classes under the old positional slice.
    """
    rng = np.random.default_rng(seed)
    dates = pd.date_range("2023-01-02", periods=n_days + offset, freq="B", tz="UTC")[offset:]
    n = len(dates)
    return pd.DataFrame(
        {
            "date": dates,
            "open": rng.uniform(90, 110, n),
            "high": rng.uniform(100, 120, n),
            "low": rng.uniform(80, 100, n),
            "close": 100.0 + np.cumsum(rng.standard_normal(n) * 0.5),
            "volume": rng.uniform(1e6, 5e6, n),
        }
    )


def _store_and_universe(frames: dict[str, pd.DataFrame]) -> tuple[MagicMock, MagicMock]:
    store = MagicMock()
    store.load_prices.side_effect = lambda t, **kw: (
        pd.DataFrame() if t in _SKIP else frames.get(t, pd.DataFrame())
    )
    for attr in _LOAD_METHODS:
        getattr(store, attr).side_effect = lambda t, **kw: pd.DataFrame()
    universe = MagicMock()
    universe.get_tickers.return_value = list(frames)
    universe.sector_map = {t: "Technology" for t in frames}
    return store, universe


def _build(frames: dict[str, pd.DataFrame], **cfg_kwargs) -> pd.DataFrame:
    store, universe = _store_and_universe(frames)
    cfg = EquitiesTrainerConfig(
        sample_frequency_days=5,
        sector_neutral=False,
        vol_adjust=False,
        min_samples=1,
        **cfg_kwargs,
    )
    with patch("sibyl.domains.equities.extractor.EquitiesFeatureExtractor") as MockExt:
        inst = MagicMock()
        inst.extract.return_value = {"feat_a": 1.0, "feat_b": 2.0}
        MockExt.return_value = inst
        df, _ = EquitiesModelTrainer(config=cfg)._build_feature_matrix(store, universe)
    return df


def _tickers(df: pd.DataFrame) -> pd.Index:
    """`_build_feature_matrix` returns a (ticker, date) MultiIndex, not columns."""
    return df.index.get_level_values(0)


def _dates(df: pd.DataFrame) -> pd.Index:
    return df.index.get_level_values(1)


@pytest.mark.timeout(180)
class TestStaggeredListingsStillCoOccur:
    """THE regression: tickers that start on different days must share sample dates."""

    def test_every_sampled_date_carries_every_eligible_ticker(self) -> None:
        """Four tickers offset 0/1/2/3 business days — four distinct phase classes
        under the old positional slice, which is exactly how 439 names collapsed to
        a median of 27 per date.

        Asserted as: on any date where more than one name appears at all, the
        cross-section is the FULL set of names whose history covers it. Under
        per-ticker phasing, offsets 0..3 with step 5 give four disjoint date sets and
        this is 1 everywhere.
        """
        frames = {f"T{i}": _prices(400, offset=i, seed=i) for i in range(4)}
        df = _build(frames)

        per_date = pd.Series(_tickers(df), index=_dates(df)).groupby(level=0).nunique()
        assert not per_date.empty, "no cross-sections were built at all"
        assert per_date.max() == len(frames), (
            f"the widest cross-section holds {per_date.max()} of {len(frames)} names — "
            "tickers are still being sampled on their own phase"
        )
        # And it is the RULE, not one lucky date: the median must be the full field
        # too, since every name's history covers the interior of the window.
        assert per_date.median() == len(frames), (
            f"median names/date is {per_date.median()}, not {len(frames)} — "
            "cross-sections are fragmented"
        )

    def test_the_decorrelation_spacing_survives(self) -> None:
        """The fix must not become 'sample every day'. Consecutive sampled dates stay
        `sample_frequency_days` business days apart — the phase is shared, the STEP is
        unchanged. Without this, the shared calendar could 'fix' fragmentation by
        simply sampling everything, and the 252-day-overlap autocorrelation the
        subsample exists to break would come back."""
        frames = {f"T{i}": _prices(400, offset=i, seed=i) for i in range(4)}
        df = _build(frames)

        dates = sorted(set(_dates(df)))
        assert len(dates) > 2
        gaps = {
            int(np.busday_count(pd.Timestamp(a).date(), pd.Timestamp(b).date()))
            for a, b in zip(dates[:-1], dates[1:], strict=True)
        }
        assert gaps == {5}, f"sampled dates are not 5 business days apart: {sorted(gaps)}"


@pytest.mark.timeout(180)
class TestTheMembershipKeyCannotSilentlyDropATicker:
    """A key mismatch deletes names from the cross-section without any error.

    The calendar is built through `pd.to_datetime`; each ticker's `fwd_return.index`
    inherits whatever dtype its price frame carried. If those disagree, membership is
    False for every date and the ticker contributes ZERO rows — indistinguishable
    from a name with a short history. The post-loop `if not all_rows: raise` catches
    only the case where EVERY ticker mismatches; a PARTIAL mismatch is silent, and
    silently shrinking the cross-section is the defect this whole change ends.
    """

    def test_an_object_dtype_date_column_still_contributes_rows(self) -> None:
        """One ticker's dates arrive as plain strings — as a differently-built
        parquet, an upstream schema change, or a hand-repaired file would deliver
        them. It must still land in the cross-section."""
        frames = {f"T{i}": _prices(400, offset=i, seed=i) for i in range(3)}
        odd = _prices(400, offset=1, seed=9)
        odd["date"] = odd["date"].dt.strftime("%Y-%m-%d")  # object dtype, no tz
        frames["ODD"] = odd

        df = _build(frames)
        assert "ODD" in set(_tickers(df)), (
            "a ticker whose date column is object-dtype contributed NO rows — the "
            "membership key was not normalised, so it was silently dropped"
        )

    def test_a_ticker_matching_no_shared_date_is_reported_not_swallowed(self, caplog) -> None:
        """Contributing zero rows must be STATED, because it is indistinguishable
        from a short history — and that ambiguity is exactly what hid the original
        defect for four months.

        The name here trades only on days the shared calendar does NOT sample: the
        calendar slices every 5th date of the union, so a frame with those exact
        dates removed intersects it nowhere. Constructed deliberately, because the
        obvious fixture — a ticker with a 3-day history — is rejected EARLIER by the
        no-forward-returns guard and never reaches this accounting. (Wrote it that
        way first; it failed, and the reason was that it exercised a different code
        path than its name claimed.)
        """
        frames = {f"T{i}": _prices(400, offset=i, seed=i) for i in range(3)}
        grid = _prices(400, offset=0, seed=1)
        off_phase = grid.iloc[[i for i in range(len(grid)) if i % 5 != 0]].reset_index(drop=True)
        frames["OFFPHASE"] = off_phase

        with caplog.at_level(logging.INFO):
            df = _build(frames)

        assert "OFFPHASE" not in set(_tickers(df)), (
            "the fixture is not exercising the path it names — OFFPHASE DID match a "
            "sampled date, so this test would pass for the wrong reason"
        )
        assert any("matched NO shared sampling date" in r.getMessage() for r in caplog.records), (
            "a ticker that contributed nothing to the cross-section was not reported"
        )
