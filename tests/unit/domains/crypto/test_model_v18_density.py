"""Tests for the flag-gated v18 Student-t density seam in CryptoPredictionModel.

The #1 requirement (see .superpowers/sdd/task-3-brief.md, Task 3) is FAIL-SAFE,
DEFAULT OFF: with the flag off (the default) or params.json absent, the model
MUST behave byte-identically to today's lognormal path. This module locks that
identity down, then proves the seam actually routes through v18 when a density
is present.
"""

from __future__ import annotations

import pytest

from sibyl.domains.base import ContractMetadata
from sibyl.domains.crypto.density_v18 import V18Density
from sibyl.domains.crypto.event_ladder import band_probability_single, lognormal_p_above
from sibyl.domains.crypto.model import CryptoPredictionModel


@pytest.fixture
def model() -> CryptoPredictionModel:
    m = CryptoPredictionModel(
        btc_price=100_000.0,
        eth_price=3_000.0,
        btc_vol=0.65,
        eth_vol=0.75,
    )
    m.load()
    return m


def _btc_between(floor: int, cap: int) -> ContractMetadata:
    """Between-bracket BTC metadata (mirrors test_model.py's _btc_between)."""
    return ContractMetadata(
        domain="crypto",
        contract_type="price_between",
        raw_id=f"KXBTC-260301-B{(floor + cap) // 2}",
        extra={
            "asset": "BTC",
            "strike": (floor + cap) // 2,
            "strike_type": "between",
            "floor": float(floor),
            "cap": float(cap),
            "direction": "between",
            "expiry_year": 2027,
            "expiry_month": 1,
            "expiry_day": 1,
        },
    )


class TestFlagOffIsByteIdenticalToLognormal:
    """The critical safety property: flag off (default) ⇒ unchanged behavior."""

    def test_flag_defaults_off(self, model):
        assert model._use_v18_density is False
        assert model._v18_density is None

    def test_band_prob_equals_lognormal_path(self, model):
        meta = _btc_between(90_000, 110_000)
        tte = model._time_to_expiry(meta)
        expected = band_probability_single(
            strike_type="between",
            floor=90_000.0,
            cap=110_000.0,
            p_above=lognormal_p_above(100_000.0, 0.65, tte, rate=model._r),
        )
        got = model.predict_full("KXBTC-v18-off", meta)["probability"]
        # abs=1e-6: _time_to_expiry is wall-clock-based (datetime.now(UTC)), so
        # the two independent calls (test + predict_full) can drift by a few
        # microseconds of TTE — matches test_model.py's existing tolerance for
        # the same identity (test_band_matches_digital_spread).
        assert got == pytest.approx(max(0.01, min(0.99, expected)), abs=1e-6)

    def test_band_prob_method_is_lognormal(self, model):
        meta = _btc_between(90_000, 110_000)
        result = model.predict_full("KXBTC-v18-off", meta)
        assert result["band_prob_method"] == "bs_digital_spread"


class TestFlagOnRoutesThroughV18Density:
    """With a v18 density injected, the band probability must differ (heavier tail)."""

    def test_band_prob_differs_from_lognormal(self, model):
        meta = _btc_between(90_000, 110_000)
        tte = model._time_to_expiry(meta)
        lognormal_expected = band_probability_single(
            strike_type="between",
            floor=90_000.0,
            cap=110_000.0,
            p_above=lognormal_p_above(100_000.0, 0.65, tte, rate=model._r),
        )
        lognormal_expected = max(0.01, min(0.99, lognormal_expected))

        # Directly inject a v18 density on the instance — env-var monkeypatch
        # only takes effect at construction time, so this simulates the
        # flag-ON + loaded-params state without re-constructing the model.
        model._use_v18_density = True
        model._v18_density = {"BTC": V18Density(loc=0.0, c=0.7, nu=3.0)}

        got = model.predict_full("KXBTC-v18-on", meta)["probability"]
        assert got != pytest.approx(lognormal_expected, abs=1e-9)

    def test_band_prob_method_is_studentt(self, model):
        meta = _btc_between(90_000, 110_000)
        model._use_v18_density = True
        model._v18_density = {"BTC": V18Density(loc=0.0, c=0.7, nu=3.0)}
        result = model.predict_full("KXBTC-v18-on", meta)
        assert result["band_prob_method"] == "studentt_digital_spread"

    def test_unmatched_asset_falls_back_to_lognormal(self, model):
        # v18 density present but keyed to a DIFFERENT asset than the contract
        # (ETH, not BTC) — density_source_for must fall back to lognormal for
        # BTC, proving the per-asset lookup (not just "v18 is not None") gates
        # the swap.
        meta = _btc_between(90_000, 110_000)
        tte = model._time_to_expiry(meta)
        expected = band_probability_single(
            strike_type="between",
            floor=90_000.0,
            cap=110_000.0,
            p_above=lognormal_p_above(100_000.0, 0.65, tte, rate=model._r),
        )
        expected = max(0.01, min(0.99, expected))

        model._use_v18_density = True
        model._v18_density = {"ETH": V18Density(loc=0.0, c=0.7, nu=3.0)}

        got = model.predict_full("KXBTC-v18-eth-only", meta)["probability"]
        assert got == pytest.approx(expected, abs=1e-6)
        result = model.predict_full("KXBTC-v18-eth-only", meta)
        assert result["band_prob_method"] == "bs_digital_spread"
