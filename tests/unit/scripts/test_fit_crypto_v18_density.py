"""Tests for scripts/fit_crypto_v18_density.py (Student-t density fitting for v18).

``scripts/`` is deliberately NOT on ``sys.path`` under the full pytest suite,
so the module is loaded by path via importlib. The loader re-exports the module's
public names into this test module's namespace, so test bodies reference them
directly and the header does not need editing as later tasks add names.
"""

# Names are re-exported into this module's namespace at import time by the
# globals().update() loader below; ruff cannot see that dynamic injection, so
# F821 (undefined name) is a false positive file-wide. A real typo still fails
# loudly as NameError at test runtime.
# ruff: noqa: F821
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.stats import t as st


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


_fit = _load_scripts_module("fit_crypto_v18_density")
globals().update({k: v for k, v in vars(_fit).items() if not k.startswith("_")})


def test_fit_params_recovers_heavy_tail():
    """Fit Student-t params on synthetic Student-t(nu=4) heavy-tailed returns.

    The target has nu=4 (heavy tails), and fit_params should recover
    a heavy-tailed nu (2.05 < nu < 20) with reasonable c and n > 100 samples.
    """
    rng = np.random.default_rng(0)
    n = 6000
    # Generate heavy-tailed returns: Student-t with nu=4 (heavier tails than normal)
    # Scaled by 0.7 vol and offset by 0.02 mean; exponentiate to price space
    close = 100.0 * np.exp(np.cumsum(0.7 * 0.02 * st.rvs(4.0, size=n, random_state=rng)))

    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC"),
            "close": close,
        }
    )

    p = fit_params(df, lookback=30, horizon_bars=24)

    # Verify the fit recovered a heavy-tailed distribution
    assert 2.05 < p["nu"] < 20, f"nu={p['nu']} out of expected range (2.05, 20)"
    assert 0.2 < p["c"] < 3.0, f"c={p['c']} out of expected range (0.2, 3.0)"
    assert p["n"] > 100, f"n={p['n']} expected > 100"
