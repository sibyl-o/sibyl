"""Tests for scripts/triage_v17_cohort.py (v17 cohort viability triage, Phase 1).

``scripts/`` is deliberately NOT on ``sys.path`` under the full pytest suite
(see tests/unit/scripts/test_seed_equities_challenger.py), so the module is
loaded by path via importlib. The loader re-exports the module's public names
into this test module's namespace, so test bodies reference them directly and
the header does not need editing as later tasks add names.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd


def _load_scripts_module(name: str):
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parents[3] / "scripts" / f"{name}.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    # Register before exec so @dataclass (with `from __future__ import
    # annotations`) can resolve its own module via sys.modules.
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_triage = _load_scripts_module("triage_v17_cohort")
globals().update({k: v for k, v in vars(_triage).items() if not k.startswith("_")})


def test_enumerate_cohort(tmp_path: Path):
    t = tmp_path / "c.toml"
    t.write_text(
        '[[member]]\nmodel_id="crypto_tft_v17"\narchitecture="tft"\n'
        '[[member]]\nmodel_id="crypto_mamba_v17"\narchitecture="mamba"\n'
    )
    assert enumerate_cohort(t) == [  # noqa: F821 — exposed via _load_scripts_module
        CohortMember("crypto_tft_v17", "tft"),  # noqa: F821
        CohortMember("crypto_mamba_v17", "mamba"),  # noqa: F821
    ]


def _synth_prices(n=400, spot=60_000.0):
    rng = np.random.default_rng(0)
    steps = rng.normal(0, spot * 0.001, n).cumsum()
    close = spot + steps - steps[-1]
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-07-01", periods=n, freq="h", tz="UTC"),
            "open": close,
            "high": close * 1.001,
            "low": close * 0.999,
            "close": close,
            "volume": 1000.0,
        }
    )
    df.attrs["asset"] = "BTC"
    return df


def test_boundary_metadata_shape():
    m = boundary_metadata("BTC", 54_000.0)  # noqa: F821 — exposed via _load_scripts_module
    assert m.contract_type == "price_above"
    assert m.extra["strike"] == 54_000.0 and m.extra["direction"] == "above"


def test_sequence_for_clean_tracks_strike():
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    prices, ex, as_of = (
        _synth_prices(),
        CryptoFeatureExtractor(interval="1h"),
        datetime(2026, 7, 17, tzinfo=UTC),
    )
    near = sequence_for(  # noqa: F821 — exposed via _load_scripts_module
        ProbePoint(57_000.0, 1.0, "in_dist", "clean"),  # noqa: F821
        prices,
        extractor=ex,
        feature_cols=None,
        lookback=64,
        as_of=as_of,
    )
    far = sequence_for(  # noqa: F821 — exposed via _load_scripts_module
        ProbePoint(40_000.0, 1.0, "in_dist", "clean"),  # noqa: F821
        prices,
        extractor=ex,
        feature_cols=None,
        lookback=64,
        as_of=as_of,
    )
    assert near is not None and near.ndim == 2 and near.shape[0] == 64
    assert not np.array_equal(near, far)  # strike is a real input


def test_sequence_for_interleaved_differs_from_clean():
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    prices, ex, as_of = (
        _synth_prices(),
        CryptoFeatureExtractor(interval="1h"),
        datetime(2026, 7, 17, tzinfo=UTC),
    )
    clean = sequence_for(  # noqa: F821 — exposed via _load_scripts_module
        ProbePoint(57_000.0, 1.0, "in_dist", "clean"),  # noqa: F821
        prices,
        extractor=ex,
        feature_cols=None,
        lookback=64,
        as_of=as_of,
    )
    inter = sequence_for(  # noqa: F821 — exposed via _load_scripts_module
        ProbePoint(57_000.0, 1.0, "in_dist", "interleaved"),  # noqa: F821
        prices,
        extractor=ex,
        feature_cols=None,
        lookback=64,
        as_of=as_of,
    )
    assert clean is not None and inter is not None
    # Meaningful (equal_nan): an EARLIER timestep MUST differ, else interleaving
    # did nothing. Plain array_equal on the full arrays is vacuous here — the
    # ~69% NaN features make NaN!=NaN report "unequal" even for identical inputs.
    assert not np.array_equal(clean[0], inter[0], equal_nan=True)
    # equal_nan=True: real feature vectors from a synthetic OHLCV-only price
    # frame (no funding/OI/macro/social context) are ~69% NaN (supplementary
    # features unavailable) — confirmed via characterization (see task-2
    # report) that clean[-1] and inter[-1] are bit-identical including NaN
    # positions; plain np.array_equal treats NaN != NaN and would false-fail.
    assert np.array_equal(clean[-1], inter[-1], equal_nan=True)  # same final-timestep strike


def test_grid_has_both_constructions_and_separated_ood():
    g = build_probe_grid(60_000.0, GridConfig())  # noqa: F821
    cons = {p.construction for p in g}
    regs = {p.regime for p in g}
    assert cons == {"clean", "interleaved"}
    assert regs == {"in_dist", "ood_strike", "ood_tte"}
    clean_in = [p for p in g if p.construction == "clean" and p.regime == "in_dist"]
    assert len({round(p.strike) for p in clean_in}) >= 7  # dense strike grid
    # ood_strike holds TTE at an in-dist value; ood_tte holds strike near spot
    assert all(p.tte_days in GridConfig().in_dist_tte_days for p in g if p.regime == "ood_strike")  # noqa: F821
    assert all(abs(p.strike - 60_000.0) < 1.0 for p in g if p.regime == "ood_tte")


def test_reference_large_near_money_small_deep_tail():
    spot = 60_000.0
    ref = reference_spread(build_probe_grid(spot, GridConfig()), spot, ann_vol=0.6)  # noqa: F821
    near = ref[bucket_key(ProbePoint(spot, 1.0, "in_dist", "clean"))]  # noqa: F821
    tail = ref[bucket_key(ProbePoint(spot * 0.55, 1.0, "ood_strike", "clean"))]  # noqa: F821
    assert near > 0.3  # a correct model must move a lot near the money
    assert tail >= near  # wider strike range in OOD bucket yields same or larger reference spread
