"""Window-level walk-forward purge (``window_purge``, split ``window_purge_v1``; #2143).

The default split (``val_cal_purge_v1``) purges only ``val_cal`` against test. The
``val_es -> test`` seam that early stopping reads is NOT purged: at h=252 and
val_years=1, 13,553 of 13,553 val_es rows carry a label window that reaches into the
test period (2026-10-14 geometry workflow). ``window_purge=True`` ends the WHOLE
validation window E days before test_start (E >= 370, the longest 252-bar span on gmk's
SPY calendar), and train still ends E days before val_start. E is the structural cut
only: labels close 252 bars later on their OWN ticker, and a ticker with missing bars
spans longer (all 455 tickers on gmk: max 371 days, MTD, 8 start dates). So each row's
label end is purged against both boundaries too (fold-3), and checked by the
post-condition. Because every target is formed per date across the cross-section, the
end the build hands the split ON is the EFFECTIVE one, the per-date max (fold-4); the
split tests below feed it explicit ends. Above h=252 the window purge refuses (fold-2),
and so does a
multi-horizon sibling above 252 (fold-3).

Every size below is measured on the REAL date distribution of gmk's 2026-10-12 training
panel (``tests/fixtures/equities_split_replica``, provenance in its PROVENANCE.md): 262
weekly dates, 113,635 rows, 2020-07-27..2025-10-06. The OFF numbers are the split the
2026-10-12 val_years=3 run LOGGED on gmk ("Split: 5629 train, 39480 val_es, 4818 val_cal,
21472 test") plus the replica's other geometries; they are a pin that the flag leaves
today's split byte-identical.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

import sibyl.domains.equities.trainer as tr
from sibyl.domains.equities.trainer import (
    SPLIT_ALGORITHM_VAL_CAL_PURGE,
    SPLIT_ALGORITHM_WINDOW_PURGE,
    WINDOW_PURGE_MEASURED_HORIZON_DAYS,
    WINDOW_PURGE_MIN_EMBARGO_DAYS,
    EquitiesModelTrainer,
    EquitiesTrainerConfig,
    PurgeInfeasibleError,
    split_algorithm_for,
)

_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "fixtures"
    / "equities_split_replica"
    / "rows_per_date.csv"
)

# The weekly recipe's trainer config (scripts/retrain_equities_weekly.sh: lambdarank,
# --horizon 252, --boruta), val_years and the split flag set per test.
_RECIPE = {
    "mode": "cross_sectional",
    "model_type": "lambdarank",
    "target_horizon_days": 252,
    "use_boruta": True,
}


@pytest.fixture(scope="module")
def replica() -> tuple[pd.DataFrame, pd.Series]:
    """gmk's 2026-10-12 panel, dates only: each date repeated by its real row count."""
    counts = pd.read_csv(_FIXTURE)
    assert len(counts) == 262 and int(counts["rows"].sum()) == 113_635, "fixture drifted"
    as_of = pd.DatetimeIndex(pd.to_datetime(counts["as_of"], utc=True))
    n = counts["rows"].to_numpy()
    dates = as_of.repeat(n)
    tickers = np.concatenate([np.arange(k) for k in n]).astype(str)
    idx = pd.MultiIndex.from_arrays([tickers, dates], names=["ticker", "date"])
    feature_df = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    target = pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")
    return feature_df, target


def _trainer(cfg: EquitiesTrainerConfig) -> EquitiesModelTrainer:
    t = object.__new__(EquitiesModelTrainer)
    t.config = cfg
    return t


def _ends(feature_df: pd.DataFrame, days: int = 365) -> pd.Series:
    """Each row's label end at ``date + days``: a full-calendar ticker whose 252-bar
    label closes inside the 370-day embargo (365 < 370), so the per-row purge drops
    nothing beyond E and every pinned size below is the E cut's."""
    dates = feature_df.index.get_level_values("date")
    return pd.Series(dates + pd.Timedelta(days=days), index=feature_df.index, name="label_end")


def _split(replica, **overrides):
    feature_df, target = replica
    cfg = EquitiesTrainerConfig(**{**_RECIPE, **overrides})
    return _trainer(cfg)._walk_forward_split(feature_df, target, label_end=_ends(feature_df))


def _sizes(out) -> tuple[int, int, int, int]:
    x_train, x_val_es, x_val_cal, x_test, *_ = out
    return len(x_train), len(x_val_es), len(x_val_cal), len(x_test)


def _d(frame: pd.DataFrame) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(frame.index.get_level_values("date"))


# --------------------------------------------------------------------------- #
#  OFF: today's split, byte-identical                                          #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("explicit_off", [False, True], ids=["default", "window_purge=False"])
@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        # The 2026-10-12 gmk vy3 run's logged split (vy34.log line 30).
        pytest.param({"val_years": 3}, (5629, 39480, 4818, 21472), id="vy3_tm12_logged"),
        pytest.param(
            {"val_years": 3, "expanding_window": True}, (5629, 39480, 4818, 21472), id="vy3_exp"
        ),
        pytest.param({"val_years": 3, "test_months": 9}, (10834, 39799, 4810, 15828), id="vy3_tm9"),
        pytest.param({"val_years": 3, "test_months": 6}, (16476, 39809, 4370, 10656), id="vy3_tm6"),
        pytest.param({"val_years": 3, "test_months": 3}, (21691, 39798, 4803, 5524), id="vy3_tm3"),
        pytest.param(
            {"val_years": 3, "purge_embargo_days": 370}, (4763, 39480, 3942, 21472), id="vy3_e370"
        ),
    ],
)
def test_off_the_split_is_todays_split(replica, overrides, expected, explicit_off) -> None:
    if explicit_off:
        overrides = {**overrides, "window_purge": False}
    assert _sizes(_split(replica, **overrides)) == expected


@pytest.mark.parametrize("explicit_off", [False, True], ids=["default", "window_purge=False"])
@pytest.mark.parametrize(
    ("val_years", "shortfall"), [pytest.param(1, 217, id="vy1"), pytest.param(2, 71, id="vy2")]
)
def test_off_vy1_and_vy2_still_refuse_as_today(replica, val_years, shortfall, explicit_off) -> None:
    """The 4-of-4 Saturday failures since #2242: the val_cal purge cannot be satisfied."""
    extra = {"window_purge": False} if explicit_off else {}
    with pytest.raises(PurgeInfeasibleError, match=f"is {shortfall} days PAST the cutoff"):
        _split(replica, val_years=val_years, **extra)


def test_off_vy4_still_has_no_training_set(replica) -> None:
    with pytest.raises(ValueError, match=r"Need data before 2019-10-25 \(val_start=2020-10-12"):
        _split(replica, val_years=4, window_purge=False)


def test_off_does_not_run_the_window_postcondition(replica, monkeypatch) -> None:
    """OFF must not gain a refusal: at vy3 its val_es is clean anyway, but the window
    post-condition is a window_purge_v1 contract, not a val_cal_purge_v1 one."""
    calls: list = []
    monkeypatch.setattr(
        EquitiesModelTrainer,
        "_assert_window_purged",
        staticmethod(lambda **kw: calls.append(kw)),
    )
    _split(replica, val_years=3)
    assert calls == []


# --------------------------------------------------------------------------- #
#  ON: window_purge_v1 on the replica dates                                    #
# --------------------------------------------------------------------------- #

# (test_months, val_years) -> (train, val_es, val_cal, test), or the refusal it must raise.
# E = 370 (the floor; the formula gives 353 at h=252). Non-expanding, train_years=2.
WINDOW_SIZES: dict[tuple[int, int], tuple[int, int, int, int] | str] = {
    (12, 1): (21278, 13552, 8760, 21472),
    (12, 2): (4330, 26352, 17505, 21472),
    (12, 3): "Training set is empty",
    (6, 1): (21473, 13577, 8304, 10656),
    (6, 2): (15174, 26679, 17064, 10656),
    (6, 3): "Training set is empty",
}


@pytest.mark.parametrize(("test_months", "val_years"), sorted(WINDOW_SIZES))
def test_on_sizes_and_seams_on_the_replica_dates(replica, test_months, val_years) -> None:
    expected = WINDOW_SIZES[(test_months, val_years)]
    kwargs = {"val_years": val_years, "test_months": test_months, "window_purge": True}
    if isinstance(expected, str):
        with pytest.raises(ValueError, match=expected):
            _split(replica, **kwargs)
        return

    out = _split(replica, **kwargs)
    assert _sizes(out) == expected
    x_train, x_val_es, x_val_cal, x_test, *_ = out

    # Boundaries from the SPEC, not from the trainer: E=370, test_start = max - 30*tm,
    # validation = [test_start - E - 365*vy, test_start - E), train < val_start - E.
    e = pd.Timedelta(days=370)
    max_date = _d(replica[0]).max()
    test_start = max_date - pd.Timedelta(days=30 * test_months)
    val_end = test_start - e
    val_start = val_end - pd.Timedelta(days=365 * val_years)

    for name, frame in (("val_es", x_val_es), ("val_cal", x_val_cal)):
        d = _d(frame)
        assert len(d) > 0, name
        # No validation label window (E days) reaches test_start.
        n_leak = int((d >= test_start - e).sum())
        assert n_leak == 0, f"{name}: {n_leak}/{len(d)} rows within {e.days}d of test_start"
        assert d.min() >= val_start, name
    # No train label window reaches val_start.
    assert int((_d(x_train) >= val_start - e).sum()) == 0
    assert _d(x_test).min() >= test_start
    # val_es strictly precedes val_cal (the 60/40 cut is temporal).
    assert _d(x_val_es).max() < _d(x_val_cal).min()
    # Not over-purged: weekly sampling puts a date within 7 days of each cut.
    assert _d(x_val_cal).max() >= val_end - pd.Timedelta(days=7)
    assert _d(x_train).max() >= val_start - e - pd.Timedelta(days=7)
    # Measured on what came back, not on any boundary: every returned val row's label
    # window closes before the first returned test row, and every train row's before
    # the first returned val row.
    val_max = max(_d(x_val_es).max(), _d(x_val_cal).max())
    assert val_max + e < _d(x_test).min()
    assert _d(x_train).max() + e < _d(x_val_es).min()


def test_on_the_vy1_seam_off_leaks_and_on_does_not(replica) -> None:
    """The live #2143 leak, measured both ways on the same dates. OFF at vy1 refuses
    before returning, so OFF's val_es is rebuilt here from its own window and 60/40 cut:
    12,677 of 13,553 rows sit at/after test_start - 353d (the geometry workflow's count),
    and 13,553 of 13,553 within 370 days (the figure the config comment quotes)."""
    feature_df, _ = replica
    dates = _d(feature_df)
    test_start = dates.max() - pd.Timedelta(days=360)
    off_val = (dates >= test_start - pd.Timedelta(days=365)) & (dates < test_start)
    uniq = dates[off_val].unique().sort_values()
    off_es = off_val & (dates <= uniq[int(len(uniq) * 0.6)])
    assert int(off_es.sum()) == 13_553
    assert int((off_es & (dates >= test_start - pd.Timedelta(days=353))).sum()) == 12_677
    assert int((off_es & (dates >= test_start - pd.Timedelta(days=370))).sum()) == 13_553

    _x_train, x_val_es, *_ = _split(replica, val_years=1, window_purge=True)
    assert int((_d(x_val_es) >= test_start - pd.Timedelta(days=370)).sum()) == 0


def test_on_expanding_window_only_grows_train(replica) -> None:
    fixed = _sizes(_split(replica, val_years=1, window_purge=True))
    grown = _sizes(_split(replica, val_years=1, window_purge=True, expanding_window=True))
    assert grown[1:] == fixed[1:]
    assert grown[0] == 26041 > fixed[0]


def test_on_expanding_window_still_satisfies_the_window_postcondition(replica, monkeypatch) -> None:
    """Expanding mode moves train_start back to the first date. The REAL post-condition
    must still run on the expanding split and pass, and both seams are measured on what
    came back, against boundaries derived from the spec, not from the trainer."""
    real = EquitiesModelTrainer._assert_window_purged
    calls: list[dict] = []

    def spy(**kw):
        calls.append(kw)
        real(**kw)

    monkeypatch.setattr(EquitiesModelTrainer, "_assert_window_purged", staticmethod(spy))
    x_train, x_val_es, x_val_cal, x_test, *_ = _split(
        replica, val_years=1, window_purge=True, expanding_window=True
    )
    assert len(calls) == 1
    assert len(calls[0]["train_dates"]) == len(x_train) == 26041

    dates = _d(replica[0])
    e = pd.Timedelta(days=370)
    test_start = dates.max() - pd.Timedelta(days=360)
    val_start = test_start - e - pd.Timedelta(days=365)
    assert _d(x_train).min() == dates.min()  # expanding: all history
    assert int((_d(x_train) >= val_start - e).sum()) == 0
    for frame in (x_val_es, x_val_cal):
        assert int((_d(frame) >= test_start - e).sum()) == 0
        assert _d(frame).min() >= val_start
    assert _d(x_test).min() >= test_start


# --------------------------------------------------------------------------- #
#  Long horizons: above the measured h=252 the window purge refuses            #
# --------------------------------------------------------------------------- #

# The refusal's opening, pinned verbatim (the rest names the measurement).
_ABOVE = "window_purge refuses target_horizon_days={h}: its embargo is measured only up to h=252"


@pytest.mark.parametrize("horizon", [253, 260, 504])
def test_on_a_horizon_above_252_refuses_the_split(replica, horizon) -> None:
    """370 is the longest label window measured at h=252. Above it the span is
    unmeasured, and 370 scaled by h was measured SHORT (h=260: a 383-day span against
    ceil(260*370/252) = 382, so a kept row's label closed ON test_start). The split
    refuses rather than cut with an E nothing bounds. OFF at the same geometry is
    pinned by the OFF embargo table below."""
    with pytest.raises(ValueError, match=re.escape(_ABOVE.format(h=horizon))) as exc:
        _split(replica, val_years=1, window_purge=True, target_horizon_days=horizon)
    msg = str(exc.value)
    assert "spans 370 calendar days" in msg
    assert "exceeds ceil(h*370/252) at 90 of h=1..759" in msg


def test_on_runs_the_window_postcondition_with_the_real_boundaries(replica, monkeypatch) -> None:
    """Wiring: the post-condition is ON the window path and is handed the PRE-purge
    val_cal, so a window that failed to purge cannot be rescued by the val_cal filter."""
    seen: dict = {}

    def spy(**kw):
        seen.update(kw)
        raise RuntimeError("window post-condition reached")

    monkeypatch.setattr(EquitiesModelTrainer, "_assert_window_purged", staticmethod(spy))
    with pytest.raises(RuntimeError, match="window post-condition reached"):
        _split(replica, val_years=1, window_purge=True)

    max_date = _d(replica[0]).max()
    test_start = max_date - pd.Timedelta(days=360)
    assert seen["test_start"] == test_start
    assert seen["embargo"] == pd.Timedelta(days=370)
    assert seen["val_start"] == test_start - pd.Timedelta(days=370 + 365)
    assert len(seen["train_dates"]) == 21278
    assert len(seen["val_es_dates"]) == 13552
    assert len(seen["val_cal_dates"]) == 8760
    # The label ends it checks are the rows' own, one per row, in row order.
    for seam in ("train", "val_es", "val_cal"):
        ends, dates = seen[f"{seam}_label_end"], seen[f"{seam}_dates"]
        assert len(ends) == len(dates), seam
        assert (pd.DatetimeIndex(ends) == pd.DatetimeIndex(dates) + pd.Timedelta(days=365)).all()


# --------------------------------------------------------------------------- #
#  Exact boundaries (synthetic, one row per boundary instant)                  #
# --------------------------------------------------------------------------- #


def test_on_boundaries_are_exclusive_at_both_seams() -> None:
    """A row ON a cut overlaps (its label window closes exactly on the next window's
    start) and must be dropped; one day earlier is kept. val_start itself is kept."""
    cfg = EquitiesTrainerConfig(
        **_RECIPE, val_years=1, test_months=1, train_years=3, window_purge=True
    )
    e = pd.Timedelta(days=370)
    max_date = pd.Timestamp("2025-10-06 04:00", tz="UTC")
    test_start = max_date - pd.Timedelta(days=30)
    val_end = test_start - e
    val_start = val_end - pd.Timedelta(days=365)
    train_end = val_start - e
    one = pd.Timedelta(days=1)
    val_inner = pd.date_range(val_start + 7 * one, val_end - 7 * one, freq="7D")
    stamps = pd.DatetimeIndex(
        [
            train_end - 30 * one,
            train_end - one,  # last train date kept
            train_end,  # ON the train cut: dropped
            val_start - one,  # in the train->val gap: dropped
            val_start,  # first val date kept
            *val_inner,
            val_end - one,  # last val date kept
            val_end,  # ON the val cut: dropped
            test_start - one,  # in the val->test gap: dropped
            test_start,
            max_date,
        ]
    )
    idx = pd.MultiIndex.from_product([("AAA", "BBB"), stamps], names=["ticker", "date"])
    feature_df = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    target = pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")

    x_train, x_val_es, x_val_cal, x_test, *_ = _trainer(cfg)._walk_forward_split(
        feature_df, target, label_end=_ends(feature_df)
    )
    train_d, test_d = set(_d(x_train)), set(_d(x_test))
    val_d = set(_d(x_val_es)) | set(_d(x_val_cal))
    assert train_end - one in train_d and train_end not in train_d
    assert val_start - one not in train_d | val_d
    assert val_start in val_d
    assert val_end - one in val_d and val_end not in val_d
    assert test_start - one not in val_d | test_d
    assert test_start in test_d


# --------------------------------------------------------------------------- #
#  Refusals name the window, and OFF's refusals are unchanged                  #
# --------------------------------------------------------------------------- #


def _frame(stamps: pd.DatetimeIndex) -> tuple[pd.DataFrame, pd.Series]:
    idx = pd.MultiIndex.from_product([("AAA", "BBB"), stamps], names=["ticker", "date"])
    feature_df = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    return feature_df, pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")


def _split_frame(cfg: EquitiesTrainerConfig, stamps: pd.DatetimeIndex):
    feature_df, target = _frame(stamps)
    return _trainer(cfg)._walk_forward_split(feature_df, target, label_end=_ends(feature_df))


def _bounds(test_months: int = 1, val_years: int = 1):
    max_date = pd.Timestamp("2025-10-06 04:00", tz="UTC")
    test_start = max_date - pd.Timedelta(days=30 * test_months)
    val_end = test_start - pd.Timedelta(days=370)
    val_start = val_end - pd.Timedelta(days=365 * val_years)
    return max_date, test_start, val_end, val_start


def test_on_an_empty_validation_window_names_the_window() -> None:
    """Data before val_start - E and in test, none in [val_start, val_end): the refusal
    must report the window the split actually looked in, not OFF's [val_start, test_start)."""
    max_date, test_start, val_end, val_start = _bounds()
    stamps = pd.DatetimeIndex(
        [
            val_start - pd.Timedelta(days=400),
            val_start - pd.Timedelta(days=380),
            val_end + pd.Timedelta(days=10),  # in the val->test gap: no validation row
            test_start,
            max_date,
        ]
    )
    cfg = EquitiesTrainerConfig(**_RECIPE, val_years=1, test_months=1, window_purge=True)
    with pytest.raises(ValueError) as exc:
        _split_frame(cfg, stamps)
    msg = str(exc.value)
    assert "Validation set is empty under window_purge_v1" in msg
    assert f"[{val_start.isoformat()}, {val_end.isoformat()})" in msg
    assert "370 days before test_start" in msg
    assert "Need data between" not in msg  # OFF's wording, OFF's window


def test_on_an_empty_valcal_refusal_carries_the_split_and_off_does_not() -> None:
    """2 unique validation dates -> the 60/40 cut leaves val_cal empty and the split
    refuses. Under the window purge the refusal's geometry names the split; OFF's
    refusal text is today's, byte for byte (no split_algorithm suffix)."""
    max_date, test_start, val_end, val_start = _bounds()
    stamps = pd.DatetimeIndex(
        [
            val_start - pd.Timedelta(days=400),
            val_start - pd.Timedelta(days=380),
            val_start,
            val_start + pd.Timedelta(days=1),
            test_start,
            max_date,
        ]
    )
    on = EquitiesTrainerConfig(**_RECIPE, val_years=1, test_months=1, window_purge=True)
    with pytest.raises(PurgeInfeasibleError, match="EMPTY before") as exc:
        _split_frame(on, stamps)
    assert str(exc.value).endswith(
        "Geometry: target_horizon_days=252 (embargo=370d), val_years=1, test_months=1. "
        "split_algorithm=window_purge_v1. Refusing to return an empty calibration set."
    )

    # OFF, same shape: two val dates inside OFF's own window [test_start - 365, test_start).
    off_val_start = test_start - pd.Timedelta(days=365)
    off_stamps = pd.DatetimeIndex(
        [
            off_val_start - pd.Timedelta(days=400),
            off_val_start - pd.Timedelta(days=380),
            off_val_start,
            off_val_start + pd.Timedelta(days=1),
            test_start,
            max_date,
        ]
    )
    off = EquitiesTrainerConfig(**_RECIPE, val_years=1, test_months=1)
    with pytest.raises(PurgeInfeasibleError, match="EMPTY before") as exc:
        _split_frame(off, off_stamps)
    assert str(exc.value).endswith(
        "Geometry: target_horizon_days=252 (embargo=353d), val_years=1, test_months=1. "
        "Refusing to return an empty calibration set."
    )


# --------------------------------------------------------------------------- #
#  The embargo floor                                                           #
# --------------------------------------------------------------------------- #


def test_the_floor_is_the_measured_h252_label_window() -> None:
    assert WINDOW_PURGE_MIN_EMBARGO_DAYS == 370
    assert WINDOW_PURGE_MEASURED_HORIZON_DAYS == 252


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param({"target_horizon_days": 252}, 353, id="off_h252_formula"),
        pytest.param({"target_horizon_days": 252, "window_purge": True}, 370, id="on_floor"),
        pytest.param({"target_horizon_days": 21, "window_purge": True}, 370, id="on_short_h"),
        pytest.param(
            {"target_horizon_days": 252, "window_purge": True, "purge_embargo_days": 370},
            370,
            id="on_explicit_at_floor",
        ),
        pytest.param(
            {"target_horizon_days": 252, "window_purge": True, "purge_embargo_days": 400},
            400,
            id="on_explicit_above",
        ),
        pytest.param(
            {"target_horizon_days": 252, "purge_embargo_days": 100}, 100, id="off_explicit_below"
        ),
    ],
)
def test_effective_embargo(overrides, expected) -> None:
    assert _trainer(EquitiesTrainerConfig(**overrides))._purge_embargo_calendar_days() == expected


# h -> effective embargo in calendar days. OFF is today's formula (h*7+4)//5,
# unchanged at every h, including above 252.
OFF_EMBARGO_TABLE: dict[int, int] = {21: 30, 63: 89, 126: 177, 252: 353, 260: 364, 504: 706}
# ON with purge_embargo_days unset is max(formula, 370) = 370 at every h <= 252: the
# longest 252-bar span on gmk's SPY calendar. It is the structural cut, not a bound on
# every ticker's label (gmk's MTD spans 371 days); the per-row label-end purge is.
ON_EMBARGO_TABLE: dict[int, int] = {1: 370, 21: 370, 63: 370, 126: 370, 251: 370, 252: 370}


@pytest.mark.parametrize("horizon", sorted(OFF_EMBARGO_TABLE))
def test_effective_embargo_table_off(horizon) -> None:
    cfg = EquitiesTrainerConfig(target_horizon_days=horizon, window_purge=False)
    got = _trainer(cfg)._purge_embargo_calendar_days()
    assert got == OFF_EMBARGO_TABLE[horizon]
    assert type(got) is int


@pytest.mark.parametrize("horizon", sorted(ON_EMBARGO_TABLE))
def test_effective_embargo_table_on(horizon) -> None:
    cfg = EquitiesTrainerConfig(target_horizon_days=horizon, window_purge=True)
    got = _trainer(cfg)._purge_embargo_calendar_days()
    assert got == ON_EMBARGO_TABLE[horizon]
    assert type(got) is int


@pytest.mark.parametrize("explicit", [None, 0, 370, 740, 2000])
@pytest.mark.parametrize("horizon", [253, 260, 504])
def test_on_a_horizon_above_252_is_refused_whatever_the_embargo(horizon, explicit) -> None:
    """Unmeasured is unmeasured: an explicit embargo, however long, does not make a
    label window above h=252 measured. (740 was fold-1's ceil(504*370/252).)"""
    cfg = EquitiesTrainerConfig(
        target_horizon_days=horizon, window_purge=True, purge_embargo_days=explicit
    )
    with pytest.raises(ValueError, match=re.escape(_ABOVE.format(h=horizon))):
        _trainer(cfg)._purge_embargo_calendar_days()


@pytest.mark.parametrize("explicit", [0, 353, 369])
@pytest.mark.parametrize("horizon", [21, 252])
def test_on_an_explicit_embargo_below_the_floor_is_refused(horizon, explicit) -> None:
    cfg = EquitiesTrainerConfig(
        target_horizon_days=horizon, window_purge=True, purge_embargo_days=explicit
    )
    with pytest.raises(ValueError, match=r"window_purge requires purge_embargo_days >= 370 "):
        _trainer(cfg)._purge_embargo_calendar_days()


# --------------------------------------------------------------------------- #
#  The post-condition itself                                                   #
# --------------------------------------------------------------------------- #

_TS = pd.Timestamp("2024-10-11 04:00", tz="UTC")  # test_start
_E = pd.Timedelta(days=370)
_VS = _TS - _E - pd.Timedelta(days=365)  # val_start


_YEAR = pd.Timedelta(days=365)


def _check(train=(), val_es=(), val_cal=(), *, train_end=None, val_es_end=None, val_cal_end=None):
    """Label ends default to date + 365 days (inside E), so a date-only case is
    decided by the date check; pass ``*_end`` to set label ends explicitly."""

    def _idx(xs):
        return pd.DatetimeIndex(list(xs), tz="UTC")

    def _end(dates, ends):
        return _idx(ends) if ends is not None else _idx(dates) + _YEAR

    EquitiesModelTrainer._assert_window_purged(
        train_dates=_idx(train),
        val_es_dates=_idx(val_es),
        val_cal_dates=_idx(val_cal),
        train_label_end=_end(train, train_end),
        val_es_label_end=_end(val_es, val_es_end),
        val_cal_label_end=_end(val_cal, val_cal_end),
        val_start=_VS,
        test_start=_TS,
        embargo=_E,
    )


def test_postcondition_accepts_a_clean_split_up_to_one_nanosecond() -> None:
    ns = pd.Timedelta(nanoseconds=1)
    _check(train=[_VS - _E - ns], val_es=[_VS, _TS - _E - ns], val_cal=[_TS - _E - ns])


@pytest.mark.parametrize(
    ("kw", "seam"),
    [
        pytest.param({"val_es": [_VS, _TS - _E]}, "val_es", id="val_es_on_cut"),
        pytest.param({"val_cal": [_TS - _E]}, "val_cal", id="val_cal_on_cut"),
        pytest.param({"val_cal": [_TS - pd.Timedelta(days=1)]}, "val_cal", id="val_cal_deep"),
        pytest.param({"train": [_VS - _E]}, "train", id="train_on_cut"),
        pytest.param({"train": [_VS]}, "train", id="train_in_val"),
    ],
)
def test_postcondition_rejects_each_seam(kw, seam) -> None:
    with pytest.raises(PurgeInfeasibleError, match=rf"window purge did NOT take effect.*{seam}"):
        _check(**kw)


# --------------------------------------------------------------------------- #
#  The metadata stamp                                                          #
# --------------------------------------------------------------------------- #


def test_the_split_algorithm_names_are_the_fingerprint_contract() -> None:
    """The gate's geometry fingerprint (sibling PR) matches these exact strings."""
    assert SPLIT_ALGORITHM_VAL_CAL_PURGE == "val_cal_purge_v1"
    assert SPLIT_ALGORITHM_WINDOW_PURGE == "window_purge_v1"
    assert split_algorithm_for(EquitiesTrainerConfig()) == "val_cal_purge_v1"
    assert split_algorithm_for(EquitiesTrainerConfig(window_purge=True)) == "window_purge_v1"


class _StubBooster:
    def save_model(self, path: str) -> None:
        Path(path).write_text("{}")


@pytest.mark.parametrize(
    ("window_purge", "expected"), [(False, "val_cal_purge_v1"), (True, "window_purge_v1")]
)
def test_metadata_stamps_split_algorithm_top_level(tmp_path, window_purge, expected) -> None:
    cfg = EquitiesTrainerConfig(
        output_dir=str(tmp_path / "arm"), **_RECIPE, window_purge=window_purge
    )
    trainer = EquitiesModelTrainer(cfg)
    trainer._save_artifacts(
        classifier=_StubBooster(),
        feature_names=["a"],
        feature_importance={"a": 1.0},
        venn_abers=None,
        beta_cal=None,
        metrics={"rank_ic": 0.05, "n_periods": 3},
        boruta_result=None,
        n_features_original=1,
        training_time=1.0,
    )
    meta = json.loads((tmp_path / "arm" / "metadata.json").read_text())
    assert meta["split_algorithm"] == expected
    assert "split_algorithm" not in meta["metrics"]


def _save_metadata(trainer: EquitiesModelTrainer) -> dict:
    trainer._save_artifacts(
        classifier=_StubBooster(),
        feature_names=["a"],
        feature_importance={"a": 1.0},
        venn_abers=None,
        beta_cal=None,
        metrics={"rank_ic": 0.05, "n_periods": 3},
        boruta_result=None,
        n_features_original=1,
        training_time=1.0,
    )
    return json.loads((trainer.output_dir / "metadata.json").read_text())


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        # OFF at h=252: today's formula value, 353.
        pytest.param({}, ("val_cal_purge_v1", False, 353), id="off"),
        pytest.param({"window_purge": True}, ("window_purge_v1", False, 370), id="on"),
        pytest.param({"expanding_window": True}, ("val_cal_purge_v1", True, 353), id="off_exp"),
        pytest.param(
            {"window_purge": True, "expanding_window": True},
            ("window_purge_v1", True, 370),
            id="on_exp",
        ),
        pytest.param(
            {"window_purge": True, "target_horizon_days": 126},
            ("window_purge_v1", False, 370),
            id="on_h126",
        ),
        pytest.param({"target_horizon_days": 504}, ("val_cal_purge_v1", False, 706), id="off_h504"),
        pytest.param({"purge_embargo_days": 100}, ("val_cal_purge_v1", False, 100), id="off_e100"),
    ],
)
def test_metadata_stamps_the_split_geometry_top_level(tmp_path, overrides, expected) -> None:
    """The gate's geometry fingerprint (#2562) reads `split_algorithm`, `expanding_window`
    and `purge_embargo_days_effective` top-level, in BOTH modes: one val_years names a
    different split under expanding mode or another embargo."""
    cfg = EquitiesTrainerConfig(output_dir=str(tmp_path / "arm"), **{**_RECIPE, **overrides})
    meta = _save_metadata(EquitiesModelTrainer(cfg))
    got = (meta["split_algorithm"], meta["expanding_window"], meta["purge_embargo_days_effective"])
    assert got == expected
    assert type(meta["expanding_window"]) is bool
    assert type(meta["purge_embargo_days_effective"]) is int
    for key in ("expanding_window", "purge_embargo_days_effective"):
        assert key not in meta["metrics"], key


@pytest.mark.parametrize("horizon", [253, 504])
def test_metadata_stamp_refuses_a_horizon_above_252(tmp_path, horizon) -> None:
    """The stamp computes E through the same function, so it cannot stamp an E the
    split would have refused: no metadata.json is written."""
    cfg = EquitiesTrainerConfig(
        output_dir=str(tmp_path / "arm"),
        **{**_RECIPE, "target_horizon_days": horizon},
        window_purge=True,
    )
    with pytest.raises(ValueError, match=re.escape(_ABOVE.format(h=horizon))):
        _save_metadata(EquitiesModelTrainer(cfg))
    assert not (tmp_path / "arm" / "metadata.json").exists()


def test_cpcv_folds_purge_with_the_floor_and_refuse_above_252(monkeypatch) -> None:
    """The PBO CPCV folds read E from the same function: 370 at h=252 ON, and a
    refusal above 252 before any fold is built."""
    import sibyl.domains.shared.cpcv as cpcv

    seen: dict = {}

    class _Built(Exception):
        pass

    class _Splitter:
        def __init__(self, **kw) -> None:
            seen.update(kw)
            raise _Built

    monkeypatch.setattr(cpcv, "CPCVSplitter", _Splitter)
    x, y = _frame(pd.date_range("2020-01-06", periods=10, freq="7D", tz="UTC"))
    on = EquitiesTrainerConfig(**_RECIPE, window_purge=True)
    with pytest.raises(_Built):
        _trainer(on)._compute_pbo(None, x, y, ["feat"])
    assert seen["purge_timedelta"] == np.timedelta64(370, "D")

    seen.clear()
    above = EquitiesTrainerConfig(**{**_RECIPE, "target_horizon_days": 260}, window_purge=True)
    with pytest.raises(ValueError, match=re.escape(_ABOVE.format(h=260))):
        _trainer(above)._compute_pbo(None, x, y, ["feat"])
    assert seen == {}


@pytest.mark.parametrize(
    ("overrides", "embargo"),
    [
        pytest.param({"val_years": 3}, 353, id="off_vy3"),
        pytest.param({"val_years": 1, "window_purge": True}, 370, id="on_vy1"),
        pytest.param(
            {"val_years": 1, "window_purge": True, "expanding_window": True}, 370, id="on_vy1_exp"
        ),
    ],
)
def test_the_stamped_embargo_is_the_one_the_split_used(
    replica, tmp_path, monkeypatch, overrides, embargo
) -> None:
    """Every embargo the split computed equals the stamp, on one trainer, in both modes."""
    real = EquitiesModelTrainer._purge_embargo_calendar_days
    seen: list[int] = []

    def spy(self) -> int:
        value = real(self)
        seen.append(value)
        return value

    monkeypatch.setattr(EquitiesModelTrainer, "_purge_embargo_calendar_days", spy)
    cfg = EquitiesTrainerConfig(output_dir=str(tmp_path / "arm"), **{**_RECIPE, **overrides})
    trainer = EquitiesModelTrainer(cfg)
    trainer._walk_forward_split(*replica, label_end=_ends(replica[0]))
    assert seen and set(seen) == {embargo}, seen
    meta = _save_metadata(trainer)
    assert meta["purge_embargo_days_effective"] == embargo
    assert meta["expanding_window"] is cfg.expanding_window


def test_the_split_branch_the_floor_and_the_stamp_read_one_selector() -> None:
    """The stamp cannot drift from the split that ran: the split branch, the embargo
    floor and the metadata stamp all go through ``split_algorithm_for``. The only other
    read of the flag is the multi-horizon sibling carry, which copies it."""
    src = Path(tr.__file__).read_text()
    readers = sorted(re.findall(r"\b(\w+)\.window_purge\b", src))
    assert readers == ["cfg", "config"], readers  # sibling carry; the selector itself
    assert "window_purge=cfg.window_purge" in src
    # def + floor + split branch + metadata stamp + the ON-only label-end stamp + the
    # up-front multi-horizon refusal + the build's effective label end and its factor
    # window (fold-4)
    assert src.count("split_algorithm_for(") == 8


# --------------------------------------------------------------------------- #
#  Multi-horizon siblings carry the split                                      #
# --------------------------------------------------------------------------- #


def test_multi_horizon_siblings_inherit_window_purge(monkeypatch, tmp_path) -> None:
    """Same shape as #2531's val_years carry: a window_purge parent whose 252d sibling
    trained on the default split would refuse at vy1 and the sibling loop swallows it."""
    seen: list[bool] = []

    class _Sibling:
        def __init__(self, config) -> None:
            seen.append(config.window_purge)

        def train(self):
            return {"rank_ic": 0.0}

    parent = EquitiesTrainerConfig(
        output_dir=str(tmp_path),
        target_horizon_days=126,
        val_years=1,
        window_purge=True,
        multi_horizon_set=(21, 252),
    )
    trainer = object.__new__(EquitiesModelTrainer)
    trainer.config = parent
    monkeypatch.setattr(tr, "EquitiesModelTrainer", _Sibling)
    trainer._train_multi_horizon_siblings(store=None, universe=None, tickers=None)
    assert seen == [True, True], seen


# --------------------------------------------------------------------------- #
#  Fold-3: the per-row label-end purge                                         #
# --------------------------------------------------------------------------- #
#
# Labels are built per ticker over the ticker's OWN rows (`closes.shift(-horizon)`), so
# a row's label closes `horizon` bars later on THAT ticker. On gmk's live store (all 455
# tickers, bars 2020-07..2026-10-14) the longest 252-bar span is 371 days, for MTD only
# (8 start dates), against E = 370: an MTD row kept by the E cut can carry a label that
# closes ON the next window's start. Only each row's own label end can see that.


def _one_row_split(cfg, *, train_label_end_at=None, val_label_end_at=None):
    """Synthetic ON geometry (tm=1, vy=1): one train row kept by E at val_start - E - 7d
    and one val row kept by E at val_end - 7d, both on ticker MTD. Their label ends are
    set explicitly; every other row's label end is date + 365d (clean)."""
    max_date, test_start, val_end, val_start = _bounds()
    seven = pd.Timedelta(days=7)
    train_row, val_row = val_start - _E - seven, val_end - seven
    stamps = (
        pd.DatetimeIndex(
            [
                val_start - _E - pd.Timedelta(days=60),
                train_row,
                *pd.date_range(val_start, val_end - pd.Timedelta(days=1), freq="7D"),
                val_row,
                test_start,
                max_date,
            ]
        )
        .unique()
        .sort_values()
    )
    idx = pd.MultiIndex.from_product([("AAA", "MTD"), stamps], names=["ticker", "date"])
    feature_df = pd.DataFrame({"feat": np.arange(len(idx), dtype=float)}, index=idx)
    target = pd.Series(np.zeros(len(idx)), index=idx, name="fwd_return")
    ends = _ends(feature_df)
    if train_label_end_at is not None:
        ends.loc[("MTD", train_row)] = train_label_end_at
    if val_label_end_at is not None:
        ends.loc[("MTD", val_row)] = val_label_end_at
    trainer = _trainer(cfg)
    out = trainer._walk_forward_split(feature_df, target, label_end=ends)
    return trainer, out, train_row, val_row, val_start, test_start


def _has(frame: pd.DataFrame, ticker: str, when: pd.Timestamp) -> bool:
    return (ticker, when) in set(frame.index)


_ON1 = {"val_years": 1, "test_months": 1, "window_purge": True}


@pytest.mark.parametrize(
    ("offset", "kept"),
    [
        pytest.param(pd.Timedelta(0), False, id="label_closes_ON_the_boundary"),
        pytest.param(pd.Timedelta(days=1), False, id="label_closes_after"),
        pytest.param(-pd.Timedelta(nanoseconds=1), True, id="one_ns_before_is_kept"),
    ],
)
def test_on_a_train_label_reaching_val_start_is_purged(offset, kept) -> None:
    cfg = EquitiesTrainerConfig(**_RECIPE, **_ON1)
    _bounds_val_start = _bounds()[3]
    trainer, out, train_row, _v, val_start, _t = _one_row_split(
        cfg, train_label_end_at=_bounds_val_start + offset
    )
    assert val_start == _bounds_val_start
    x_train = out[0]
    assert _has(x_train, "AAA", train_row)  # same date, clean label: kept by both cuts
    assert _has(x_train, "MTD", train_row) is kept
    assert trainer._window_purge_label_end_dropped == {"train": int(not kept), "val": 0}


@pytest.mark.parametrize(
    ("offset", "kept"),
    [
        pytest.param(pd.Timedelta(0), False, id="label_closes_ON_test_start"),
        pytest.param(pd.Timedelta(days=1), False, id="label_closes_after"),
        pytest.param(-pd.Timedelta(nanoseconds=1), True, id="one_ns_before_is_kept"),
    ],
)
def test_on_a_val_label_reaching_test_start_is_purged(offset, kept) -> None:
    cfg = EquitiesTrainerConfig(**_RECIPE, **_ON1)
    test_start = _bounds()[1]
    trainer, out, _tr, val_row, _vs, ts = _one_row_split(cfg, val_label_end_at=test_start + offset)
    assert ts == test_start
    _x_train, x_val_es, x_val_cal, *_ = out
    in_val = _has(x_val_es, "MTD", val_row) or _has(x_val_cal, "MTD", val_row)
    assert _has(x_val_cal, "AAA", val_row)  # the last val date sits in val_cal
    assert in_val is kept
    assert trainer._window_purge_label_end_dropped == {"train": 0, "val": int(not kept)}


def test_the_label_end_boundaries_are_not_swapped() -> None:
    """A train label closing between val_start and test_start is a train leak (it reads
    validation prices), and a val label closing before test_start is clean."""
    cfg = EquitiesTrainerConfig(**_RECIPE, **_ON1)
    _md, test_start, _ve, val_start = _bounds()
    between = val_start + pd.Timedelta(days=30)
    assert between < test_start
    trainer, out, train_row, val_row, *_ = _one_row_split(
        cfg, train_label_end_at=between, val_label_end_at=between
    )
    assert not _has(out[0], "MTD", train_row)
    assert _has(out[2], "MTD", val_row)
    assert trainer._window_purge_label_end_dropped == {"train": 1, "val": 0}


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"val_years": 3}, id="vy3"),
        pytest.param({"val_years": 3, "expanding_window": True}, id="vy3_exp"),
        pytest.param({"val_years": 3, "test_months": 6}, id="vy3_tm6"),
        pytest.param({"val_years": 3, "purge_embargo_days": 370}, id="vy3_e370"),
    ],
)
def test_off_rows_are_identical_with_any_label_end(replica, overrides) -> None:
    """OFF on the replica: no label_end, a clean one and one that leaks EVERY row return
    the same rows in the same order (the sizes are pinned by the OFF table above)."""
    feature_df, target = replica
    cfg = EquitiesTrainerConfig(**{**_RECIPE, **overrides})
    base = _trainer(cfg)._walk_forward_split(feature_df, target)
    for days in (365, 5000):
        t = _trainer(cfg)
        got = t._walk_forward_split(feature_df, target, label_end=_ends(feature_df, days))
        for a, b in zip(base, got, strict=True):
            assert a.index.equals(b.index)
        assert not hasattr(t, "_window_purge_label_end_dropped")


def test_on_replica_drops_nothing_beyond_e_when_labels_close_inside_e(replica) -> None:
    """At date + 365 (a full-calendar ticker) the E cut already cleans every label, so
    the per-row purge removes 0 rows and the pinned ON sizes are the E cut's."""
    feature_df, target = replica
    t = _trainer(EquitiesTrainerConfig(**_RECIPE, val_years=1, window_purge=True))
    out = t._walk_forward_split(feature_df, target, label_end=_ends(feature_df))
    assert _sizes(out) == WINDOW_SIZES[(12, 1)]
    assert t._window_purge_label_end_dropped == {"train": 0, "val": 0}


def test_on_replica_with_one_extra_day_of_span_drops_exactly_the_rows_that_reach() -> None:
    """Every label at date + 371 days (gmk's MTD span): the rows on the last sampled date
    before each E cut whose label then reaches the boundary are dropped, and only they."""
    max_date, test_start, val_end, val_start = _bounds()
    stamps = pd.date_range(val_start - _E - pd.Timedelta(days=400), max_date, freq="D")
    feature_df, target = _frame(stamps)
    cfg = EquitiesTrainerConfig(**_RECIPE, val_years=1, test_months=1, window_purge=True)
    t = _trainer(cfg)
    x_train, x_val_es, x_val_cal, *_ = t._walk_forward_split(
        feature_df, target, label_end=_ends(feature_df, 371)
    )
    # Daily stamps. The E cut keeps date < boundary - 370d; the label reaches the
    # boundary when date >= boundary - 371d. So exactly one kept date per seam leaks,
    # boundary - 371d, on each of the 2 tickers.
    assert t._window_purge_label_end_dropped == {"train": 2, "val": 2}
    assert _d(x_train).max() == val_start - pd.Timedelta(days=372)
    assert max(_d(x_val_es).max(), _d(x_val_cal).max()) == test_start - pd.Timedelta(days=372)


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param("none", id="missing"),
        pytest.param("nat", id="a_NaT_row"),
        pytest.param("short", id="a_row_absent"),
        pytest.param("dup", id="duplicate_key"),
    ],
)
def test_on_refuses_without_a_label_end_for_every_row(replica, bad) -> None:
    feature_df, target = replica
    ends = _ends(feature_df)
    if bad == "none":
        ends = None
    elif bad == "nat":
        ends.iloc[5] = pd.NaT
    elif bad == "short":
        ends = ends.iloc[1:]
    else:
        ends = pd.concat([ends, ends.iloc[:1]])
    cfg = EquitiesTrainerConfig(**_RECIPE, val_years=1, window_purge=True)
    with pytest.raises(PurgeInfeasibleError, match="window_purge_v1"):
        _trainer(cfg)._walk_forward_split(feature_df, target, label_end=ends)


# The post-condition's label-end half: dates clean by E, label ends not.


@pytest.mark.parametrize(
    ("kw", "seam"),
    [
        pytest.param({"train": [_VS - _E - _YEAR], "train_end": [_VS]}, "train", id="train_on"),
        pytest.param({"val_es": [_VS], "val_es_end": [_TS]}, "val_es", id="val_es_on_test_start"),
        pytest.param(
            {"val_cal": [_VS], "val_cal_end": [_TS + _YEAR]}, "val_cal", id="val_cal_after"
        ),
    ],
)
def test_postcondition_rejects_a_label_that_outruns_e(kw, seam) -> None:
    with pytest.raises(
        PurgeInfeasibleError,
        match=rf"window purge did NOT take effect on {seam}: 1/1 rows carry a label",
    ):
        _check(**kw)


def test_postcondition_accepts_label_ends_up_to_one_nanosecond() -> None:
    ns = pd.Timedelta(nanoseconds=1)
    _check(
        train=[_VS - _E - _YEAR],
        train_end=[_VS - ns],
        val_es=[_VS],
        val_es_end=[_TS - ns],
        val_cal=[_VS],
        val_cal_end=[_TS - ns],
    )


@pytest.mark.parametrize(
    "kw",
    [
        pytest.param({"train": [_VS - _E - _YEAR], "train_end": [pd.NaT]}, id="nat"),
        pytest.param({"val_es": [_VS, _VS], "val_es_end": [_VS]}, id="length"),
    ],
)
def test_postcondition_fails_closed_on_an_unknown_label_end(kw) -> None:
    with pytest.raises(PurgeInfeasibleError, match="window purge cannot verify"):
        _check(**kw)


def test_metadata_label_end_stamp_is_on_only(tmp_path, replica) -> None:
    """ON stamps the per-row purge count (None before any split ran); OFF's metadata
    keys are unchanged: the key is absent."""
    on = EquitiesTrainerConfig(output_dir=str(tmp_path / "on"), **_RECIPE, window_purge=True)
    assert _save_metadata(EquitiesModelTrainer(on))["window_purge_label_end_dropped"] is None

    trainer = EquitiesModelTrainer(
        EquitiesTrainerConfig(
            output_dir=str(tmp_path / "on2"), **_RECIPE, val_years=1, window_purge=True
        )
    )
    feature_df, target = replica
    trainer._walk_forward_split(feature_df, target, label_end=_ends(feature_df, 371))
    stamped = _save_metadata(trainer)["window_purge_label_end_dropped"]
    assert stamped == trainer._window_purge_label_end_dropped
    assert set(stamped) == {"train", "val"} and all(type(v) is int for v in stamped.values())

    off_trainer = EquitiesModelTrainer(
        EquitiesTrainerConfig(output_dir=str(tmp_path / "off"), **_RECIPE, val_years=3)
    )
    off_trainer._walk_forward_split(feature_df, target, label_end=_ends(feature_df, 5000))
    assert "window_purge_label_end_dropped" not in _save_metadata(off_trainer)


def test_the_label_end_count_is_not_split_geometry() -> None:
    """The gate's fingerprint reads split geometry only; the count is not part of it."""
    from sibyl.autopilot import equities_gate

    assert "window_purge_label_end_dropped" not in equities_gate.SPLIT_GEOMETRY_FIELDS


# --------------------------------------------------------------------------- #
#  Fold-3: label_end is built per ticker and never becomes a feature           #
# --------------------------------------------------------------------------- #


class _Store:
    def __init__(self, bars: dict[str, pd.DatetimeIndex]) -> None:
        self._bars = bars

    def load_prices(self, ticker: str) -> pd.DataFrame:
        d = self._bars[ticker]
        return pd.DataFrame({"date": d, "close": np.linspace(10.0, 20.0, len(d))})


class _Universe:
    sector_map: dict[str, str] = {}

    def __init__(self, tickers: list[str], sector_map: dict[str, str] | None = None) -> None:
        self._tickers = tickers
        if sector_map is not None:
            self.sector_map = dict(sector_map)

    def get_tickers(self) -> list[str]:
        return list(self._tickers)


def _gappy_bars() -> dict[str, pd.DatetimeIndex]:
    """FULL trades every weekday; MTD misses 30 weekdays in every 126, so every one of
    its 252-bar labels spans a gap and closes ~40 calendar days later than FULL's."""
    days = pd.bdate_range("2014-01-01", "2025-10-06")
    keep = np.array([(i % 126) >= 30 for i in range(len(days))])
    return {"FULL": days, "MTD": days[keep]}


@pytest.fixture(scope="module")
def gappy_panel():
    import sibyl.domains.equities.equity_feature_assembly as efa
    import sibyl.learning.feature_injection as fi

    class _Injected:
        injected: list[str] = []

    mp = pytest.MonkeyPatch()
    mp.setattr(efa, "build_shared_context", lambda store, config: {})
    mp.setattr(efa, "build_peer_context", lambda store, tickers: {})
    mp.setattr(efa, "load_ticker_frames", lambda store, ticker: {})
    mp.setattr(efa, "flush_gkx_failure_summary", lambda: None)
    mp.setattr(efa, "build_feature_row", lambda *a, **k: {"f1": 1.0, "f2": 2.0})
    mp.setattr(fi, "inject_adopted_features", lambda df, domain: (df, _Injected()))
    try:
        bars = _gappy_bars()
        cfg = EquitiesTrainerConfig(mode="binary", target_horizon_days=252)
        trainer = EquitiesModelTrainer(cfg)
        feature_df, target = trainer._build_feature_matrix(_Store(bars), _Universe(sorted(bars)))
    finally:
        mp.undo()
    return bars, feature_df, target, trainer._label_end


def test_label_end_is_the_bar_horizon_rows_ahead_on_the_rows_own_ticker(gappy_panel) -> None:
    bars, feature_df, _target, label_end = gappy_panel
    assert label_end.index.equals(feature_df.index)
    assert label_end.notna().all()
    for ticker in ("FULL", "MTD"):
        own = pd.DatetimeIndex(bars[ticker]).tz_localize("UTC")
        rows = label_end.xs(ticker, level="ticker")
        pos = own.get_indexer(rows.index)
        assert (pos >= 0).all()
        assert (pd.DatetimeIndex(rows.to_numpy()) == own[pos + 252]).all(), ticker
    spans = pd.DatetimeIndex(label_end.to_numpy()) - feature_df.index.get_level_values("date")
    by = pd.Series(spans.days, index=feature_df.index).groupby(level="ticker").max()
    assert by["FULL"] <= 370 < by["MTD"]


def test_label_end_never_becomes_a_feature(gappy_panel) -> None:
    from sibyl.domains.equities.trainer import NON_FEATURE_COLUMNS

    _bars, feature_df, target, label_end = gappy_panel
    assert {"label_end", "_label_end"} <= NON_FEATURE_COLUMNS
    assert sorted(feature_df.columns) == sorted(
        ["f1", "f2", *(f"sr_{b}" for b in EquitiesModelTrainer.SECTOR_RELATIVE_BASES)]
    )
    cfg = EquitiesTrainerConfig(mode="binary", target_horizon_days=252, val_years=3)
    on = EquitiesTrainerConfig(**{**cfg.__dict__, "window_purge": True})
    for c in (cfg, on):
        out = _trainer(c)._walk_forward_split(feature_df, target, label_end=label_end)
        for frame in out[:4]:
            # The trainer's feature list is list(X_train.columns) (Step 5a).
            assert not {"label_end", "_label_end"} & set(frame.columns)
            assert list(frame.columns) == list(feature_df.columns)


@pytest.mark.parametrize("val_years", [1, 3])
def test_a_gappy_ticker_crossing_a_seam_off_kept_on_purged(gappy_panel, val_years) -> None:
    """The fold-3 case end to end: MTD's labels outrun E. OFF keeps its crossing rows
    exactly as before; ON drops them at both seams, and only MTD's."""
    _bars, feature_df, target, label_end = gappy_panel
    dates = feature_df.index.get_level_values("date")
    test_start = dates.max() - pd.Timedelta(days=360)
    val_start = test_start - _E - pd.Timedelta(days=365 * val_years)
    ends = pd.DatetimeIndex(label_end.to_numpy())
    tick = feature_df.index.get_level_values("ticker")

    on_cfg = EquitiesTrainerConfig(
        mode="binary", target_horizon_days=252, val_years=val_years, window_purge=True
    )
    t = _trainer(on_cfg)
    x_train, x_val_es, x_val_cal, *_ = t._walk_forward_split(
        feature_df, target, label_end=label_end
    )
    # Rows the E cut keeps whose own label reaches the next window.
    cross_train = (dates < val_start - _E) & (dates >= val_start - pd.Timedelta(days=730))
    cross_train &= ends >= val_start
    cross_val = (dates >= val_start) & (dates < test_start - _E) & (ends >= test_start)
    assert cross_train.sum() > 0 and cross_val.sum() > 0
    assert set(tick[cross_train]) == {"MTD"} and set(tick[cross_val]) == {"MTD"}
    assert t._window_purge_label_end_dropped == {
        "train": int(cross_train.sum()),
        "val": int(cross_val.sum()),
    }
    on_kept = set(x_train.index) | set(x_val_es.index) | set(x_val_cal.index)
    leaked = set(feature_df.index[cross_train]) | set(feature_df.index[cross_val])
    assert not on_kept & leaked

    if val_years == 3:  # OFF refuses at vy1 (pinned above); vy3 is today's run
        off_cfg = EquitiesTrainerConfig(mode="binary", target_horizon_days=252, val_years=3)
        off = _trainer(off_cfg)._walk_forward_split(feature_df, target, label_end=label_end)
        base = _trainer(off_cfg)._walk_forward_split(feature_df, target)
        for a, b in zip(off, base, strict=True):
            assert a.index.equals(b.index)
        off_dates = _d(off[0])
        off_ends = pd.DatetimeIndex(label_end.reindex(off[0].index).to_numpy())
        off_val_start = dates.max() - pd.Timedelta(days=360) - pd.Timedelta(days=365 * 3)
        # OFF still keeps MTD train rows whose label reads validation prices.
        assert int((off_ends >= off_val_start).sum()) > 0
        assert off_dates.max() < off_val_start


# --------------------------------------------------------------------------- #
#  Fold-3: a multi-horizon sibling above 252 is refused before any training    #
# --------------------------------------------------------------------------- #


class _ReachedStore(Exception):
    pass


def _train_until_the_store(monkeypatch, **overrides) -> None:
    import sibyl.domains.equities.data.store as store_mod

    def reached(*_a, **_k):
        raise _ReachedStore

    monkeypatch.setattr(store_mod, "EquityDataStore", reached)
    cfg = EquitiesTrainerConfig(**{**_RECIPE, "multi_horizon": True, **overrides})
    EquitiesModelTrainer(cfg).train()


@pytest.mark.parametrize("siblings", [(21, 253), (63, 504), (253,)])
def test_train_refuses_a_sibling_above_252_before_loading_data(monkeypatch, siblings) -> None:
    with pytest.raises(ValueError, match=r"window_purge refuses multi_horizon_set horizons"):
        _train_until_the_store(monkeypatch, window_purge=True, multi_horizon_set=siblings)


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"window_purge": True, "multi_horizon_set": (21, 252)}, id="on_252"),
        pytest.param({"window_purge": False, "multi_horizon_set": (21, 504)}, id="off_504"),
        pytest.param(
            {"window_purge": True, "multi_horizon": False, "multi_horizon_set": (504,)},
            id="on_set_unused",
        ),
    ],
)
def test_train_accepts_siblings_it_can_purge(monkeypatch, overrides) -> None:
    with pytest.raises(_ReachedStore):
        _train_until_the_store(monkeypatch, **overrides)


# --------------------------------------------------------------------------- #
#  Fold-4: the purge reads the EFFECTIVE label end (per-date max)              #
# --------------------------------------------------------------------------- #
#
# Every equities target is formed per DATE across the cross-section, on the full
# panel, before the split (`build_regression_target`: per-date sector median, winsor
# quantiles and percentile rank; binary: the per-date median). So a kept row's TARGET
# reads its same-date peers' labels, and a peer whose label outruns E (gmk's MTD) leaks
# into it through the transform even when the row's own label closes in time. Fold-3
# purged on the own label end only: on the panel below, changing only MTD's closes
# dated >= val_start moved 13 of 186 kept cross_sectional train targets.


def _xs_bars() -> dict[str, pd.DatetimeIndex]:
    """A, B and C trade every weekday; MTD misses 30 weekdays in every 126 (its 252-bar
    labels outrun E). Tz-aware UTC bars, as the price store serves them."""
    days = pd.bdate_range("2014-01-01", "2025-10-06", tz="UTC")
    keep = np.array([(i % 126) >= 30 for i in range(len(days))])
    return {"A": days, "B": days, "C": days, "MTD": days[keep]}


_XS_BARS = _xs_bars()
_rng = np.random.default_rng(0)
# A distinct close per bar (a random walk), so a label read off the wrong bar is visible.
_XS_PATHS = {t: 50 * np.exp(np.cumsum(_rng.normal(0, 0.02, len(d)))) for t, d in _XS_BARS.items()}


class _PathStore:
    """Random-walk closes; optionally ``bump_ticker``'s closes dated >= ``bump_from`` x10."""

    def __init__(self, bars, paths, bump_ticker=None, bump_from=None) -> None:
        self._bars, self._paths = bars, paths
        self._bump_ticker, self._bump_from = bump_ticker, bump_from

    def load_prices(self, ticker: str) -> pd.DataFrame:
        d = self._bars[ticker]
        c = self._paths[ticker].copy()
        if ticker == self._bump_ticker and self._bump_from is not None:
            c[np.asarray(d >= self._bump_from)] *= 10.0
        return pd.DataFrame({"date": d, "close": c})


def _stub_rows(mp: pytest.MonkeyPatch) -> None:
    """Stub feature-row assembly and feature injection only, as `gappy_panel` does; the
    label, label_end and target build run for real."""
    import sibyl.domains.equities.equity_feature_assembly as efa
    import sibyl.learning.feature_injection as fi

    class _Injected:
        injected: list[str] = []

    mp.setattr(efa, "build_shared_context", lambda store, config: {})
    mp.setattr(efa, "build_peer_context", lambda store, tickers: {})
    mp.setattr(efa, "load_ticker_frames", lambda store, ticker: {})
    mp.setattr(efa, "flush_gkx_failure_summary", lambda: None)
    mp.setattr(efa, "build_feature_row", lambda *a, **k: {"f1": 1.0, "f2": 2.0})
    mp.setattr(fi, "inject_adopted_features", lambda df, domain: (df, _Injected()))


_XS_CACHE: dict = {}


def _xs_build(mode: str, *, window_purge: bool = True, bump_from=None, sector_map=None):
    """(trainer, feature_df, target) through the REAL `_build_feature_matrix` (cached)."""
    key = (
        mode,
        window_purge,
        None if bump_from is None else bump_from.isoformat(),
        None if sector_map is None else tuple(sorted(sector_map.items())),
    )
    if key not in _XS_CACHE:
        mp = pytest.MonkeyPatch()
        _stub_rows(mp)
        try:
            cfg = EquitiesTrainerConfig(
                mode=mode, target_horizon_days=252, val_years=3, window_purge=window_purge
            )
            t = EquitiesModelTrainer(cfg)
            store = _PathStore(_XS_BARS, _XS_PATHS, "MTD", bump_from)
            f, y = t._build_feature_matrix(store, _Universe(sorted(_XS_BARS), sector_map))
        finally:
            mp.undo()
        _XS_CACHE[key] = (t, f, y)
    return _XS_CACHE[key]


def _xs_bounds(trainer, feature_df):
    dates = feature_df.index.get_level_values("date")
    test_start = dates.max() - pd.Timedelta(days=trainer.config.test_months * 30)
    e = pd.Timedelta(days=trainer._purge_embargo_calendar_days())
    val_start = test_start - e - pd.Timedelta(days=365 * trainer.config.val_years)
    return val_start, test_start


def _xs_split(trainer, feature_df, target, label_end):
    t = _trainer(trainer.config)
    return t, t._walk_forward_split(feature_df, target, label_end=label_end)


# Split sectors with MTD sharing its sector with a peer (C). A per-(date, sector) max
# would then leave A's and B's ends blind to MTD, while the winsor, the rank (and, in
# binary, the median) still read MTD across sectors. MTD is NOT alone in its sector:
# a sector of one has a zero sector-neutral residual in cross_sectional mode, so MTD's
# prices would reach no target and the non-vacuity assert below would fail (measured
# with {A,B,C: X, MTD: Y}: 0 of 2106 cross_sectional targets moved at either seam).
_SPLIT_SECTORS = {"A": "X", "B": "X", "C": "Y", "MTD": "Y"}


@pytest.mark.parametrize("sectors", [None, _SPLIT_SECTORS], ids=["one_sector", "split_sectors"])
@pytest.mark.parametrize("seam", ["val_start", "test_start"])
@pytest.mark.parametrize("mode", ["cross_sectional", "binary"])
def test_on_no_kept_target_reads_a_purged_peers_prices(mode, seam, sectors) -> None:
    """THE fold-4 pin, in the review probe's shape: under ON, change ONLY MTD's closes
    dated >= the boundary, rebuild through the real target build, split again. No kept
    train row's TARGET may change (and, at test_start, no kept val row's)."""
    t0, f0, y0 = _xs_build(mode, sector_map=sectors)
    val_start, test_start = _xs_bounds(t0, f0)
    boundary = val_start if seam == "val_start" else test_start
    t1, f1, y1 = _xs_build(mode, bump_from=boundary, sector_map=sectors)
    assert f0.equals(f1)  # the feature rows are stubbed: only labels move in this harness
    # Not vacuous: the bump reaches the targets the purge must keep away from.
    assert int((y0 != y1).sum()) > 0

    s0, out0 = _xs_split(t0, f0, y0, t0._label_end)
    s1, out1 = _xs_split(t1, f1, y1, t1._label_end)
    assert s0._window_purge_label_end_dropped == s1._window_purge_label_end_dropped
    checked = [("train", 0, 4)]
    if seam == "test_start":
        checked += [("val_es", 1, 5), ("val_cal", 2, 6)]
    for name, xi, yi in checked:
        assert out0[xi].index.equals(out1[xi].index), name
        assert len(out0[yi]) > 0, name
        moved = out0[yi].index[(out0[yi] - out1[yi]).abs().to_numpy() > 1e-12]
        assert len(moved) == 0, (
            f"{len(moved)} of {len(out0[yi])} kept {name} targets read MTD prices dated "
            f">= {seam}, e.g. {list(moved[:3])}"
        )


@pytest.mark.parametrize("mode", ["cross_sectional", "binary"])
def test_on_a_peer_dropped_before_the_split_still_counts(mode) -> None:
    """The effective end is taken on the panel the target was built from, BEFORE any
    row subset: drop MTD after the build (as the quality gate or data_end_date clip
    would, through `train()`'s lockstep subset) and its label still purges its date."""
    t0, f0, y0 = _xs_build(mode)
    val_start, _ts = _xs_bounds(t0, f0)
    t1, f1, y1 = _xs_build(mode, bump_from=val_start)
    keep = f0.index.get_level_values("ticker") != "MTD"
    outs = []
    for built, f, y in ((t0, f0, y0), (t1, f1, y1)):
        t = _trainer(built.config)  # never mutate the cached build
        t._label_end = built._label_end.copy()  # the build's full-panel series
        t._keep_label_end_rows(f.index[keep])
        assert t._label_end.index.equals(f.index[keep])
        outs.append(_xs_split(t, f[keep], y[keep], t._label_end)[1])
    y_train0, y_train1 = outs[0][4], outs[1][4]
    assert y_train0.index.equals(y_train1.index) and len(y_train0) > 0
    assert not ((y_train0 - y_train1).abs() > 1e-12).any()


class _SplitOut(Exception):
    def __init__(self, out, feature_df, label_end) -> None:
        super().__init__("split reached")
        self.out, self.feature_df, self.label_end = out, feature_df, label_end


def _train_to_the_split(monkeypatch, mode: str, *, bump_from=None, **overrides) -> _SplitOut:
    """Run `train()` end to end on the xs panel through the REAL `_build_feature_matrix`
    and the REAL `_walk_forward_split`, on ONE trainer (so build-time state reaches the
    lockstep subsets). Stubbed: the store and universe constructors and the feature rows,
    whose `quality_composite` puts MTD alone at the bottom of every date it trades, so a
    quality gate drops MTD and only MTD. Returns at the split."""
    import sibyl.domains.equities.data.store as store_mod
    import sibyl.domains.equities.data.universe as universe_mod
    import sibyl.domains.equities.equity_feature_assembly as efa

    store = _PathStore(_XS_BARS, _XS_PATHS, "MTD", bump_from)
    monkeypatch.setattr(store_mod, "EquityDataStore", lambda *a, **k: store)
    monkeypatch.setattr(universe_mod, "EquityUniverse", lambda *a, **k: _Universe(sorted(_XS_BARS)))
    _stub_rows(monkeypatch)

    def row(store, ctx, frames, ticker, as_of, **_k):
        return {"f1": 1.0, "f2": 2.0, "quality_composite": 0.0 if ticker == "MTD" else 1.0}

    monkeypatch.setattr(efa, "build_feature_row", row)
    cfg = EquitiesTrainerConfig(
        mode=mode, target_horizon_days=252, val_years=3, window_purge=True, **overrides
    )
    trainer = EquitiesModelTrainer(cfg)
    real = trainer._walk_forward_split

    def split(fdf, tgt, *, label_end=None):
        raise _SplitOut(real(fdf, tgt, label_end=label_end), fdf, label_end)

    monkeypatch.setattr(trainer, "_walk_forward_split", split)
    with pytest.raises(_SplitOut) as exc:
        trainer.train()
    return exc.value


@pytest.mark.parametrize("seam", ["val_start", "test_start"])
@pytest.mark.parametrize("mode", ["cross_sectional", "binary"])
def test_on_train_quality_gate_dropping_a_peer_leaks_no_target(mode, seam) -> None:
    """End to end through `train()`: the quality gate drops MTD AFTER the target was built
    on the full panel. The end handed to the split must still be the full-panel per-date
    max, so bumping MTD's closes dated >= the boundary moves no kept train target (and,
    at test_start, no kept val target). Recomputing the per-date max on the rows the gate
    kept (fold-4 review mutant M4d) moved 13 of 156 kept cross_sectional train targets."""
    t_ref, f_ref, _y = _xs_build(mode)
    val_start, test_start = _xs_bounds(t_ref, f_ref)
    boundary = val_start if seam == "val_start" else test_start
    runs = []
    for bump in (None, boundary):
        mp = pytest.MonkeyPatch()
        try:
            runs.append(_train_to_the_split(mp, mode, bump_from=bump, quality_gate_pct=0.25))
        finally:
            mp.undo()
    r0, r1 = runs
    tickers = r0.feature_df.index.get_level_values("ticker")
    assert "MTD" not in set(tickers) and len(r0.feature_df) < len(f_ref)  # the gate ran
    checked = [("train", 0, 4)]
    if seam == "test_start":
        checked += [("val_es", 1, 5), ("val_cal", 2, 6)]
    for name, xi, yi in checked:
        a, b = r0.out[yi], r1.out[yi]
        assert r0.out[xi].index.equals(r1.out[xi].index), name
        assert len(a) > 0, name
        moved = a.index[(a - b).abs().to_numpy() > 1e-12]
        assert len(moved) == 0, (
            f"{len(moved)} of {len(a)} kept {name} targets read the dropped MTD's prices "
            f"dated >= {seam}, e.g. {list(moved[:3])}"
        )
    # Not vacuous: the handed end exceeds the per-date max of the KEPT rows' own ends
    # somewhere, i.e. the dropped MTD still counts (a recompute on the kept rows would not).
    own = _xs_build(mode, window_purge=False)[0]._label_end.reindex(r0.feature_df.index)
    kept_max = own.groupby(level="date").transform("max")
    assert int((r0.label_end > kept_max).sum()) > 0


def test_on_label_end_is_the_per_date_max_of_the_own_label_end() -> None:
    """ON: `_label_end` is exactly the per-date max of OFF's own label end. OFF: the own
    label end, and ON changes nothing else the build returns (rows, features, target)."""
    for mode in ("cross_sectional", "binary"):
        t_off, f_off, y_off = _xs_build(mode, window_purge=False)
        t_on, f_on, y_on = _xs_build(mode)
        assert f_on.equals(f_off) and y_on.equals(y_off)
        own = t_off._label_end
        assert own.index.equals(f_off.index)
        expected = own.groupby(level="date").transform("max")
        assert t_on._label_end.index.equals(f_on.index)
        assert (t_on._label_end == expected).all()
        # The two differ: MTD's longer labels lift its full-calendar peers' ends.
        assert int((t_on._label_end != own).sum()) > 0
        on_mtd = t_on._label_end.xs("MTD", level="ticker")
        assert (on_mtd == own.xs("MTD", level="ticker")).all()


def test_fwd_return_reads_the_close_on_the_label_end_bar() -> None:
    """Ties label_end to the bar the target actually reads: per row, the forward return
    handed to the target build is close[label_end] / close[date] - 1 on the row's OWN
    ticker, on the gappy panel with a distinct close per bar."""
    import sibyl.domains.equities.cross_sectional as xs

    bars = _gappy_bars()
    bars = {t: d.tz_localize("UTC") for t, d in bars.items()}
    rng = np.random.default_rng(1)
    paths = {t: 50 * np.exp(np.cumsum(rng.normal(0, 0.02, len(d)))) for t, d in bars.items()}
    seen: list[pd.DataFrame] = []
    real = xs.build_regression_target

    def spy(returns, *a, **k):
        seen.append(returns.copy())
        return real(returns, *a, **k)

    mp = pytest.MonkeyPatch()
    _stub_rows(mp)
    mp.setattr(xs, "build_regression_target", spy)
    try:
        t = EquitiesModelTrainer(
            EquitiesTrainerConfig(mode="cross_sectional", target_horizon_days=252)
        )
        t._build_feature_matrix(_PathStore(bars, paths), _Universe(sorted(bars)))
    finally:
        mp.undo()
    assert len(seen) == 1
    got = seen[0]
    ends = t._label_end  # OFF: each row's own label end
    assert len(got) == len(ends)
    keys = pd.MultiIndex.from_arrays([got["ticker"], got["date"]])
    own_end = ends.reindex(keys).to_numpy()
    for ticker in bars:
        close = pd.Series(paths[ticker], index=bars[ticker])
        m = (got["ticker"] == ticker).to_numpy()
        want = (
            close.reindex(pd.DatetimeIndex(own_end[m])).to_numpy()
            / close.reindex(pd.DatetimeIndex(got["date"][m])).to_numpy()
            - 1.0
        )
        np.testing.assert_allclose(got["fwd_return"].to_numpy()[m], want, rtol=1e-12)


class _SplitReached(Exception):
    pass


@pytest.mark.parametrize(
    ("clip", "gate"),
    [(True, False), (False, True), (True, True)],
    ids=["clip_only", "gate_only", "clip_and_gate"],
)
def test_train_hands_the_split_the_trainers_label_end(monkeypatch, clip, gate) -> None:
    """`train()` passes `_walk_forward_split` the trainer's own `_label_end` object, after
    subsetting it in lockstep with the data_end_date clip and the quality gate. Each
    subset runs alone too: with both on, the gate's subset would cover a clip that
    forgot its own."""
    import sibyl.domains.equities.data.store as store_mod
    import sibyl.domains.equities.data.universe as universe_mod

    monkeypatch.setattr(store_mod, "EquityDataStore", lambda *a, **k: object())
    monkeypatch.setattr(universe_mod, "EquityUniverse", lambda *a, **k: object())
    dates = pd.date_range("2020-01-06", periods=40, freq="7D", tz="UTC")
    idx = pd.MultiIndex.from_product([list("ABCDE"), dates], names=["ticker", "date"])
    rng = np.random.default_rng(2)
    feature_df = pd.DataFrame(
        {"f1": rng.normal(size=len(idx)), "quality_composite": rng.normal(size=len(idx))},
        index=idx,
    )
    target = pd.Series(rng.uniform(size=len(idx)), index=idx)
    cfg = EquitiesTrainerConfig(
        **_RECIPE,
        window_purge=True,
        min_samples=10,
        quality_gate_pct=0.2 if gate else 0.0,
        data_end_date=str(dates[30].date()) if clip else None,
    )
    trainer = EquitiesModelTrainer(cfg)
    built = pd.Series(idx.get_level_values("date") + pd.Timedelta(days=365), index=idx)

    def build(*_a, **_k):
        trainer._label_end = built
        return feature_df, target

    seen: dict = {}

    def split(fdf, tgt, *, label_end=None):
        seen.update(fdf=fdf, label_end=label_end)
        raise _SplitReached

    monkeypatch.setattr(trainer, "_build_feature_matrix", build)
    monkeypatch.setattr(trainer, "_walk_forward_split", split)
    with pytest.raises(_SplitReached):
        trainer.train()
    assert seen["label_end"] is not None
    assert seen["label_end"] is trainer._label_end
    assert seen["label_end"].index.equals(seen["fdf"].index), (
        f"{len(seen['label_end'])} label_end keys handed for {len(seen['fdf'])} feature rows"
    )
    kept_dates = seen["fdf"].index.get_level_values("date")
    # Each requested subset actually ran, and only those.
    assert kept_dates.max() == (dates[30] if clip else dates[-1])
    per_date = seen["fdf"].groupby(level="date").size()
    assert (per_date < 5).all() if gate else (per_date == 5).all()
    assert (seen["label_end"] == built.reindex(seen["fdf"].index)).all()


def test_on_refuses_a_label_end_with_stale_extra_keys(replica) -> None:
    """A label_end carrying keys the feature rows do not have came from another panel
    (or missed a subset): refused, not silently dropped by the reindex."""
    feature_df, target = replica
    ends = _ends(feature_df)
    stale = pd.Series(
        [ends.iloc[0]],
        index=pd.MultiIndex.from_tuples(
            [("STALE", feature_df.index[0][1])], names=["ticker", "date"]
        ),
    )
    cfg = EquitiesTrainerConfig(**_RECIPE, val_years=1, window_purge=True)
    with pytest.raises(PurgeInfeasibleError, match=r"1 label_end key\(s\) .*no feature row"):
        _trainer(cfg)._walk_forward_split(feature_df, target, label_end=pd.concat([ends, stale]))


def test_factor_window_end_matches_the_residualization_slice() -> None:
    """`_factor_window_end` names the last session of exactly the slice
    `residualize_with_betas` compounds, `factors.loc[dt_day:].iloc[1 : h + 1]`, on a
    factor index that MISSES sessions (where it closes later than the exchange's)."""
    from sibyl.civil import Basis, civil_day_index
    from sibyl.domains.equities.trainer import _factor_window_end

    sessions = pd.bdate_range("2019-01-01", "2021-12-31")
    fidx = sessions[np.array([(i % 50) >= 5 for i in range(len(sessions))])]
    h = 21
    row_dates = pd.Series(
        pd.DatetimeIndex(
            [sessions[0], sessions[3], sessions[100], sessions[-30], sessions[-2], sessions[-1]]
        )
        .tz_localize("America/New_York")
        .tz_convert("UTC")
    )
    got = _factor_window_end(row_dates, fidx, h)
    civil = civil_day_index(pd.DatetimeIndex(fidx), Basis.NYSE_SESSION)
    factors = pd.Series(np.arange(len(civil)), index=civil)
    days = civil_day_index(pd.DatetimeIndex(row_dates), Basis.NYSE_SESSION)
    for i, d in enumerate(days):
        window = factors.loc[d:].iloc[1 : h + 1]
        if window.empty:
            assert pd.isna(got.iloc[i])
        else:
            assert got.iloc[i] == window.index[-1].tz_convert("UTC"), d
    assert pd.isna(got.iloc[-1])  # the last session has no forward window
    # On the gappy index the window closes later than h exchange sessions would.
    third = sessions.get_loc(pd.Timestamp(row_dates.iloc[2]).tz_convert(None).normalize())
    assert got.iloc[2] > sessions[third + h].tz_localize("America/New_York").tz_convert("UTC")


def test_on_residualization_window_joins_the_effective_label_end(monkeypatch) -> None:
    """ON with residualize_target: a factor frame missing sessions makes the factor
    window close after every same-date label, and the effective end covers it."""
    import sibyl.domains.equities.data.factor_fetcher as ff
    from sibyl.domains.equities.trainer import _factor_window_end

    bars = {t: _XS_BARS[t] for t in ("A", "B", "C")}
    sessions = pd.bdate_range("2014-01-01", "2025-10-06")
    gappy = sessions[np.array([(i % 126) >= 30 for i in range(len(sessions))])]
    rng = np.random.default_rng(3)
    factor_df = pd.DataFrame(
        rng.normal(0, 0.01, (len(gappy), 4)), index=gappy, columns=["Mkt-RF", "SMB", "HML", "RF"]
    )

    class _Fetcher:
        def __init__(self, *a, **k) -> None:
            pass

        def get_factors(self, **_k):
            return factor_df

    monkeypatch.setattr(ff, "FactorReturnFetcher", _Fetcher)
    _stub_rows(monkeypatch)
    out = {}
    for wp in (False, True):
        cfg = EquitiesTrainerConfig(
            mode="cross_sectional",
            target_horizon_days=252,
            residualize_target=True,
            window_purge=wp,
            vol_adjust=False,
        )
        t = EquitiesModelTrainer(cfg)
        f, y = t._build_feature_matrix(_PathStore(bars, _XS_PATHS), _Universe(sorted(bars)))
        out[wp] = (t, f, y)
    t_off, f_off, y_off = out[False]
    t_on, f_on, y_on = out[True]
    assert f_on.equals(f_off) and y_on.equals(y_off)  # ON moves only `_label_end`
    dates = pd.Series(f_on.index.get_level_values("date"), index=f_on.index)
    fend = _factor_window_end(dates, factor_df.index, 252)
    own_max = t_off._label_end.groupby(level="date").transform("max")
    assert (fend > own_max).any()  # the gappy factor window outruns every label
    eff = t_on._label_end
    assert ((eff >= fend) | fend.isna()).all()
    assert (eff >= own_max).all()
    assert (eff == fend.where(fend > own_max, own_max).groupby(level="date").transform("max")).all()


_FACTOR_COLS = ["Mkt-RF", "SMB", "HML", "RF"]


def _gappy_factor_frame(end: str = "2025-10-06") -> pd.DataFrame:
    """A factor frame MISSING 30 sessions in every 126 (an ETF-constructed frame whose
    bars skip days): its 252-session window closes ~463 calendar days after the row,
    past E = 370, while a full-calendar ticker's own label closes inside E."""
    sessions = pd.bdate_range("2014-01-01", "2025-10-06")
    gappy = sessions[np.array([(i % 126) >= 30 for i in range(len(sessions))])]
    rng = np.random.default_rng(3)
    frame = pd.DataFrame(rng.normal(0, 0.01, (len(gappy), 4)), index=gappy, columns=_FACTOR_COLS)
    return frame.loc[:end]


def _resid_build(monkeypatch, mode: str, factor_df: pd.DataFrame, *, window_purge: bool = True):
    """(trainer, feature_df, target) through the REAL `_build_feature_matrix` with
    residualize_target=True: the real `TargetGenerator.residualize_with_betas` reads
    ``factor_df``. A, B and C trade every weekday, so only the factor window can
    outrun E."""
    import sibyl.domains.equities.data.factor_fetcher as ff

    class _Fetcher:
        def __init__(self, *a, **k) -> None:
            pass

        def get_factors(self, **_k):
            return factor_df

    bars = {t: _XS_BARS[t] for t in ("A", "B", "C")}
    with monkeypatch.context() as mp:
        mp.setattr(ff, "FactorReturnFetcher", _Fetcher)
        _stub_rows(mp)
        cfg = EquitiesTrainerConfig(
            mode=mode,
            target_horizon_days=252,
            val_years=3,
            residualize_target=True,
            window_purge=window_purge,
            vol_adjust=False,
        )
        t = EquitiesModelTrainer(cfg)
        f, y = t._build_feature_matrix(_PathStore(bars, _XS_PATHS), _Universe(sorted(bars)))
    return t, f, y


@pytest.mark.parametrize("seam", ["val_start", "test_start"])
@pytest.mark.parametrize("mode", ["cross_sectional", "binary"])
def test_on_no_kept_target_reads_a_factor_return_past_the_boundary(monkeypatch, mode, seam) -> None:
    """The factor leg of the fold-4 pin: under ON with residualize_target and a factor
    frame missing sessions, change ONLY the factor returns dated >= the boundary, rebuild
    through the real residualization and target build, split again. No kept train target
    may move (and, at test_start, no kept val target). With the factor window dropped
    from the effective end, kept train rows whose own label closes inside E but whose
    factor window crosses the boundary would move."""
    base = _gappy_factor_frame()
    t0, f0, y0 = _resid_build(monkeypatch, mode, base)
    val_start, test_start = _xs_bounds(t0, f0)
    boundary = val_start if seam == "val_start" else test_start
    bumped = base.copy()
    late = bumped.index >= boundary.tz_convert(None).normalize()
    bumped.loc[late, ["Mkt-RF", "SMB", "HML"]] += 0.05
    t1, f1, y1 = _resid_build(monkeypatch, mode, bumped)
    assert f0.equals(f1)  # the feature rows are stubbed: only labels move in this harness
    # Not vacuous: the factor bump reaches targets (the ones the purge must keep away).
    assert int((y0 != y1).sum()) > 0

    s0, out0 = _xs_split(t0, f0, y0, t0._label_end)
    s1, out1 = _xs_split(t1, f1, y1, t1._label_end)
    checked = [("train", 0, 4)]
    if seam == "test_start":
        checked += [("val_es", 1, 5), ("val_cal", 2, 6)]
    for name, xi, yi in checked:
        assert out0[xi].index.equals(out1[xi].index), name
        assert len(out0[yi]) > 0, name
        moved = out0[yi].index[(out0[yi] - out1[yi]).abs().to_numpy() > 1e-12]
        assert len(moved) == 0, (
            f"{len(moved)} of {len(out0[yi])} kept {name} targets read factor returns "
            f"dated >= {seam}, e.g. {list(moved[:3])}"
        )


@pytest.mark.parametrize("mode", ["cross_sectional", "binary"])
def test_on_rows_with_no_factor_window_keep_their_own_label_end(monkeypatch, mode) -> None:
    """A factor frame that ENDS before the last labeled rows: those rows have no factor
    window (`_factor_window_end` is NaT), and their effective end is the per-date max of
    the own label ends, never NaT. Rows that do have a factor window still take it."""
    from sibyl.domains.equities.trainer import _factor_window_end

    factor_df = _gappy_factor_frame(end="2023-12-29")
    t_on, f_on, _y = _resid_build(monkeypatch, mode, factor_df)
    t_off, f_off, _y = _resid_build(monkeypatch, mode, factor_df, window_purge=False)
    assert f_on.index.equals(f_off.index)
    dates = pd.Series(f_on.index.get_level_values("date"), index=f_on.index)
    fend = _factor_window_end(dates, factor_df.index, 252)
    own_max = t_off._label_end.groupby(level="date").transform("max")
    eff = t_on._label_end
    no_window = fend.isna()
    assert int(no_window.sum()) > 0  # not vacuous: labeled rows past the factor frame
    n_nat = int(eff[no_window].isna().sum())
    assert n_nat == 0, f"{n_nat} of {int(no_window.sum())} rows with no factor window have NaT"
    assert (eff[no_window] == own_max[no_window]).all()
    # ... and the factor path is live on this panel: where a window exists and outruns
    # every same-date label, the effective end is that window's close.
    outrun = ~no_window & (fend > own_max)
    assert int(outrun.sum()) > 0
    assert (eff[outrun] == fend[outrun]).all()
