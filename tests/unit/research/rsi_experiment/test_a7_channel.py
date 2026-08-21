"""P-A7-2 pins: the canonical per-attempt record rendering, the prompt-v3
envelope, and the byte-identity invariant across feedback conditions.

Amendment §2.4 (IN FORCE): every attempted slot renders exactly one record
``(triple) -> TOKEN`` — including duplicates and abstains; record count,
order, and format identical across arms; ONLY the 4-byte token field
differs by condition (own true tokens / sentinel NONE / donor-permuted).
"""

from __future__ import annotations

import pytest

from sibyl.research.rsi_experiment.a7_constants import (
    FEED_TOKEN_WIDTH,
    SENTINEL_TOKEN,
    TOKEN_RENDERINGS,
)


class TestRenderAttempt:
    def test_param_attempt_renders_canonically_fixed_width(self):
        """Numeric fields are FIXED WIDTH (zero-padded nu, signed shift):
        a param render's byte length must not vary with value magnitude or
        sign, or values become a length side channel vs abstains."""
        from sibyl.research.rsi_experiment.a7_channel import render_attempt

        line = render_attempt({"nu": 3.5, "scale_mult": 1.2, "shift_sd": 0.1}, "m2")
        assert line == "(nu=03.500000, scale_mult=1.200000, shift_sd=+0.100000) -> MRG2"
        wide = render_attempt({"nu": 50.0, "scale_mult": 0.5, "shift_sd": -1.0}, "m1")
        assert wide == "(nu=50.000000, scale_mult=0.500000, shift_sd=-1.000000) -> MRG1"
        assert len(line) == len(wide)

    def test_abstain_attempt_renders_fixed_width_placeholder(self):
        """The abstain record must occupy the SAME byte width as a param
        record, or attempt-type becomes a length side channel."""
        from sibyl.research.rsi_experiment.a7_channel import render_attempt

        param = render_attempt({"nu": 3.5, "scale_mult": 1.2, "shift_sd": 0.1}, "ineligible")
        abstain = render_attempt(None, "ineligible")
        assert len(abstain) == len(param)
        assert abstain.endswith("-> INEL")
        assert "abstain" in abstain

    def test_token_field_is_the_sole_variable_bytes(self):
        """Same attempt under every token value: byte length identical;
        the strings differ ONLY in the trailing FEED_TOKEN_WIDTH bytes."""
        from sibyl.research.rsi_experiment.a7_channel import render_attempt

        params = {"nu": 21.0, "scale_mult": 0.9, "shift_sd": -0.25}
        rendered = [render_attempt(params, k) for k in TOKEN_RENDERINGS] + [
            render_attempt(params, None)  # sentinel condition
        ]
        lengths = {len(r) for r in rendered}
        assert len(lengths) == 1
        stems = {r[:-FEED_TOKEN_WIDTH] for r in rendered}
        assert len(stems) == 1
        assert rendered[-1].endswith(SENTINEL_TOKEN)

    def test_unknown_token_key_raises(self):
        from sibyl.research.rsi_experiment.a7_channel import render_attempt

        with pytest.raises(KeyError):
            render_attempt({"nu": 3.0, "scale_mult": 1.0, "shift_sd": 0.0}, "pass")

    def test_out_of_box_params_fail_closed(self):
        """Round 13 (Kimi F1): the width invariant is ENFORCED at the
        choke point — an out-of-box or NaN triple raises, never renders a
        wider stem."""
        from sibyl.research.rsi_experiment.a7_channel import render_attempt

        for bad in (
            {"nu": 100.0, "scale_mult": 1.0, "shift_sd": 0.0},
            {"nu": 3.0, "scale_mult": 10.0, "shift_sd": 0.0},
            {"nu": 3.0, "scale_mult": 1.0, "shift_sd": -12.0},
            {"nu": float("nan"), "scale_mult": 1.0, "shift_sd": 0.0},
        ):
            with pytest.raises(ValueError):
                render_attempt(bad, "m1")

    def test_canonical_key_is_the_rendered_identity(self):
        """Round 13 (Kimi F3): the dedup key IS the 6-decimal rendered
        tuple, with −0.0 normalized — rendering and dedup are one
        function."""
        from sibyl.research.rsi_experiment.a7_channel import canonical_key

        a = canonical_key({"nu": 3.5000001, "scale_mult": 1.2, "shift_sd": -0.0})
        b = canonical_key({"nu": 3.5, "scale_mult": 1.2, "shift_sd": 0.0})
        assert a == b == (3.5, 1.2, 0.0)
        assert canonical_key({"nu": 3.5000006, "scale_mult": 1.2, "shift_sd": 0.0}) != a


class TestPromptV3:
    def test_prompt_contains_the_frozen_surfaces(self):
        from sibyl.research.rsi_experiment.a7_channel import prompt_v3, render_attempt

        lines = [
            render_attempt({"nu": 3.5, "scale_mult": 1.2, "shift_sd": 0.1}, "m1"),
            render_attempt(None, "ineligible"),
        ]
        p = prompt_v3(lines, seed=1234567)
        assert "Student-t" in p and "nu (degrees of freedom, 2.1-50)" in p
        assert "MRG1" in p and "-> INEL" in p
        assert "Re-proposing any listed" in p  # anti-duplicate sentence
        assert "MRG3 best" in p  # token legend sentence
        assert "ABSTAIN" in p
        assert "01234567" in p  # nonce zero-padded to 8 (round 13, Kimi F4)

    def test_prompt_no_history_renders_none_yet(self):
        from sibyl.research.rsi_experiment.a7_channel import prompt_v3

        assert "none yet" in prompt_v3([], seed=7)

    def test_prompt_windows_to_last_24_attempts(self):
        from sibyl.research.rsi_experiment.a7_channel import prompt_v3, render_attempt

        lines = [
            render_attempt({"nu": float(i + 3), "scale_mult": 1.0, "shift_sd": 0.0}, "m1")
            for i in range(30)
        ]
        p = prompt_v3(lines, seed=7)
        assert "nu=32.000000" in p  # newest kept
        assert "nu=08.000000" not in p  # 25th-oldest dropped (window 24)

    def test_envelope_byte_identity_across_conditions(self):
        """The §2.4 v2.1 invariant end-to-end: same attempts, three
        conditions (own tokens / sentinel / permuted tokens) ⇒ prompts of
        IDENTICAL byte length differing only inside token fields."""
        from sibyl.research.rsi_experiment.a7_channel import prompt_v3, render_attempt

        params = [
            {"nu": 3.5, "scale_mult": 1.2, "shift_sd": 0.1},
            {"nu": 8.0, "scale_mult": 0.8, "shift_sd": -0.3},
            {"nu": 21.0, "scale_mult": 1.4, "shift_sd": 0.0},
        ]
        own = [render_attempt(p_, t) for p_, t in zip(params, ("m1", "m3", "duplicate"))]
        sentinel = [render_attempt(p_, None) for p_ in params]
        permuted = [render_attempt(p_, t) for p_, t in zip(params, ("m3", "duplicate", "m1"))]
        prompts = [prompt_v3(x, seed=99) for x in (own, sentinel, permuted)]
        assert len({len(p) for p in prompts}) == 1
        diff_positions = [i for i, (a, b) in enumerate(zip(prompts[0], prompts[1])) if a != b]
        # every differing byte sits inside a token field: 3 attempts ×
        # at most FEED_TOKEN_WIDTH bytes each
        assert 0 < len(diff_positions) <= 3 * FEED_TOKEN_WIDTH

    def test_template_hash_constant_pins_the_skeleton(self):
        from sibyl.research.rsi_experiment.a7_channel import (
            PROMPT_V3_SKELETON_SHA256,
            prompt_skeleton_sha256,
        )

        assert prompt_skeleton_sha256() == PROMPT_V3_SKELETON_SHA256


class TestSlotRecordA7Fields:
    def test_record_carries_score_fields_default_none(self):
        from sibyl.research.rsi_experiment.state import Arm, ProposalSlot, SlotRecord

        rec = SlotRecord(ProposalSlot(pair_id=0, arm=Arm.ADAPTIVE, block=0, slot_index=3))
        assert rec.score_s_bits is None
        assert rec.leg_d_bits is None
        assert rec.distance_nats is None
        assert rec.fed_token is None
        row = rec.to_row()
        assert "score_s_bits" in row and "fed_token" in row

    def test_from_row_tolerates_a6_era_rows(self):
        """Round 13 (Kimi F2): an A6-archive row WITHOUT the four A7 keys
        must restore with all four None — resume-from-archive is exactly
        the hazard class this pins."""
        from sibyl.research.rsi_experiment.state import Arm, ProposalSlot, SlotRecord, SlotStatus

        a6_row = SlotRecord(ProposalSlot(pair_id=1, arm=Arm.FROZEN, block=1, slot_index=7))
        a6_row.finalize(SlotStatus.FAIL, verdict_class="fail")
        legacy = {
            k: v
            for k, v in a6_row.to_row().items()
            if k not in ("score_s_bits", "leg_d_bits", "distance_nats", "fed_token")
        }
        rec = SlotRecord.from_row(legacy)
        assert rec.score_s_bits is None
        assert rec.leg_d_bits is None
        assert rec.distance_nats is None
        assert rec.fed_token is None
        assert rec.status is SlotStatus.FAIL

    def test_fed_token_none_string_survives_round_trip(self):
        """Round 13 (Kimi F7b): fed 'NONE' (the sentinel STRING) and unset
        None must never collapse into each other through serialization."""
        from sibyl.research.rsi_experiment.state import Arm, ProposalSlot, SlotRecord, SlotStatus

        rec = SlotRecord(ProposalSlot(pair_id=0, arm=Arm.ADAPTIVE, block=0, slot_index=1))
        rec.finalize(SlotStatus.GATED_SCORED)
        rec.fed_token = "NONE"
        restored = SlotRecord.from_row(rec.to_row())
        assert restored.fed_token == "NONE"
        assert restored.fed_token is not None
