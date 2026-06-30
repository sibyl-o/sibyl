"""Tests for the futures macro-regime exposure overlay (4a)."""

from __future__ import annotations

import pytest

from sibyl.trading.futures.macro_regime_overlay import (
    RegimeMultiplierParams,
    load_macro_regime,
    macro_regime_multiplier,
)


def test_calm_regime_is_full_exposure():
    # low VIX, upward-sloping curve → no de-risk
    assert macro_regime_multiplier(15.0, 50.0) == 1.0


def test_elevated_vix_trims():
    assert macro_regime_multiplier(25.0, 50.0) == pytest.approx(0.70)


def test_high_vix_trims_hard():
    assert macro_regime_multiplier(32.0, 50.0) == pytest.approx(0.40)


def test_inverted_curve_trims():
    assert macro_regime_multiplier(15.0, -30.0) == pytest.approx(0.75)


def test_high_vix_and_inverted_curve_compound_but_floored():
    # 0.40 × 0.75 = 0.30, above the 0.25 floor
    assert macro_regime_multiplier(35.0, -50.0) == pytest.approx(0.30)


def test_floor_is_respected():
    params = RegimeMultiplierParams(vix_high_scalar=0.2, curve_inverted_scalar=0.2, floor=0.25)
    assert macro_regime_multiplier(40.0, -10.0, params) == 0.25  # 0.04 floored to 0.25


def test_missing_inputs_fail_open():
    # No data → full exposure (never a surprise de-risk)
    assert macro_regime_multiplier(None, None) == 1.0
    assert macro_regime_multiplier(None, -50.0) == pytest.approx(0.75)
    assert macro_regime_multiplier(35.0, None) == pytest.approx(0.40)


def test_multiplier_never_exceeds_one():
    # Risk-OFF only: even a "calm" regime can't lever up.
    assert macro_regime_multiplier(5.0, 200.0) == 1.0


class _FakeProvider:
    def __init__(self, vals):
        self._vals = vals

    def load(self):
        return {"macro": object()}

    def latest_value(self, macro, series, as_of):
        return self._vals.get(series)


def test_load_macro_regime_computes_curve_bps():
    p = _FakeProvider({"VIXCLS": 22.0, "DGS10": 4.5, "DGS2": 4.0})
    vix, curve_bps = load_macro_regime(p, "2026-06-29")
    assert vix == 22.0
    assert curve_bps == pytest.approx(50.0)  # (4.5 - 4.0) * 100


def test_load_macro_regime_failsoft_on_missing():
    p = _FakeProvider({"VIXCLS": None, "DGS10": None, "DGS2": None})
    assert load_macro_regime(p, "2026-06-29") == (None, None)


def test_load_macro_regime_failsoft_on_raise():
    class _Boom:
        def load(self):
            raise RuntimeError("no parquet")

    assert load_macro_regime(_Boom(), "2026-06-29") == (None, None)
