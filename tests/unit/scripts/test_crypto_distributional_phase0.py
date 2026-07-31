"""Tests for scripts/crypto_distributional_phase0.py (Phase-0 de-risk gate runner).

``scripts/`` is deliberately NOT on ``sys.path`` under the full pytest suite
(see tests/unit/scripts/test_seed_equities_challenger.py), so the module is
loaded by path via importlib. The loader re-exports the module's public names
into this test module's namespace, so test bodies reference them directly.
"""

# Names are re-exported into this module's namespace at import time by the
# globals().update() loader below; ruff cannot see that dynamic injection, so
# F821 (undefined name) is a false positive file-wide. A real typo still fails
# loudly as NameError at test runtime.
# ruff: noqa: F821
from __future__ import annotations

import importlib.util
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from scipy.stats import t as student_t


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


_phase0 = _load_scripts_module("crypto_distributional_phase0")
globals().update({k: v for k, v in vars(_phase0).items() if not k.startswith("_")})


# --- synthetic OHLCV builders --------------------------------------------------
#
# `conditional_headroom`'s minimal conditional model only has real headroom over
# `UnconditionalBaseline` when the injected feature carries information the
# EWMA-derived `sigma_hat` cannot already capture. A block-regime volatility
# multiplier with a block length short relative to the EWMA half-life (~11 bars
# at lam=0.94) keeps sigma_hat persistently lagging the true regime, so an
# oracle feature that reveals the CURRENT regime has genuine incremental value.
# horizon_bars=1 keeps sigma_hat's natural (single-bar) scale matched to the
# forward-return target's scale (a multi-bar horizon otherwise inflates the
# fitted nu's dispersion and swamps the signal). Verified empirically stable
# across 10+ independent seeds before locking these parameters in.
_N = 6000
_BASE_SIGMA = 0.02
_NU = 8.0
_BLOCK_LEN = 8
_LO_MULT, _HI_MULT = 0.4, 3.0
_LOOKBACK = 30
_HORIZON_BARS = 1
_TAIL_MONEYNESS = (0.90, 0.95, 1.05, 1.10)


def _ohlcv(close: np.ndarray) -> pd.DataFrame:
    n = len(close)
    return pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC"),
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": np.full(n, 1000.0),
        }
    )


def _regime_prices(seed: int) -> pd.DataFrame:
    """A price series whose per-bar innovation scale alternates every `_BLOCK_LEN`
    bars between `_LO_MULT` and `_HI_MULT` x `_BASE_SIGMA` — a real, exploitable
    (if you know the current regime) volatility signal the EWMA-derived sigma_hat
    structurally cannot fully track because the regime switches faster than its
    decay."""
    rng = np.random.default_rng(seed)
    idx = np.arange(_N)
    block = (idx // _BLOCK_LEN) % 2
    mult = np.where(block == 0, _LO_MULT, _HI_MULT)
    noise = student_t.rvs(_NU, size=_N, random_state=rng)
    log_ret = np.concatenate([[0.0], (_BASE_SIGMA * mult[1:]) * noise[1:]])
    close = 60_000.0 * np.exp(np.cumsum(log_ret))
    df = _ohlcv(close)
    df.attrs["regime_mult"] = mult
    return df


def _noise_prices(seed: int) -> pd.DataFrame:
    """A constant-volatility price series with no exploitable regime structure."""
    rng = np.random.default_rng(seed)
    noise = student_t.rvs(_NU, size=_N, random_state=rng)
    log_ret = np.concatenate([[0.0], _BASE_SIGMA * noise[1:]])
    close = 60_000.0 * np.exp(np.cumsum(log_ret))
    df = _ohlcv(close)
    # Carry the generating seed forward so a feature_fn can derive a distinct,
    # PLATFORM-STABLE draw per asset (same `attrs` idiom as `_regime_prices`).
    df.attrs["fixture_seed"] = seed
    return df


def _headroom_evidence(asset: str, h: dict, claim: str) -> str:
    """Render a headroom dict into an assertion message that CANNOT itself raise.

    These assertions exist to carry evidence out of a CI failure. A message built
    with `h['delta']:.3e` raises KeyError on schema drift and TypeError on a None
    — destroying the evidence in exactly the cases where it is most needed, and
    replacing a readable assertion failure with a confusing one. So: `.get` for
    every key, and repr for anything that is not a plain number.
    """
    if not isinstance(h, dict):
        # `headroom` itself went missing or changed shape — the exact failure class
        # this helper exists to survive, so it must not be where `.get` raises.
        return f"{asset}: {claim} | headroom={h!r}"
    keys = (
        "beats_baseline",
        "delta",
        "delta_ci_lo",
        "delta_ci_hi",
        "rel_improve_lo",
        "baseline_tail_crps",
        "conditional_tail_crps",
    )
    parts = []
    for k in keys:
        v = h.get(k, "<missing>")
        numeric = isinstance(v, (int, float)) and not isinstance(v, bool)
        parts.append(f"{k}={v:.6g}" if numeric else f"{k}={v!r}")
    return f"{asset}: {claim} | " + " ".join(parts)


def test_run_phase0_go_with_planted_regime_signal():
    prices = {"BTC": _regime_prices(11), "ETH": _regime_prices(12)}

    def load_prices(asset):
        return prices[asset]

    def feature_fn(df, anchors):
        # Oracle feature: reveals the CURRENT volatility regime at each anchor,
        # information sigma_hat cannot fully capture given the fast regime switch.
        return df.attrs["regime_mult"][anchors].reshape(-1, 1)

    rep = run_phase0(
        load_prices=load_prices,
        assets=("BTC", "ETH"),
        lookback=_LOOKBACK,
        horizon_bars=_HORIZON_BARS,
        tail_moneyness=_TAIL_MONEYNESS,
        feature_fn=feature_fn,
    )

    assert rep["verdict"] == "go"
    assert "generated_at" in rep and rep["generated_at"]
    assert rep["summary"]["go_votes"] == 2
    assert rep["summary"]["n_assets"] == 2
    for asset in ("BTC", "ETH"):
        r = rep["assets"][asset]
        assert r["go_contribution"] is True
        assert r["headroom"]["beats_baseline"] is True
        assert r["headroom"]["delta"] > 0.0
        assert not r["baseline_degenerate"]
        assert math.isfinite(r["baseline_calibration"]["tail_crps"])
        assert len(r["baseline_calibration"]["bins"]) == len(_TAIL_MONEYNESS)
        assert r["rationale"]


def test_run_phase0_stop_without_signal():
    prices = {"BTC": _noise_prices(21), "ETH": _noise_prices(22)}

    def load_prices(asset):
        return prices[asset]

    def feature_fn(df, anchors):
        # Feature carries no information about the (constant-vol) return series.
        #
        # The seed is the fixture's own generating seed, stamped in `attrs` above.
        #
        # It used to be `hash(id(df))` — a MEMORY ADDRESS — so the fixture drew a NEW
        # feature matrix on every run. Measured over 60 trials: 19 distinct
        # `delta_ci_lo` values before this fix, exactly 1 after. The test was a
        # lottery, which is why the 2026-07-31 CI failure never reproduced locally:
        # reproducing it needed a re-roll of the dice, not a re-run of the test.
        #
        # Two seeds were REJECTED, both of which look fine and are not:
        #   - `hash(anything)` on str/bytes is PYTHONHASHSEED-randomized — the same
        #     defect in a new coat.
        #   - a checksum of the price BYTES is stable per process but not provably
        #     across platforms: `np.exp`/`log` in the price construction can differ by
        #     an ulp between glibc and Apple libm, and a checksum has no "close" — one
        #     bit re-rolls the whole feature matrix. That would leave CI and a laptop
        #     on different fixtures, i.e. exactly the bug being fixed. It is also
        #     silently sensitive to an upstream dtype change.
        # An int seed depends on no float representation at all.
        rng = np.random.default_rng(df.attrs["fixture_seed"])
        return rng.normal(size=(len(anchors), 1))

    rep = run_phase0(
        load_prices=load_prices,
        assets=("BTC", "ETH"),
        lookback=_LOOKBACK,
        horizon_bars=_HORIZON_BARS,
        tail_moneyness=_TAIL_MONEYNESS,
        feature_fn=feature_fn,
    )

    assert rep["verdict"] == "stop"
    assert rep["summary"]["go_votes"] < rep["summary"]["n_assets"]
    assert "widening the horizon" in rep["summary"]["rationale"]
    for asset in ("BTC", "ETH"):
        r = rep["assets"][asset]
        # The feature seed above is now deterministic, so these are exact values,
        # not a draw. Do NOT re-run to green. A failure here is one of exactly
        # two things, and they are distinguishable:
        #   1. a real regression — nothing about the fixture inputs changed; or
        #   2. a legitimate FIXTURE RE-ROLL — `_noise_prices`, `_N`, `_NU`, or the
        #      numpy/scipy version moved, so the draw is different but equally
        #      valid. `beats_baseline` was measured to be True for ~1.5% of feature
        #      draws on signal-free data (6/400 asset-trials), so a re-roll has a
        #      few-percent chance of landing on a red one.
        # Check git for a change to the fixture inputs or the lockfile BEFORE
        # hunting a regression — and if it is a re-roll, say so in the commit.
        #
        # A bare `is False` throws away every number needed to tell a regression
        # from noise — this assertion failed once in CI (2026-07-31, PR #1600)
        # reporting only `assert True is False`, which cost an investigation that
        # could not reproduce it because the fixture was re-rolling its features.
        # Carry the evidence.
        h = r["headroom"]
        assert h["beats_baseline"] is False, _headroom_evidence(
            asset,
            h,
            "conditional model claims to beat the baseline on a fixture built to "
            "have NO exploitable signal",
        )
        # NOT redundant with the line above, and not a weaker restatement of it.
        # `beats_baseline` is `isfinite(ci_lo) and ci_lo > 0.0` (baseline.py), so a
        # non-finite lower bound — a BROKEN bootstrap — makes the boolean False and
        # sails straight through the assertion above. This line is the only thing
        # that catches it, which is why it tests FINITENESS explicitly rather than
        # leaning on `NaN <= 0.0` being False: that idiom catches NaN and +inf but
        # waves through -inf, a broken bootstrap that merely looks like a strong
        # non-improvement. On a finite positive bound the assertion above fires
        # first and this never runs; that is fine, this guards the other case.
        ci_lo = h.get("delta_ci_lo")
        assert isinstance(ci_lo, float) and math.isfinite(ci_lo) and ci_lo <= 0.0, (
            _headroom_evidence(
                asset,
                h,
                "delta_ci_lo is not a finite value <= 0 (positive => a significant "
                "improvement on signal-free data; NaN/inf => a broken bootstrap)",
            )
        )
        # This is the assertion that actually guards the research gate —
        # `go_contribution` is what the verdict counts, and it reads `delta_ci_lo`
        # directly rather than `beats_baseline`. It gets the evidence treatment for
        # the same reason the others do.
        assert r["go_contribution"] is False, _headroom_evidence(
            asset, h, "go_contribution flipped True on a fixture with no signal"
        )
        assert r["rationale"], f"{asset}: empty rationale on a stop verdict"


def test_run_phase0_requires_at_least_one_asset():
    with pytest.raises(ValueError):
        run_phase0(
            load_prices=lambda a: _noise_prices(1),
            assets=(),
            lookback=_LOOKBACK,
            horizon_bars=_HORIZON_BARS,
            tail_moneyness=_TAIL_MONEYNESS,
            feature_fn=lambda df, anchors: np.zeros((len(anchors), 1)),
        )


def test_json_safe_maps_non_finite_floats_to_null():
    _json_safe = _phase0._json_safe
    assert _json_safe(float("nan")) is None
    assert _json_safe(float("inf")) is None
    assert _json_safe(1.5) == 1.5
    assert _json_safe({"a": float("nan"), "b": [1.0, float("-inf")]}) == {
        "a": None,
        "b": [1.0, None],
    }


def test_causal_features_no_lookahead():
    # Truncating the price frame after an anchor must not change that anchor's
    # own feature vector — the causal-features helper must not peek forward.
    _causal_features = _phase0._causal_features
    df = _regime_prices(33)
    anchor = 500
    anchors = np.array([anchor])
    full = _causal_features(df, anchors)
    truncated = _causal_features(df.iloc[: anchor + 1].reset_index(drop=True), anchors)
    assert np.allclose(full, truncated)


def test_causal_features_shape():
    _causal_features = _phase0._causal_features
    df = _regime_prices(34)
    anchors = np.array([100, 200, 300])
    feats = _causal_features(df, anchors)
    assert feats.shape == (3, 3)
    assert np.all(np.isfinite(feats))
