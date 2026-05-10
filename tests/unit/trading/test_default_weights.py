"""Invariants on the Festina DEFAULT_WEIGHTS table.

The weight table is a single source of truth for the canonical Festina
composite. Adding/removing/promoting a source touches this table; these
tests fail loudly on the kinds of change that silently break composite
math (e.g. weights summing to 0.97, a negative shadow weight, or a
typo'd source key).
"""

from __future__ import annotations

import math

import pytest

from sibyl.trading.festina import DEFAULT_WEIGHTS, ConvictionComposite, FestinaConfig


class TestDefaultWeightsInvariants:
    def test_weights_sum_to_one(self):
        # Composite normalizes internally, but a non-1.0 sum here means
        # either an arithmetic mistake at the source list or a missed
        # rebalance after promoting a shadow source. Either way: catch it
        # at unit-test time, not in a paper run.
        assert math.isclose(sum(DEFAULT_WEIGHTS.values()), 1.0, abs_tol=1e-9)

    def test_all_weights_non_negative(self):
        # Negative weights would invert a source's contribution to the
        # composite (a bullish reading would push the composite bearish).
        # FestinaConfig.__post_init__ rejects them, but we want the
        # invariant on the canonical table too.
        for source, weight in DEFAULT_WEIGHTS.items():
            assert weight >= 0.0, f"{source} has negative weight {weight}"

    def test_canonical_seven_sources_at_positive_weight(self):
        # The 7 originally-promoted sources all carry positive weight;
        # ADR-002's composite isn't a Festina composite without them.
        canonical = {
            "equities_v7",
            "accumulation",
            "dark_pool",
            "analyst",
            "options_flow",
            "fundamentals",
            "insider",
        }
        for source in canonical:
            assert source in DEFAULT_WEIGHTS, f"missing canonical source {source}"
            assert DEFAULT_WEIGHTS[source] > 0.0, f"canonical source {source} demoted to 0.0"

    def test_ocaml_shadow_sources_present_at_zero_weight(self):
        # Stream 2 promotes vol_term/vrp/stress_headroom into the table at
        # 0.0 (shadow). Catching the regression where someone accidentally
        # removes them or assigns a non-zero weight without the IC study.
        for shadow in ("vol_term", "vrp", "stress_headroom"):
            assert shadow in DEFAULT_WEIGHTS, f"missing shadow source {shadow}"
            assert DEFAULT_WEIGHTS[shadow] == 0.0, (
                f"shadow source {shadow} weight {DEFAULT_WEIGHTS[shadow]} != 0.0 — "
                f"promotion requires walk-forward IC validation, not a defaults edit"
            )


class TestComposeWithDefaults:
    def test_composite_constructs_with_defaults(self):
        # End-to-end: defaults survive FestinaConfig validation.
        ConvictionComposite(FestinaConfig(min_sources=1))

    def test_normalized_weights_sum_to_one(self):
        # ConvictionComposite renormalizes internally; with the
        # DEFAULT_WEIGHTS sum already == 1.0, the normalized weights
        # should match the inputs exactly.
        comp = ConvictionComposite(FestinaConfig(min_sources=1))
        normalized = comp.weights
        assert math.isclose(sum(normalized.values()), 1.0, abs_tol=1e-9)
        for source, weight in DEFAULT_WEIGHTS.items():
            assert normalized[source] == pytest.approx(weight, abs=1e-9)


class TestShadowSourceOnlyDoesNotDivideByZero:
    """Regression: passing only zero-weight shadow sources used to trigger
    a ZeroDivisionError in ConvictionComposite._score_ticker because the
    redistribute branch divided by `1 - sum(missing_weights)`, which is
    0 when every present source has weight 0. Surfaced when wiring the
    OCaml shadow CLI (`sibyl festina run --vol-term-predictions ...`)
    with min_sources=1.
    """

    def test_only_shadow_source_present_returns_zero_composite(self):
        from datetime import UTC, datetime

        from sibyl.trading.festina import SignalValue

        comp = ConvictionComposite(FestinaConfig(min_sources=1))
        now = datetime(2026, 5, 1, tzinfo=UTC)
        readings = {
            "vol_term": {
                "AAPL": SignalValue(
                    magnitude=0.5,
                    decay=1.0,
                    acceleration=0.0,
                    source="vol_term",
                    observed_at=now,
                ),
            }
        }
        scored = comp.score(readings, now=now)
        # Should not raise; should produce a zero composite (the source's
        # weight is 0.0, so its contribution is mathematically 0).
        assert "AAPL" in scored
        assert scored["AAPL"].composite == pytest.approx(0.0)
