"""Locks in DEFAULT_WEIGHTS shape post-shadow-mode addition (2026-05-10).

Regression guards for:
  * sum == 1.0 (composite math depends on this)
  * 7 live sources unchanged from Festina-Lente reweighting
  * 3 shadow sources present at weight 0.0 for IC-study purposes
"""

from __future__ import annotations

import pytest

from sibyl.trading.festina import DEFAULT_WEIGHTS, ConvictionComposite, FestinaConfig

_LIVE_WEIGHTS = {
    "equities_v7": 0.20,
    "accumulation": 0.20,
    "dark_pool": 0.15,
    "analyst": 0.13,
    "options_flow": 0.11,
    "fundamentals": 0.11,
    "insider": 0.10,
}
_SHADOW_SOURCES = {"vol_term", "vrp", "stress_headroom"}


class TestDefaultWeights:
    def test_sums_to_one(self):
        assert sum(DEFAULT_WEIGHTS.values()) == pytest.approx(1.0)

    def test_live_weights_unchanged(self):
        """Each Festina-Lente weight retained at the documented value.
        Failure here means somebody silently rebalanced live conviction."""
        for source, expected in _LIVE_WEIGHTS.items():
            assert DEFAULT_WEIGHTS[source] == pytest.approx(expected), (
                f"{source} weight changed from documented value"
            )

    def test_shadow_sources_present_at_zero(self):
        for source in _SHADOW_SOURCES:
            assert source in DEFAULT_WEIGHTS, f"shadow source {source!r} missing"
            assert DEFAULT_WEIGHTS[source] == 0.0, (
                f"shadow source {source!r} should have weight 0 for IC study"
            )

    def test_no_unexpected_sources(self):
        """Locks the full source set so a future addition has to update
        this test — surfaces any drift that bypassed the plan."""
        expected = set(_LIVE_WEIGHTS) | _SHADOW_SOURCES
        assert set(DEFAULT_WEIGHTS) == expected


class TestConvictionCompositeAcceptsZeroWeights:
    """Math-safety: zero-weight sources must not break ConvictionComposite."""

    def test_construct_with_default_weights(self):
        # Should not raise — historically the validator rejected weight<0
        # but accepted weight==0; this test locks that in.
        config = FestinaConfig()  # defaults to DEFAULT_WEIGHTS
        composite = ConvictionComposite(config)
        # Internal weights normalized by total (=1.0), so shadow sources
        # remain at exactly 0.0.
        for source in _SHADOW_SOURCES:
            assert composite.weights[source] == 0.0

    def test_normalized_live_weights_preserved(self):
        """With zero shadow weights, live-weight ratios are unchanged."""
        composite = ConvictionComposite(FestinaConfig())
        # Total = 1.0 still; live weights preserve their fractions.
        for source, expected in _LIVE_WEIGHTS.items():
            assert composite.weights[source] == pytest.approx(expected)
