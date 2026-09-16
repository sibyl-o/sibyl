"""Walk-forward purge-gap tests: no train label window may overlap val."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.trainer import (
    EquitiesModelTrainer,
    EquitiesTrainerConfig,
    PurgeInfeasibleError,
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


def _prod_panel(n_tickers: int = 40, n_days: int = 4 * 252):
    """40-ticker x 4y panel, the shape #2185 measured the defect on."""
    dates = pd.bdate_range(end="2024-11-15", periods=n_days, tz="UTC")
    idx = pd.MultiIndex.from_product(
        [tuple(f"T{i:02d}" for i in range(n_tickers)), dates], names=["ticker", "date"]
    )
    feature_df = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    target = pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")
    return feature_df, target


@pytest.mark.parametrize(
    "cfg",
    [
        # `sibyl train equities --preset v8` -> the v8 challenger gate path.
        pytest.param(EquitiesTrainerConfig.v8_alpha_preset(), id="v8_alpha_preset"),
        # What sibyl-retrain-equities.service actually builds:
        # scripts/retrain_equities_weekly.sh runs `sibyl train equities
        # --ranker lambdarank --horizon 252 --boruta`, which lands in the
        # else-branch of cli/training.py with the dataclass defaults.
        pytest.param(
            EquitiesTrainerConfig(
                mode="cross_sectional",
                model_type="lambdarank",
                target_horizon_days=252,
                use_boruta=True,
            ),
            id="weekly_retrain_unit",
        ),
    ],
)
def test_valcal_is_never_returned_label_overlapping_test(cfg):
    """The contract, stated without naming a mechanism.

    Whatever ``_walk_forward_split`` does, it must not RETURN a ``val_cal``
    whose forward-return label windows reach into the test period. It may
    purge, or it may refuse. Handing back the leaky set is not an option.

    This is the #2185 regression test: before the fix it returned 4160/4160
    (100.0%) test-overlapping calibration rows under both presets and logged
    a warning.
    """
    feature_df, target = _prod_panel()
    t = _trainer(cfg)
    embargo = _embargo(cfg)
    max_date = feature_df.index.get_level_values("date").max()
    test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)

    try:
        _X_train, _X_val_es, X_val_cal, _X_test, *_ = t._walk_forward_split(feature_df, target)
    except ValueError:
        return  # refused -> fail-closed, contract held

    cal_dates = X_val_cal.index.get_level_values("date")
    n_overlap = int((cal_dates >= (test_start - embargo)).sum())
    assert n_overlap == 0, (
        f"purge FAILED OPEN: returned val_cal with {n_overlap}/{len(cal_dates)} rows "
        f"whose label window reaches test_start={test_start.date()}"
    )


def test_v7_geometry_refuses_rather_than_keeping_valcal_unpurged():
    """v7/v8 production geometry: the purge is infeasible, so it must RAISE.

    252 trading days -> a 353-calendar-day embargo, which exceeds the 1-year
    val window; ``val_cal`` is the LATER 40% of that window, so no calibration
    row can precede ``test_start - embargo``. The pre-#2185 code logged
    "keeping it unpurged" and returned the leaky set.
    """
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

    with pytest.raises(PurgeInfeasibleError) as exc:
        t._walk_forward_split(feature_df, target)

    msg = str(exc.value)
    # The refusal must carry the geometry that caused it, not just a verdict.
    assert "INFEASIBLE" in msg
    assert "353" in msg  # the embargo it could not satisfy
    assert "val_years=1" in msg
    assert "target_horizon_days=252" in msg


def test_purge_infeasible_error_is_a_valueerror():
    """Callers that already treat an unusable split as ValueError keep working.

    ``sibyl train equities`` converts any exception from ``train()`` into
    ``typer.Exit(1)``, and the two older raises in this method are ValueErrors;
    the new type must not slip past a caller narrowed to ValueError.
    """
    assert issubclass(PurgeInfeasibleError, ValueError)


def test_feasible_geometry_purges_and_leaves_valcal_clean():
    """Control: widen the val window and the purge fires for real.

    Same 252d horizon / 353d embargo, but ``val_years=3`` puts val_cal's
    earlier rows before the cutoff, so the purge has something to keep.
    """
    cfg = EquitiesTrainerConfig.v8_alpha_preset(val_years=3, train_years=2)
    feature_df, target = _prod_panel(n_days=8 * 252)
    t = _trainer(cfg)

    _X_train, _X_val_es, X_val_cal, _X_test, *_ = t._walk_forward_split(feature_df, target)

    max_date = feature_df.index.get_level_values("date").max()
    test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)
    cal_dates = X_val_cal.index.get_level_values("date")
    assert len(cal_dates) > 0, "control geometry should leave a usable calibration set"
    assert (cal_dates >= (test_start - _embargo(cfg))).sum() == 0


def test_walk_forward_split_actually_invokes_the_postcondition(monkeypatch):
    """Wiring: the guard must be ON the production path, not merely importable.

    Deleting the ``_assert_val_cal_purged(...)`` call from
    ``_walk_forward_split`` leaves every other test in this module green — the
    check and its call site are two separate facts, so the call site needs its
    own assertion. Also pins the arguments: a guard handed the wrong cutoff
    verifies the wrong thing.
    """
    cfg = EquitiesTrainerConfig(
        target_horizon_days=20,
        train_years=2,
        val_years=1,
        test_months=6,
        expanding_window=False,
    )
    feature_df, target = _make_panel()
    t = _trainer(cfg)

    seen: dict = {}

    def spy(X_val_cal, y_val_cal, cal_cutoff):
        seen["n_x"] = len(X_val_cal)
        seen["n_y"] = len(y_val_cal)
        seen["cutoff"] = cal_cutoff
        raise RuntimeError("post-condition reached")

    monkeypatch.setattr(EquitiesModelTrainer, "_assert_val_cal_purged", staticmethod(spy))

    with pytest.raises(RuntimeError, match="post-condition reached"):
        t._walk_forward_split(feature_df, target)

    max_date = feature_df.index.get_level_values("date").max()
    test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)
    # It was handed the ALREADY-PURGED pair, measured against the real cutoff.
    assert seen["cutoff"] == test_start - _embargo(cfg)
    assert seen["n_x"] > 0
    assert seen["n_x"] == seen["n_y"]


def test_postcondition_rejects_a_purge_that_did_not_purge():
    """Drive the post-condition itself, not just the path that reaches it.

    The mask and the check are separate expressions; this exercises the check
    with a frame the mask would have rejected, so a future edit that breaks the
    mask is still caught.
    """
    dates = pd.bdate_range("2023-01-02", periods=10, tz="UTC")
    idx = pd.MultiIndex.from_product([("AAA",), dates], names=["ticker", "date"])
    X = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    y = pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")
    cutoff = pd.Timestamp("2023-01-05", tz="UTC")

    with pytest.raises(PurgeInfeasibleError, match="did NOT take effect"):
        EquitiesModelTrainer._assert_val_cal_purged(X, y, cutoff)

    # ...and accepts the same frame once it is genuinely purged.
    keep = X.index.get_level_values("date") < cutoff
    EquitiesModelTrainer._assert_val_cal_purged(X[keep], y[keep], cutoff)


def test_postcondition_boundary_is_exclusive():
    """A row dated EXACTLY on the cutoff still overlaps and must be rejected.

    The cutoff is ``test_start - embargo``; a label window opening on it closes
    exactly on ``test_start``. ``>=`` vs ``>`` here is the difference between a
    clean seam and one leaked day, and nothing else in the suite pins it.
    """
    cutoff = pd.Timestamp("2023-01-05", tz="UTC")
    idx = pd.MultiIndex.from_tuples([("AAA", cutoff)], names=["ticker", "date"])
    X = pd.DataFrame({"feat": [0.0]}, index=idx)
    y = pd.Series([0.0], index=idx, name="fwd_return")

    with pytest.raises(PurgeInfeasibleError, match="did NOT take effect"):
        EquitiesModelTrainer._assert_val_cal_purged(X, y, cutoff)

    # One nanosecond earlier is clean — the boundary is exclusive, not sloppy.
    earlier = cutoff - pd.Timedelta(nanoseconds=1)
    idx2 = pd.MultiIndex.from_tuples([("AAA", earlier)], names=["ticker", "date"])
    EquitiesModelTrainer._assert_val_cal_purged(
        pd.DataFrame({"feat": [0.0]}, index=idx2),
        pd.Series([0.0], index=idx2, name="fwd_return"),
        cutoff,
    )


def test_postcondition_rejects_empty_calibration_set():
    dates = pd.bdate_range("2023-01-02", periods=4, tz="UTC")
    idx = pd.MultiIndex.from_product([("AAA",), dates], names=["ticker", "date"])
    X = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    y = pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")
    empty_mask = X.index.get_level_values("date") < pd.Timestamp("2020-01-01", tz="UTC")

    with pytest.raises(PurgeInfeasibleError, match="EMPTY calibration set"):
        EquitiesModelTrainer._assert_val_cal_purged(
            X[empty_mask], y[empty_mask], pd.Timestamp("2023-06-01", tz="UTC")
        )


def test_postcondition_rejects_desynced_features_and_labels():
    """The calibration fit zips X and y POSITIONALLY (``y_val_cal.values``).

    Purging one and not the other calibrates against the wrong labels without
    raising anywhere, so the post-condition checks the alignment explicitly.
    """
    dates = pd.bdate_range("2023-01-02", periods=10, tz="UTC")
    idx = pd.MultiIndex.from_product([("AAA",), dates], names=["ticker", "date"])
    X = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    y = pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")
    cutoff = pd.Timestamp("2023-06-01", tz="UTC")
    keep = X.index.get_level_values("date") < pd.Timestamp("2023-01-10", tz="UTC")

    # X purged, y not -- the silent-miscalibration shape.
    with pytest.raises(PurgeInfeasibleError, match="desynchronised"):
        EquitiesModelTrainer._assert_val_cal_purged(X[keep], y, cutoff)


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
