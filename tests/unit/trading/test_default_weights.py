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

    def test_ocaml_sources_promoted_to_production_weight(self):
        # 2026-05-28: vol_term/vrp/stress_headroom promoted out of shadow
        # (operator discretion per docs/runbooks/festina_ocaml_shadow_soak.md).
        # They now carry the runbook's starting allocation. Pins the
        # promotion so a future defaults edit can't silently demote them
        # back to 0.0 without a visible test change.
        expected = {"vol_term": 0.05, "vrp": 0.05, "stress_headroom": 0.10}
        for source, weight in expected.items():
            assert source in DEFAULT_WEIGHTS, f"missing OCaml source {source}"
            assert DEFAULT_WEIGHTS[source] == pytest.approx(weight), (
                f"OCaml source {source} weight {DEFAULT_WEIGHTS[source]} != {weight}"
            )
        # OCaml allocation totals 20% of the composite.
        ocaml_total = sum(DEFAULT_WEIGHTS[s] for s in expected)
        assert ocaml_total == pytest.approx(0.20)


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


class TestSingleSourceDoesNotDivideByZero:
    """Regression: passing only one source with min_sources=1 used to risk
    a ZeroDivisionError in ConvictionComposite._score_ticker (the
    redistribute branch divided by `1 - sum(missing_weights)`).

    2026-05-28: vol_term was promoted from 0.0 → 0.05, so a vol_term-only
    reading now produces a NON-zero composite (it's the sole present
    source, so its weight normalizes to 1.0 → composite == magnitude).
    The divide-by-zero safety is still exercised — the call must not raise.
    """

    def test_only_ocaml_source_present_returns_nonzero_no_raise(self):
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
        # Must not raise. vol_term now carries weight (0.05), and as the
        # sole present source its normalized weight is 1.0 → composite ==
        # magnitude × decay = 0.5.
        assert "AAPL" in scored
        assert scored["AAPL"].composite == pytest.approx(0.5)
