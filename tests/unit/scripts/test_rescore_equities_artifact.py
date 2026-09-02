"""The checked-in re-score procedure — its two pure seams.

`select_test_window` must be the trainer's own rule (trailing test_months × 30 calendar
days) and `align_features` must COUNT a missing feature rather than zero-fill it.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "rescore_equities_artifact.py"


def _load():
    spec = importlib.util.spec_from_file_location("rescore_equities_artifact", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["rescore_equities_artifact"] = mod
    spec.loader.exec_module(mod)
    return mod


m = _load()


def test_select_test_window_is_trailing_test_months_times_30_days() -> None:
    dates = pd.date_range("2024-01-01", "2026-08-28", freq="7D")
    mask = m.select_test_window(dates, 12)
    cutoff = dates.max() - pd.Timedelta(days=360)
    assert mask.dtype == bool
    assert mask.sum() == int((dates >= cutoff).sum())
    assert mask[-1] and not mask[0]


def test_select_test_window_handles_tz_aware_and_empty() -> None:
    dates = pd.date_range("2025-01-01", periods=100, freq="5D", tz="UTC")
    mask = m.select_test_window(dates, 1)
    assert mask.sum() == int((dates >= dates.max() - pd.Timedelta(days=30)).sum())
    assert m.select_test_window([], 12).shape == (0,)


def test_align_features_reorders_counts_missing_and_scrubs_inf() -> None:
    X = pd.DataFrame({"b": [1.0, np.inf], "a": [2.0, -np.inf], "extra": [0.0, 0.0]})
    aligned, missing = m.align_features(X, ["a", "b", "gone"])
    assert list(aligned.columns) == ["a", "b", "gone"]
    assert missing == ["gone"]
    assert aligned["gone"].isna().all()
    assert np.isnan(aligned.loc[1, "a"]) and np.isnan(aligned.loc[1, "b"])
    assert "extra" not in aligned.columns
