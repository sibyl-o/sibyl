"""Walk-forward purge-gap tests for ``_walk_forward_split``.

Two seams: no train label window may overlap val (the original #954 scope),
and no val_cal label window may overlap test — which, when the embargo cannot
satisfy it, must REFUSE rather than return the leaky set (#2185).
"""

from __future__ import annotations

import re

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
        # What sibyl-retrain-equities.service built BEFORE #2531's --val-years:
        # `sibyl train equities --ranker lambdarank --horizon 252 --boruta`, the
        # dataclass defaults (the weekly unit now adds --val-years 3; see
        # test_the_weekly_unit_geometry_trains_on_gmks_data_span).
        pytest.param(
            EquitiesTrainerConfig(
                mode="cross_sectional",
                model_type="lambdarank",
                target_horizon_days=252,
                use_boruta=True,
            ),
            id="weekly_retrain_unit_pre_val_years",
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
    except PurgeInfeasibleError as exc:
        # Fail-closed, contract held — but only if it refused for THIS reason.
        # `PurgeInfeasibleError` now covers five raises; accepting any of them
        # would let this test go vacuously green if a future change made the
        # split refuse here for an unrelated cause, and the `n_overlap == 0`
        # assertion below would never run again.
        assert "purge is INFEASIBLE" in str(exc), (
            f"refused, but not because the embargo could not clean val_cal: {exc}"
        )
        return

    cal_dates = X_val_cal.index.get_level_values("date")
    n_overlap = int((cal_dates >= (test_start - embargo)).sum())
    assert n_overlap == 0, (
        f"purge FAILED OPEN: returned val_cal with {n_overlap}/{len(cal_dates)} rows "
        f"whose label window reaches test_start={test_start.date()}"
    )


def test_the_weekly_unit_geometry_trains_on_gmks_data_span():
    """What sibyl-retrain-equities.service builds since --val-years 3: on a panel spanning
    gmk's feature dates (2020-07-27 to 2025-10-06, measured 2026-10-12) the split TRAINS
    (it does not refuse) and returns no val_cal row whose label window reaches the test
    period. val_years=4 on the same span leaves no training set (the 2026-10-12 run)."""
    cfg = EquitiesTrainerConfig(
        mode="cross_sectional",
        model_type="lambdarank",
        target_horizon_days=252,
        use_boruta=True,
        val_years=3,
    )
    dates = pd.bdate_range("2020-07-27", "2025-10-06", tz="UTC")
    feature_df, target = _prod_panel(n_days=len(dates))
    feature_df.index = feature_df.index.set_levels(dates, level="date")
    target.index = feature_df.index
    t = _trainer(cfg)
    _x_train, _x_val_es, x_val_cal, _x_test, *_ = t._walk_forward_split(feature_df, target)
    assert len(_x_train) > 0
    # Non-empty, or the no-overlap assertion below holds vacuously on zero rows.
    assert len(x_val_cal) > 0
    max_date = feature_df.index.get_level_values("date").max()
    # 30-day months ON PURPOSE: `_walk_forward_split` computes test_start as
    # `max_date - pd.Timedelta(days=cfg.test_months * 30)`, so this is the trainer's
    # own boundary. Calendar months (`DateOffset`) would sit ~5 days earlier than
    # the split the trainer actually makes.
    test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)
    cal_dates = x_val_cal.index.get_level_values("date")
    assert int((cal_dates >= (test_start - _embargo(cfg))).sum()) == 0

    four = EquitiesTrainerConfig(
        mode="cross_sectional",
        model_type="lambdarank",
        target_horizon_days=252,
        use_boruta=True,
        val_years=4,
    )
    with pytest.raises(ValueError, match="Training set is empty"):
        _trainer(four)._walk_forward_split(feature_df, target)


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
    # The shortfall is advertised as MEASURED, so pin the VALUE, not just the
    # sign: check it against the span and cutoff the same message reports.
    # Those come from separate expressions in the source, so this kills the
    # subtraction flip, an off-by-k, and `min` -> `max` in one assertion --
    # all three of which survive a sign-only check.
    m = re.search(r"earliest val_cal date is (-?\d+) days PAST the cutoff", msg)
    assert m is not None, f"shortfall not reported in the refusal: {msg}"
    span = re.search(r"val_cal spans (\S+)\.\.(\S+); the purge cutoff is (\S+) ", msg)
    assert span is not None, f"val_cal span/cutoff not reported in the refusal: {msg}"
    span_min, span_max, reported_cutoff = (pd.Timestamp(g) for g in span.groups())
    assert span_min <= span_max
    expected = (span_min - reported_cutoff).days
    assert int(m.group(1)) == expected, (
        f"shortfall reported as {m.group(1)} but the message's own span starts at "
        f"{span_min.isoformat()} and its cutoff is {reported_cutoff.isoformat()}, "
        f"a gap of {expected} days — the reported number is not the gap it names"
    )
    assert expected > 0, "this fixture must put val_cal strictly past the cutoff"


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


def test_returned_y_series_match_their_own_x_frames():
    """The RETURNED tuple is the contract; the post-condition runs before it.

    `_assert_val_cal_purged` verifies the pair it is handed, one line before
    the return. Swapping `y_val_es` and `y_val_cal` in the return statement
    therefore passes every check and still hands early stopping and the
    calibration fit each other's labels. Nothing else in this file INSPECTS a
    returned y-series — the other call sites bind them with `*_` and discard
    them — so this test, not the post-condition, is what excludes the swap.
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

    X_train, X_val_es, X_val_cal, X_test, y_train, y_val_es, y_val_cal, y_test = (
        t._walk_forward_split(feature_df, target)
    )

    for name, X, y in (
        ("train", X_train, y_train),
        ("val_es", X_val_es, y_val_es),
        ("val_cal", X_val_cal, y_val_cal),
        ("test", X_test, y_test),
    ):
        assert len(X) == len(y), f"{name}: {len(X)} feature rows vs {len(y)} label rows"
        assert X.index.equals(y.index), f"{name}: labels are not the labels of these rows"

    # ...and the two val halves are ordered: val_es strictly precedes val_cal.
    assert len(X_val_es) > 0 and len(X_val_cal) > 0
    assert (
        X_val_es.index.get_level_values("date").max()
        < X_val_cal.index.get_level_values("date").min()
    )


def test_postcondition_rejects_equal_length_index_mismatch():
    """Same length, wrong rows — the case the length check cannot see.

    Dropping ``index.equals`` from the desync guard leaves the rest of this
    file green, because the other desync test supplies frames of DIFFERENT
    lengths. The positional zip in the calibration fit does not care about
    length alone, so this is the shape that actually miscalibrates silently.
    """
    dates = pd.bdate_range("2023-01-02", periods=10, tz="UTC")
    idx = pd.MultiIndex.from_product([("AAA",), dates], names=["ticker", "date"])
    X = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    cutoff = pd.Timestamp("2023-06-01", tz="UTC")

    # Same length, disjoint index: labels for a different ticker entirely.
    other_idx = pd.MultiIndex.from_product([("BBB",), dates], names=["ticker", "date"])
    y_other = pd.Series(np.zeros(len(other_idx)), index=other_idx, name="fwd_return")
    assert len(y_other) == len(X)

    with pytest.raises(PurgeInfeasibleError, match="desynchronised"):
        EquitiesModelTrainer._assert_val_cal_purged(X, y_other, cutoff)

    # Same length, same labels, reversed order — positionally wrong.
    y_reversed = pd.Series(np.arange(len(idx), dtype=float), index=idx[::-1], name="fwd_return")
    assert len(y_reversed) == len(X)
    with pytest.raises(PurgeInfeasibleError, match="desynchronised"):
        EquitiesModelTrainer._assert_val_cal_purged(X, y_reversed, cutoff)


def test_empty_valcal_before_the_purge_is_refused_with_its_own_message():
    """A val window with too few unique dates leaves val_cal empty.

    2 unique val dates -> ``int(2*0.6) == 1`` passes the degenerate-split
    guard, ``es_mask`` covers both dates, and ``~es_mask`` is empty. The
    pre-#2185 code returned that empty calibration set with a warning. The
    refusal must not claim a measured span it does not have.
    """
    cfg = EquitiesTrainerConfig(
        target_horizon_days=1,
        train_years=1,
        val_years=1,
        test_months=6,
        expanding_window=False,
        purge_embargo_days=0,
    )
    t = _trainer(cfg)

    max_date = pd.Timestamp("2024-06-28", tz="UTC")
    test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)
    val_start = test_start - pd.Timedelta(days=cfg.val_years * 365)
    train_dates = pd.bdate_range(end=val_start - pd.Timedelta(days=1), periods=300, tz="UTC")
    val_dates = pd.DatetimeIndex([val_start, val_start + pd.Timedelta(days=1)])
    test_dates = pd.bdate_range(start=test_start, end=max_date, tz="UTC")
    all_dates = train_dates.append(val_dates).append(test_dates)
    idx = pd.MultiIndex.from_product([("AAA", "BBB"), all_dates], names=["ticker", "date"])
    feature_df = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    target = pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")

    with pytest.raises(PurgeInfeasibleError) as exc:
        t._walk_forward_split(feature_df, target)

    msg = str(exc.value)
    # It must name the branch AND the mechanism, not just refuse.
    assert "EMPTY before" in msg
    assert "60/40" in msg
    assert "too few unique" in msg
    assert "target_horizon_days=1" in msg  # the geometry rides along here too
    # ...and it must NOT report a span or a shortfall it could not measure.
    assert "n/a" not in msg
    assert "0/0" not in msg
    assert "days PAST the cutoff" not in msg
    assert "INFEASIBLE" not in msg  # that is the OTHER branch's verdict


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
