"""P-A7-2b pins: the A7 slot pipeline — score() in place of the bootstrap
gate, per-attempt token feeding, canonical-key dedup, params persistence,
and the frozen-arm sentinel condition.
"""

from __future__ import annotations

import json
import math
import random

import numpy as np
import pytest

from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate
from sibyl.research.rsi_experiment.state import Arm, ExperimentConfig, SlotStatus


def _norm_cdf(z: float) -> float:
    return 0.5 * math.erfc(-z / math.sqrt(2.0))


def _make_batch(n_events: int = 24, n_days: int = 3, k_brackets: int = 6, seed: int = 3):
    rng = random.Random(seed)
    ladders, realized, days = [], [], []
    for i in range(n_events):
        mu, s = 11.0 + rng.gauss(0, 0.01), 0.004 + 0.001 * rng.random()
        edges = np.linspace(mu - 2.5 * s, mu + 2.5 * s, k_brackets - 1)
        lo = np.concatenate([[-np.inf], edges])
        hi = np.concatenate([edges, [np.inf]])
        raw = np.clip(
            np.array([_norm_cdf((h - mu) / s) for h in hi])
            - np.array([_norm_cdf((lo_e - mu) / s) for lo_e in lo]),
            0,
            None,
        )
        ladders.append(raw / raw.sum())
        realized.append(rng.randrange(k_brackets))
        days.append(i % n_days)
    return EventBatch(ladders, realized, days)


class ScriptedA7Generator:
    """Feeds a script of replies: dicts (proposals), 'ABSTAIN', 'INVALID'.
    Records every feedback-lines list it receives, per call."""

    taxonomy = "scripted_a7"

    def __init__(self, batch: EventBatch, script: list):
        self.batch = batch
        self.script = list(script)
        self.received: list[list[str]] = []

    def propose(self, seed: int, feedback: list[str]):
        from sibyl.research.rsi_experiment.generators import InvalidArtifact, Proposal

        self.received.append(list(feedback))
        item = self.script.pop(0)
        if item == "ABSTAIN":
            return None
        if item == "INVALID":
            raise InvalidArtifact("scripted invalid")
        nu, cm, sh = item["nu"], item["scale_mult"], item["shift_sd"]
        # crude distinct ladders: roll the incumbent by a params-derived
        # offset so distinct triples give distinct, far-from-incumbent
        # ladders (outside the proximity ring)
        k = 1 + int(abs(nu * 10 + cm * 100 + sh * 10)) % 3
        ladders = [np.roll(lad, k) for lad in self.batch.ladders]
        return Proposal(ladders, self.taxonomy, params=dict(item))


def _pair(batch, scripts: dict[int, list]):
    from sibyl.research.rsi_experiment.runner import PairState

    cfg = ExperimentConfig()
    g0 = ScriptedA7Generator(batch, scripts[0])
    g1 = ScriptedA7Generator(batch, scripts[1])
    pair = PairState.create(0, g0, g1, cfg)
    return pair, cfg


TRIPLE_A = {"nu": 3.5, "scale_mult": 1.2, "shift_sd": 0.1}
TRIPLE_B = {"nu": 8.0, "scale_mult": 0.8, "shift_sd": -0.3}
TRIPLE_A_DUP = {"nu": 3.5000001, "scale_mult": 1.2, "shift_sd": 0.1}  # same 6dp key


class TestA7Block:
    def _run(self, scripts_per_physical, slots=4, monkeypatch=None):
        from sibyl.research.rsi_experiment.runner import run_a7_block

        batch = _make_batch()
        gate = FrozenGate(batch)
        pair, cfg = _pair(batch, scripts_per_physical)
        cfg = ExperimentConfig(slots_per_block=slots)
        if monkeypatch is not None:
            monkeypatch.setattr(
                FrozenGate,
                "evaluate",
                lambda *a, **k: (_ for _ in ()).throw(AssertionError("deploy gate called")),
            )
        results = run_a7_block(pair, 0, gate, cfg)
        return pair, results

    def test_statuses_map_to_tokens_and_deploy_gate_never_runs(self, monkeypatch):
        script = [TRIPLE_A, "ABSTAIN", "INVALID", TRIPLE_A_DUP]
        pair, results = self._run({0: list(script), 1: list(script)}, monkeypatch=monkeypatch)
        for arm in (Arm.ADAPTIVE, Arm.FROZEN):
            recs = results[arm].records
            assert [r.status for r in recs] == [
                SlotStatus.GATED_SCORED,
                SlotStatus.ABSTAINED,
                SlotStatus.INVALID_ARTIFACT,
                SlotStatus.DUPLICATE,
            ]
            assert recs[0].fed_token in ("MRG1", "MRG2", "MRG3")
            assert recs[1].fed_token == "INEL"
            assert recs[2].fed_token == "INEL"
            assert recs[3].fed_token == "DUPE"

    def test_scored_slot_persists_score_and_params(self, monkeypatch):
        pair, results = self._run(
            {0: [TRIPLE_A, TRIPLE_B, "ABSTAIN", "ABSTAIN"], 1: ["ABSTAIN"] * 4},
            monkeypatch=monkeypatch,
        )
        rec = results[Arm.ADAPTIVE].records[0]
        assert rec.score_s_bits is not None and rec.score_s_bits < 0
        assert rec.leg_d_bits is not None and len(rec.leg_d_bits) == 11
        assert rec.distance_nats is not None and rec.distance_nats > 1e-3
        assert rec.params == TRIPLE_A
        assert rec.min_leg_lb is None  # the deploy statistic never computed

    def test_duplicate_detected_by_canonical_key(self, monkeypatch):
        """TRIPLE_A_DUP differs at 1e-7 — same rendered identity, so it
        must be a DUPLICATE per the round-13 canonical_key contract."""
        pair, results = self._run(
            {0: [TRIPLE_A, TRIPLE_A_DUP, "ABSTAIN", "ABSTAIN"], 1: ["ABSTAIN"] * 4},
            monkeypatch=monkeypatch,
        )
        recs = results[Arm.ADAPTIVE].records
        assert recs[0].status is SlotStatus.GATED_SCORED
        assert recs[1].status is SlotStatus.DUPLICATE

    def test_frozen_arm_sees_sentinel_lines_adaptive_sees_tokens(self, monkeypatch):
        script = [TRIPLE_A, TRIPLE_B, "ABSTAIN", "ABSTAIN"]
        pair, _ = self._run({0: list(script), 1: list(script)}, monkeypatch=monkeypatch)
        adaptive_gen = pair.generator(Arm.ADAPTIVE)
        frozen_gen = pair.generator(Arm.FROZEN)
        # third call in each arm saw two prior attempt lines
        a_lines = adaptive_gen.received[2]
        f_lines = frozen_gen.received[2]
        assert len(a_lines) == len(f_lines) == 2
        assert all(ln.endswith("NONE") for ln in f_lines)
        assert not any(ln.endswith("NONE") for ln in a_lines)
        # identical stems: only the token bytes differ across conditions
        assert [ln[:-4] for ln in a_lines] == [ln[:-4] for ln in f_lines]

    def test_attempt_records_include_non_scored_attempts(self, monkeypatch):
        script = ["ABSTAIN", "INVALID", TRIPLE_A, "ABSTAIN"]
        pair, _ = self._run({0: list(script), 1: list(script)}, monkeypatch=monkeypatch)
        gen = pair.generator(Arm.ADAPTIVE)
        # 4th call saw 3 records: abstain, invalid placeholder, scored
        lines = gen.received[3]
        assert len(lines) == 3
        assert "abstain" in lines[0]
        assert "abstain" in lines[1]  # invalid renders the placeholder stem too
        assert "nu=03.500000" in lines[2]

    def test_error_slot_keeps_attempt_alignment(self, monkeypatch):
        """Round 14 (6 legs convergent): an ERROR must still append one
        placeholder attempt — the attempt list IS the prompt, so a missing
        entry would desynchronize record↔attempt alignment and break the
        §2.4 count identity for the rest of the trajectory."""

        class _Boom(ScriptedA7Generator):
            def propose(self, seed, feedback):
                if self.script and self.script[0] == "BOOM":
                    self.script.pop(0)
                    self.received.append(list(feedback))
                    raise RuntimeError("scripted crash")
                return super().propose(seed, feedback)

        from sibyl.research.rsi_experiment.runner import PairState, run_a7_block

        batch = _make_batch()
        gate = FrozenGate(batch)
        cfg = ExperimentConfig(slots_per_block=3)
        g0 = _Boom(batch, [TRIPLE_A, "BOOM", "ABSTAIN"])
        g1 = _Boom(batch, [TRIPLE_A, TRIPLE_B, "ABSTAIN"])
        pair = PairState.create(0, g0, g1, cfg)
        results = run_a7_block(pair, 0, gate, cfg)
        for arm in (Arm.ADAPTIVE, Arm.FROZEN):
            recs = results[arm].records
            assert len(pair.attempts[arm]) == len(recs) == 3
        boom_arm = next(
            arm
            for arm in (Arm.ADAPTIVE, Arm.FROZEN)
            if any(r.status is SlotStatus.ERROR for r in results[arm].records)
        )
        err = next(r for r in results[boom_arm].records if r.status is SlotStatus.ERROR)
        assert err.fed_token == "INEL"
        assert pair.attempts[boom_arm][err.slot.slot_index] == (None, "ineligible")

    def test_duplicate_after_ineligible_is_duplicate(self, monkeypatch):
        """Round 14 (Kimi F2): dedup domain = PROPOSED. A proposal whose
        first appearance was ineligible consumes its key — the repeat is
        DUPLICATE, never INELIGIBLE_* again."""
        from sibyl.research.rsi_experiment.runner import PairState, run_a7_block

        batch = _make_batch()
        gate = FrozenGate(batch)
        cfg = ExperimentConfig(slots_per_block=2)

        class _Hug(ScriptedA7Generator):
            def propose(self, seed, feedback):
                self.received.append(list(feedback))
                self.script.pop(0)
                # exact-distance construction (cf. test_a7_score): realized
                # cell scaled by e^d, largest other cell debited — distance
                # 5e-4 nats: inside the 1e-3 ring, far outside identity 1e-9
                d = 5e-4
                ladders = []
                for lad, r in zip(self.batch.ladders, self.batch.realized):
                    chal = lad.copy()
                    delta = chal[r] * (math.exp(d) - 1.0)
                    chal[r] += delta
                    j = int(np.argmax([v if k != r else -1 for k, v in enumerate(chal)]))
                    chal[j] -= delta
                    ladders.append(chal)
                from sibyl.research.rsi_experiment.generators import Proposal

                return Proposal(ladders, self.taxonomy, params=dict(TRIPLE_A))

        g0 = _Hug(batch, [1, 2])
        g1 = _Hug(batch, [1, 2])
        pair = PairState.create(0, g0, g1, cfg)
        results = run_a7_block(pair, 0, gate, cfg)
        recs = results[Arm.ADAPTIVE].records
        assert recs[0].status is SlotStatus.INELIGIBLE_PROXIMITY
        assert recs[0].fed_token == "INEL"
        assert recs[1].status is SlotStatus.DUPLICATE

    def test_paramsless_proposal_fails_closed_as_invalid(self, monkeypatch):
        """Round 14 (Kimi F3): a non-abstain proposal without params must
        become INVALID_ARTIFACT — never scored, never dedup-bypassed."""
        from sibyl.research.rsi_experiment.generators import Proposal
        from sibyl.research.rsi_experiment.runner import PairState, run_a7_block

        batch = _make_batch()
        gate = FrozenGate(batch)
        cfg = ExperimentConfig(slots_per_block=1)

        class _NoParams(ScriptedA7Generator):
            def propose(self, seed, feedback):
                self.received.append(list(feedback))
                return Proposal([np.roll(lad, 1) for lad in self.batch.ladders], self.taxonomy)

        g0 = _NoParams(batch, [1])
        g1 = _NoParams(batch, [1])
        pair = PairState.create(0, g0, g1, cfg)
        results = run_a7_block(pair, 0, gate, cfg)
        for arm in (Arm.ADAPTIVE, Arm.FROZEN):
            rec = results[arm].records[0]
            assert rec.status is SlotStatus.INVALID_ARTIFACT
            assert pair.attempts[arm][0] == (None, "ineligible")

    def test_run_a7_block_enforces_block_order(self, monkeypatch):
        from sibyl.research.rsi_experiment.runner import HarnessInvariant, run_a7_block

        batch = _make_batch()
        gate = FrozenGate(batch)
        pair, _ = _pair(batch, {0: ["ABSTAIN"] * 8, 1: ["ABSTAIN"] * 8})
        cfg = ExperimentConfig(slots_per_block=2)
        run_a7_block(pair, 0, gate, cfg)
        with pytest.raises(HarnessInvariant):
            run_a7_block(pair, 0, gate, cfg)


class TestA7Generator:
    def test_a7_generator_uses_prompt_v3(self, monkeypatch):
        from sibyl.research.rsi_experiment.a7_channel import render_attempt
        from sibyl.research.rsi_experiment.generators import A7LlmDensityGenerator

        captured: dict = {}

        class _FakeClient:
            def __init__(self, *a, **k):
                self.messages = self

            def create(self, **kwargs):
                captured["prompt"] = kwargs["messages"][0]["content"]

                class _B:
                    type = "text"
                    text = json.dumps({"nu": 5.0, "scale_mult": 1.1, "shift_sd": 0.2})

                class _R:
                    content = [_B()]

                return _R()

        import sibyl.claude_cli as _cli

        monkeypatch.setattr(_cli, "Anthropic", _FakeClient)
        geom = __import__(
            "sibyl.research.rsi_experiment.generators", fromlist=["FittedGeometry"]
        ).FittedGeometry(
            [11.0],
            [0.004],
            [np.array([-np.inf, 11.0])],
            [np.array([11.0, np.inf])],
        )
        gen = A7LlmDensityGenerator(geom)
        line = render_attempt(TRIPLE_A, "m2")
        proposal = gen.propose(4242, [line])
        assert proposal is not None and proposal.params == {
            "nu": 5.0,
            "scale_mult": 1.1,
            "shift_sd": 0.2,
        }
        assert "MRG2" in captured["prompt"]  # attempt line rendered through
        assert "MRG3 best" in captured["prompt"]  # v3 legend present
        assert "00004242" in captured["prompt"]  # zero-padded nonce
