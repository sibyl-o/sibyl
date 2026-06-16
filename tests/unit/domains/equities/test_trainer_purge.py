"""Walk-forward purge-gap tests: no train label window may overlap val."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.trainer import (
    EquitiesModelTrainer,
    EquitiesTrainerConfig,
)


def _make_panel(
    start: str = "2019-01-01", periods: int = 900, tickers: tuple[str, ...] = ("AAA", "BBB")
):
    """Synthetic (ticker, date) panel with a 'date' index level."""
    dates = pd.bdate_range(start=start, periods=periods, tz="UTC")
    idx = pd.MultiIndex.from_product([tickers, dates], names=["ticker", "date"])
    feature_df = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    target = pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")
    return feature_df, target


def _embargo(cfg: EquitiesTrainerConfig) -> pd.Timedelta:
    h = max(1, int(cfg.target_horizon_days))
    days = cfg.purge_embargo_days if cfg.purge_embargo_days is not None else (h * 7 + 4) // 5
    return pd.Timedelta(days=days)


def _trainer(cfg: EquitiesTrainerConfig) -> EquitiesModelTrainer:
    # Isolate the method under test from constructor side-effects.
    t = object.__new__(EquitiesModelTrainer)
    t.config = cfg
    return t


def test_train_tail_purged_before_val():
    cfg = EquitiesTrainerConfig(
        target_horizon_days=20,
        train_years=2,
        val_years=1,
        test_months=6,
        expanding_window=False,
    )
    feature_df, target = _make_panel()
    t = _trainer(cfg)

    X_train, _X_val_es, _X_val_cal, _X_test, *_ = t._walk_forward_split(feature_df, target)

    dates = feature_df.index.get_level_values("date")
    max_date = dates.max()
    test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)
    val_start = test_start - pd.Timedelta(days=cfg.val_years * 365)
    embargo = _embargo(cfg)

    train_dates = X_train.index.get_level_values("date")
    assert len(train_dates) > 0, "purge emptied the train set"
    # A gap of >= embargo must exist before val_start.
    assert train_dates.max() < val_start - embargo
    # Nothing may sit in the purge zone [val_start - embargo, val_start).
    in_zone = (train_dates >= (val_start - embargo)) & (train_dates < val_start)
    assert not in_zone.any()

    # Guard against OVER-purging: train data must still exist in the band just
    # beyond the embargo (i.e. we cut exactly one embargo, not more).
    near_cutoff = (train_dates >= (val_start - 2 * embargo)) & (train_dates < (val_start - embargo))
    assert near_cutoff.any(), "train appears over-purged"


def test_zero_embargo_reverts_to_original_boundary():
    cfg = EquitiesTrainerConfig(
        target_horizon_days=20,
        train_years=2,
        val_years=1,
        test_months=6,
        expanding_window=False,
        purge_embargo_days=0,
    )
    feature_df, target = _make_panel()
    t = _trainer(cfg)

    X_train, *_ = t._walk_forward_split(feature_df, target)

    dates = feature_df.index.get_level_values("date")
    max_date = dates.max()
    test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)
    val_start = test_start - pd.Timedelta(days=cfg.val_years * 365)

    train_dates = X_train.index.get_level_values("date")
    # Zero embargo => train runs right up to val_start (original behavior).
    assert train_dates.max() < val_start
    assert (train_dates >= val_start - pd.Timedelta(days=7)).any()


def test_val_cal_tail_purged_before_test():
    cfg = EquitiesTrainerConfig(
        target_horizon_days=20,
        train_years=2,
        val_years=1,
        test_months=6,
        expanding_window=False,
    )
    feature_df, target = _make_panel()
    t = _trainer(cfg)

    _X_train, _X_val_es, X_val_cal, _X_test, *_ = t._walk_forward_split(feature_df, target)

    dates = feature_df.index.get_level_values("date")
    max_date = dates.max()
    test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)
    embargo = _embargo(cfg)

    cal_dates = X_val_cal.index.get_level_values("date")
    assert len(cal_dates) > 0, "purge emptied the calibration set"
    # Calibration labels must not overlap the test period.
    assert cal_dates.max() < test_start - embargo


def test_v7_preset_valcal_fallback_keeps_unpurged():
    # v7 production preset: 252-day horizon -> 353-day embargo, which exceeds
    # the 1-year val window, so the val_cal->test purge would empty the
    # calibration set and the fail-soft fallback keeps it UNPURGED. This test
    # documents that known limitation honestly (follow-up: reorder val_cal to
    # the earlier val slice so the purge becomes feasible for v7).
    cfg = EquitiesTrainerConfig(
        target_horizon_days=252,
        train_years=2,
        val_years=1,
        test_months=12,
        expanding_window=False,
    )
    dates = pd.bdate_range("2018-01-01", periods=1500, tz="UTC")
    idx = pd.MultiIndex.from_product([("AAA", "BBB"), dates], names=["ticker", "date"])
    feature_df = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    target = pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")
    t = _trainer(cfg)

    _X_train, _X_val_es, X_val_cal, _X_test, *_ = t._walk_forward_split(feature_df, target)

    max_date = dates.max()
    test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)
    embargo = _embargo(cfg)
    cal_dates = X_val_cal.index.get_level_values("date")
    # val_cal is kept (non-empty)...
    assert len(cal_dates) > 0
    # ...but the purge was a NO-OP: every cal date is at/after the would-be
    # cutoff, i.e. nothing would have survived, so the fallback kept them all.
    assert (cal_dates < (test_start - embargo)).sum() == 0


def test_empty_train_raises_with_embargo_in_message():
    cfg = EquitiesTrainerConfig(
        target_horizon_days=20,
        train_years=2,
        val_years=1,
        test_months=6,
        expanding_window=False,
        purge_embargo_days=100000,
    )
    feature_df, target = _make_panel()
    t = _trainer(cfg)
    with pytest.raises(ValueError, match="embargo"):
        t._walk_forward_split(feature_df, target)


def test_negative_embargo_rejected():
    cfg = EquitiesTrainerConfig(
        target_horizon_days=20,
        train_years=2,
        val_years=1,
        test_months=6,
        expanding_window=False,
        purge_embargo_days=-5,
    )
    feature_df, target = _make_panel()
    t = _trainer(cfg)
    with pytest.raises(ValueError, match="purge_embargo_days must be >= 0"):
        t._walk_forward_split(feature_df, target)
