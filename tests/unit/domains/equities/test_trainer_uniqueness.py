"""Per-ticker sample-uniqueness weight tests (AFML Ch.4)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from sibyl.domains.equities.trainer import (
    EquitiesModelTrainer,
    EquitiesTrainerConfig,
)


def _trainer(cfg: EquitiesTrainerConfig) -> EquitiesModelTrainer:
    t = object.__new__(EquitiesModelTrainer)
    t.config = cfg
    return t


def _panel(dates_by_ticker: dict[str, pd.DatetimeIndex]) -> pd.DataFrame:
    frames = []
    for tkr, dates in dates_by_ticker.items():
        idx = pd.MultiIndex.from_arrays([[tkr] * len(dates), dates], names=["ticker", "date"])
        frames.append(pd.DataFrame({"feat": np.arange(len(dates), dtype=float)}, index=idx))
    return pd.concat(frames)


def test_uniqueness_is_per_ticker_not_cross_sectional():
    # Two tickers, one date-offset from the other (see the comment below). Per-
    # ticker grouping means each ticker's weights must equal what it would get
    # ALONE — cross-ticker concurrency must NOT deflate them (real breadth, not
    # redundancy).
    cfg = EquitiesTrainerConfig(target_horizon_days=252)
    dates = pd.bdate_range("2020-01-01", periods=60, tz="UTC")
    t = _trainer(cfg)

    # BBB is date-OFFSET from AAA on purpose. With *identical* dates a broken
    # panel-wide implementation doubles concurrency uniformly and the sum=n
    # normalization cancels it — so the test would pass even when broken.
    # Offsetting makes a panel-wide impl perturb AAA's weights, while the
    # correct per-ticker impl leaves them equal to the solo case.
    dates_bbb = dates + pd.Timedelta(days=3)
    both = _panel({"AAA": dates, "BBB": dates_bbb})
    w_both = t._uniqueness_weights(both)

    solo = _panel({"AAA": dates})
    w_solo = t._uniqueness_weights(solo)

    tickers = both.index.get_level_values("ticker").to_numpy()
    w_aaa_in_both = w_both[tickers == "AAA"]
    np.testing.assert_allclose(w_aaa_in_both, w_solo, rtol=1e-9)


def test_overlapping_labels_downweighted_and_clipped():
    cfg = EquitiesTrainerConfig(target_horizon_days=252)
    dates = pd.bdate_range("2020-01-01", periods=80, freq="5B", tz="UTC")
    t = _trainer(cfg)
    w = t._uniqueness_weights(_panel({"AAA": dates}))

    assert len(w) == len(dates)
    assert np.all(w >= 0.1) and np.all(w <= 3.0)
    assert w[len(w) // 2] < 1.0


def test_singletons_and_default_flag():
    cfg = EquitiesTrainerConfig()
    assert cfg.use_sample_uniqueness is False
    t = _trainer(EquitiesTrainerConfig(target_horizon_days=21))
    one = _panel({"AAA": pd.bdate_range("2020-01-01", periods=1, tz="UTC")})
    assert t._uniqueness_weights(one).tolist() == [1.0]
