"""IBS mean-reversion extension wired into the equities feature pipeline.

Proves the full feature -> tournament contract for ``ibs_smoothed`` /
``ibs_percentile`` (the two signals :class:`IBSCalculator` computes on top of
the base ``ibs``) WITHOUT a live PG or training run:

1. groundable  — they appear in ``EquitiesFeatureExtractor.feature_names()`` and
   therefore in the ``equities_feature_catalog`` oracle;
2. seedable    — they appear in ``under_used_features`` (extractor names NOT in
   the v7 parent), which is exactly the set the deterministic proposer
   (``scripts/propose_underused_equities_features.py``) sweeps into
   ``feature_additions`` challengers;
3. computable  — ``extract(prices=...)`` emits FINITE values, and they equal what
   ``IBSCalculator`` produces directly (the dark module is genuinely used);
4. materializable — ``build_challenger_trainer_config`` keeps the addition in the
   ``parent ∪ additions`` allowlist, the precondition the tournament_registry
   train-on-demand path uses to decide a challenger is a real variant (not a
   silent parent-baseline fallback).
"""

from __future__ import annotations

import json

import numpy as np
import pandas as pd

from sibyl.domains.equities.challenger_trainer import build_challenger_trainer_config
from sibyl.domains.equities.extractor import EquitiesFeatureExtractor
from sibyl.domains.equities.feature_catalog import (
    equities_feature_catalog,
    under_used_features,
)
from sibyl.domains.equities.ibs_calculator import IBSCalculator

_IBS_EXTENDED = ("ibs_smoothed", "ibs_percentile")


def _ohlc(n: int = 260, seed: int = 7) -> pd.DataFrame:
    """A plausible ascending-date OHLC frame long enough for the 252d rank."""
    rng = np.random.default_rng(seed)
    close = 100.0 + np.cumsum(rng.normal(0, 1.0, n))
    high = close + np.abs(rng.normal(0, 0.8, n)) + 0.5
    low = close - np.abs(rng.normal(0, 0.8, n)) - 0.5
    open_ = close + rng.normal(0, 0.3, n)
    return pd.DataFrame(
        {
            "date": pd.date_range("2023-01-02", periods=n, freq="B"),
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": rng.integers(1_000_000, 5_000_000, n).astype(float),
        }
    )


def test_ibs_extension_is_groundable_in_catalog() -> None:
    """The names are declared by the extractor and so land in the catalog oracle."""
    names = EquitiesFeatureExtractor().feature_names()
    for f in _IBS_EXTENDED:
        assert f in names, f"{f} not declared by extractor.feature_names()"
    # no duplicate keys introduced
    assert len(names) == len(set(names))
    cat = equities_feature_catalog()  # reads the real v7 parent + extractor union
    for f in _IBS_EXTENDED:
        assert f in cat


def test_ibs_extension_is_seedable_as_feature_additions(tmp_path) -> None:
    """They are under-used (extractor-only, not in the parent) -> proposer sweeps them.

    Uses a synthetic parent that omits the IBS extension so the assertion does not
    depend on the live v7 ``feature_names.json`` contents.
    """
    parent = tmp_path / "equities_v7"
    parent.mkdir()
    ext = list(EquitiesFeatureExtractor().feature_names())
    parent_names = [f for f in ext if f not in _IBS_EXTENDED][:50]
    (parent / "feature_names.json").write_text(json.dumps(parent_names))

    under_used = under_used_features(parent_model_dir=str(parent))
    for f in _IBS_EXTENDED:
        assert f in under_used, f"{f} should be feature_additions-eligible"


def test_ibs_extension_is_genuinely_computed_by_the_module() -> None:
    """extract() emits finite values that equal IBSCalculator's own output."""
    df = _ohlc()
    feats = EquitiesFeatureExtractor().extract(prices=df)

    for f in _IBS_EXTENDED:
        assert f in feats
        assert np.isfinite(feats[f]), f"{f} should be finite given real OHLC"

    # The values are the dark module's, not a re-implementation.
    batch = IBSCalculator().compute_batch(df)
    last = batch.iloc[-1]
    assert feats["ibs_smoothed"] == float(last["ibs_smoothed"])
    assert feats["ibs_percentile"] == float(last["ibs_percentile"])

    # ibs_percentile is a percentile rank in [0, 1].
    assert 0.0 <= feats["ibs_percentile"] <= 1.0


def test_ibs_extension_survives_missing_ohlc_columns() -> None:
    """Fail-soft to NaN when the frame lacks the needed columns (no crash)."""
    feats = EquitiesFeatureExtractor().extract(prices=pd.DataFrame({"close": [1.0, 2.0]}))
    for f in _IBS_EXTENDED:
        assert np.isnan(feats[f])


def test_ibs_addition_is_materializable_in_challenger_allowlist(tmp_path) -> None:
    """The tournament train-on-demand precondition: addition survives into the allowlist.

    ``tournament_registry._equities_scorer`` trains a variant then checks the
    addition is in the variant's feature set; that can only hold if the trainer's
    ``parent ∪ additions`` allowlist keeps it. This exercises that pure allowlist
    assembly (no training, no data).
    """
    parent = tmp_path / "parent"
    parent.mkdir()
    parent_names = [f"feat_{i}" for i in range(12)]  # clears _MIN_ALLOWLIST (10)
    (parent / "feature_names.json").write_text(json.dumps(parent_names))

    out = tmp_path / "challenger"
    cfg = build_challenger_trainer_config(
        parent_model_dir=str(parent),
        feature_additions=["ibs_percentile"],
        output_dir=str(out),
    )
    allow = (out / "feature_allowlist.txt").read_text().splitlines()
    assert "ibs_percentile" in allow
    assert cfg.feature_allowlist_file == str(out / "feature_allowlist.txt")
