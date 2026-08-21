"""P-A7-6b pins: the remaining pre-launch artifacts — prompt-envelope
equality (§2.4), the §2.9 decision-level null MC (the canary K=8/H=2
re-verification under the A7 alphabet), slot-budget arithmetic,
extension-composition independence (§2.7), and the η freeze.
"""

from __future__ import annotations

import pytest


class TestEnvelopeEquality:
    def test_arms_differ_only_in_token_bytes(self):
        from sibyl.research.rsi_experiment.a7_prelaunch import envelope_equality_artifact

        art = envelope_equality_artifact()
        assert art["ok"] is True
        assert art["record_width"] > 0
        assert art["n_cases"] >= 10  # every token × params/abstain, both arms
        # every observed differing byte span sits inside the token field
        assert art["max_span_outside_token_field"] == 0
        # round 22 (four legs): the FULL prompt_v3 envelope is certified,
        # not just single records — history incl. abstain, joins, nonce
        assert art["envelope_length"] > art["record_width"] * art["n_history_lines"]
        assert art["envelope_diffs_outside_token_fields"] == 0
        assert art["n_history_lines"] >= 6
        assert len(art["skeleton_sha256"]) == 64

    def test_artifact_detects_a_width_break(self, monkeypatch):
        # mutation pin: a tokenizer-hostile rendering (variable width) must
        # redden the artifact, proving it measures rather than asserts
        import sibyl.research.rsi_experiment.a7_prelaunch as mod

        def bad_render(params, token_key):
            from sibyl.research.rsi_experiment.a7_channel import render_attempt

            out = render_attempt(params, token_key)
            return out + ("!" if token_key == "m3" else "")

        monkeypatch.setattr(mod, "render_attempt", bad_render)
        art = mod.envelope_equality_artifact()
        assert art["ok"] is False


class TestDecisionNullMc:
    def _run(self, **over):
        from sibyl.research.rsi_experiment.a7_prelaunch import decision_null_mc

        kw = {
            "alpha_pass": 0.10,
            "k_pairs": 8,
            "h_blocks": 2,
            "slots_per_block": 20,
            "n_mc": 400,
            "seed": 11,
            "alpha_decision": 0.0240,
        }
        kw.update(over)
        return decision_null_mc(**kw)

    def test_null_rate_is_small_and_ci_bounded(self):
        art = self._run()
        assert art["n_mc"] == 400
        assert 0.0 <= art["rate"] < 0.10
        lo, hi = art["rate_ci95"]
        assert 0.0 <= lo <= art["rate"] <= hi <= 1.0

    def test_certificate_check_directions(self):
        art = self._run()
        band_n = art["a5_band_n"]
        assert band_n == 200
        # implied promotions at the band + the two §2.9 directions
        assert art["implied_promotions_in_band"] == pytest.approx(art["rate"] * band_n)
        assert isinstance(art["within_ceiling"], bool)
        assert isinstance(art["non_inert"], bool)

    def test_determinism(self):
        assert self._run()["rate"] == self._run()["rate"]

    def test_alpha_one_forces_degenerate_high_rate_machinery_visible(self):
        # mutation pin: with every slot passing, slopes are all zero and the
        # sign-flip conjunction cannot fire — the MC must show rate 0, NOT
        # crash, proving it runs the real decision machinery end-to-end
        art = self._run(alpha_pass=1.0, n_mc=50)
        assert art["rate"] == 0.0

    def test_combined_freeze_bit_present(self):
        art = self._run()
        assert art["ok"] == (art["within_ceiling"] and art["non_inert"])

    def test_degenerate_configs_refuse(self):
        with pytest.raises(ValueError, match="degenerate"):
            self._run(n_mc=0)
        with pytest.raises(ValueError, match="degenerate"):
            self._run(h_blocks=1)
        with pytest.raises(ValueError, match="outside"):
            self._run(alpha_pass=1.5)


class TestPrelaunchBundle:
    def test_bundle_aggregates_one_gate_bit(self):
        from sibyl.research.rsi_experiment.a7_prelaunch import prelaunch_bundle

        b = prelaunch_bundle(mc_seed=3, independence_seed=5, n_mc=300)
        for key in (
            "envelope",
            "decision_null_mc",
            "extension_independence",
            "slot_budget",
            "eta_freeze",
        ):
            assert key in b
        assert b["ok"] == (
            b["envelope"]["ok"]
            and b["decision_null_mc"]["ok"]
            and b["extension_independence"]["ok"]
        )


class TestSlotBudget:
    def test_arithmetic_matches_the_amendment(self):
        from sibyl.research.rsi_experiment.a7_prelaunch import slot_budget_artifact

        art = slot_budget_artifact()
        assert art["slots_per_stream_per_round"] == 640  # 16 units × 2 × 20
        assert art["calls_per_round"] == 1920  # 3 streams
        assert art["min_rounds"] == 3 and art["max_rounds"] == 6
        assert art["calls_at_min_rounds"] == 5760
        assert art["calls_at_cap"] == 11520
        # the §2.2 floors this budget must be able to satisfy
        assert art["floors"]["min_ref_gated"] == 300
        assert art["floors"]["min_bar_training_blocks"] == 40
        assert art["floors"]["min_validation_blocks_per_stream"] == 20


class TestExtensionCompositionIndependence:
    def test_triggers_uncorrelated_with_validation_ranks(self):
        from sibyl.research.rsi_experiment.a7_prelaunch import (
            extension_composition_independence,
        )

        art = extension_composition_independence(n_synthetic=200, seed=7)
        assert art["n_synthetic"] == 200
        assert abs(art["correlation"]) <= art["correlation_bound"]
        assert art["ok"] is True

    def test_coupled_counts_redden_through_the_real_trigger(self):
        # round 22 (OpenAI/Grok): the knob must redden through the REAL
        # extension_triggers — the old duplicate-share knob was provably
        # inert (coupled range could never cross the 0.50 ceiling) and its
        # test passed only via a patched trigger
        from sibyl.research.rsi_experiment.a7_prelaunch import (
            extension_composition_independence,
        )

        art = extension_composition_independence(
            n_synthetic=200, seed=7, couple_counts_to_ranks=True
        )
        assert art["ok"] is False

    def test_tiny_n_refuses(self):
        from sibyl.research.rsi_experiment.a7_prelaunch import (
            extension_composition_independence,
        )

        with pytest.raises(ValueError, match="too small"):
            extension_composition_independence(n_synthetic=5, seed=7)


class TestEtaFreeze:
    def test_eta_matches_the_world_machinery_default(self):
        from sibyl.research.rsi_experiment.a7_prelaunch import eta_freeze_artifact

        art = eta_freeze_artifact()
        assert art["eta"] == 0.10
        assert art["world"] == "truth_noise_market"
        assert art["role"] == "yoked diagnostic only — S-only, never fed, never a criterion"
