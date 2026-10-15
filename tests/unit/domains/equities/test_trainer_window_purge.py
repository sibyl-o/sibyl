"""Window-level walk-forward purge (``window_purge``, split ``window_purge_v1``; #2143).

The default split (``val_cal_purge_v1``) purges only ``val_cal`` against test. The
``val_es -> test`` seam that early stopping reads is NOT purged: at h=252 and
val_years=1, 13,553 of 13,553 val_es rows carry a label window that reaches into the
test period (2026-10-14 geometry workflow). ``window_purge=True`` ends the WHOLE
validation window E days before test_start (E >= 370, the measured h=252 label window),
so neither val half overlaps test labels, and train still ends E days before val_start.
Above h=252 the label window is unmeasured and the window purge refuses (fold-2).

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


def _split(replica, **overrides):
    feature_df, target = replica
    cfg = EquitiesTrainerConfig(**{**_RECIPE, **overrides})
    return _trainer(cfg)._walk_forward_split(feature_df, target)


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

    x_train, x_val_es, x_val_cal, x_test, *_ = _trainer(cfg)._walk_forward_split(feature_df, target)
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
        _trainer(cfg)._walk_forward_split(*_frame(stamps))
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
        _trainer(on)._walk_forward_split(*_frame(stamps))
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
        _trainer(off)._walk_forward_split(*_frame(off_stamps))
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
# ON is max(formula, 370) = 370 at every h <= 252: the longest label window measured at
# h=252, and the longest window grows with h, so 370 bounds each of these.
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


def _check(train=(), val_es=(), val_cal=()):
    EquitiesModelTrainer._assert_window_purged(
        train_dates=pd.DatetimeIndex(list(train), tz="UTC"),
        val_es_dates=pd.DatetimeIndex(list(val_es), tz="UTC"),
        val_cal_dates=pd.DatetimeIndex(list(val_cal), tz="UTC"),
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
    trainer._walk_forward_split(*replica)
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
    # def + floor + split branch + metadata stamp
    assert src.count("split_algorithm_for(") == 4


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
