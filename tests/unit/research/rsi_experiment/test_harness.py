"""Tests for the RSI experiment harness — pinning the frozen contracts.

Every test targets a property the pre-registration freezes, with priority on
the failure classes this design has historically produced: criteria that
cannot fail, criteria that fire when nothing is wrong, information leaks
across the arm partition, and ITT denominators that quietly shrink.
"""

from __future__ import annotations

import random

import numpy as np
import pytest

from sibyl.research.rsi_experiment.canary import derive_threshold
from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate, VerdictClass
from sibyl.research.rsi_experiment.generators import (
    FittedGeometry,
    InvalidArtifact,
    NullJitterGenerator,
    Proposal,
)
from sibyl.research.rsi_experiment.runner import PairState, run_block, trend_statistic
from sibyl.research.rsi_experiment.state import (
    Arm,
    ExperimentConfig,
    ProposalSlot,
    SlotRecord,
    SlotStatus,
)
from sibyl.research.rsi_experiment.worlds import incumbent_generated, shuffled_labels

# ---------------- fixtures: a small synthetic geometry -----------------------


def _make_batch(n_events: int = 60, n_days: int = 6, k_brackets: int = 8, seed: int = 3):
    rng = random.Random(seed)
    ladders, realized, days = [], [], []
    mus, sigmas, lo_edges, hi_edges = [], [], [], []
    for i in range(n_events):
        mu, s = 11.0 + rng.gauss(0, 0.01), 0.004 + 0.001 * rng.random()
        edges = np.linspace(mu - 2.5 * s, mu + 2.5 * s, k_brackets - 1)
        lo = np.concatenate([[-np.inf], edges])
        hi = np.concatenate([edges, [np.inf]])
        from scipy.stats import norm

        raw = np.clip(norm.cdf((hi - mu) / s) - norm.cdf((lo - mu) / s), 0, None)
        lad = raw / raw.sum()
        u, acc, pick = rng.random(), 0.0, k_brackets - 1
        for j, p in enumerate(lad):
            acc += float(p)
            if u <= acc:
                pick = j
                break
        ladders.append(lad)
        realized.append(pick)
        days.append(i % n_days)
        mus.append(mu)
        sigmas.append(s)
        lo_edges.append(lo)
        hi_edges.append(hi)
    batch = EventBatch(ladders, realized, days)
    geom = FittedGeometry(mus, sigmas, lo_edges, hi_edges)
    return batch, geom


FAST = ExperimentConfig(b_boot=200, slots_per_block=4)


# ---------------- state / ITT ------------------------------------------------


class TestItt:
    def test_slot_exists_before_generation_and_every_terminal_state_counts(self) -> None:
        """The ITT rule is structural: a record enters the denominator at
        creation, and no terminal status can remove it."""
        rec = SlotRecord(ProposalSlot(0, Arm.ADAPTIVE, 0, 0))
        assert rec.status is SlotStatus.PENDING
        rec.finalize(SlotStatus.ABSTAINED)
        assert rec.status.terminal and not rec.status.is_pass

    def test_a_slot_cannot_be_finalized_twice(self) -> None:
        """Re-finalizing is how a retry would sneak into the denominator."""
        rec = SlotRecord(ProposalSlot(0, Arm.ADAPTIVE, 0, 0))
        rec.finalize(SlotStatus.FAIL)
        with pytest.raises(RuntimeError):
            rec.finalize(SlotStatus.PASS)

    def test_config_hash_changes_on_any_parameter(self) -> None:
        """A1-8: the config lock must actually detect drift."""
        a = ExperimentConfig().config_hash()
        b = ExperimentConfig(slots_per_block=21).config_hash()
        assert a != b

    def test_slot_seed_is_stable_across_processes(self) -> None:
        """BLAKE2b, never salted hashing — the PEP-456 lesson, pinned as a
        literal that must survive a fresh interpreter."""
        seed = ExperimentConfig().slot_seed(ProposalSlot(3, Arm.FROZEN, 7, 11))
        assert seed == 4557992461438756959


# ---------------- gate: the frozen algorithm ---------------------------------


class TestFrozenGate:
    def test_the_incumbent_itself_can_never_pass(self) -> None:
        """Imitation earns exactly 0 on every leg; the identity guard fires
        first. Both layers independently forbid the degenerate pass."""
        batch, _ = _make_batch()
        gate = FrozenGate(batch, FAST)
        verdict = gate.evaluate(batch.ladders, seed=1)
        assert verdict.verdict_class is VerdictClass.INELIGIBLE

    def test_a_pure_recalibration_fails_via_its_own_projection(self) -> None:
        """The tau*-leg meets any temperature challenger at itself — the
        mid-grid hole (panel R2), closed and pinned."""
        batch, _ = _make_batch()
        gate = FrozenGate(batch, FAST)
        chal = [
            np.power(lad, 1.0 / 0.85) / np.power(lad, 1.0 / 0.85).sum() for lad in batch.ladders
        ]
        verdict = gate.evaluate(chal, seed=2)
        assert not verdict.passed
        assert verdict.legs is not None
        # the projection found the challenger's temperature
        assert verdict.tau_star == pytest.approx(0.85, abs=0.02)

    def test_null_jitter_rarely_passes(self) -> None:
        """The measured property (C3b: 1/100). At test scale we only assert
        the direction: a handful of jitter draws must not ALL pass."""
        batch, geom = _make_batch()
        gate = FrozenGate(batch, FAST)
        gen = NullJitterGenerator(geom)
        passes = 0
        for s in range(5):
            prop = gen.propose(s, [])
            assert prop is not None
            v = gate.evaluate(prop.ladders, seed=100 + s)
            passes += int(v.passed)
        assert passes <= 1

    def test_verdict_carries_no_magnitudes_in_its_class(self) -> None:
        """The feedback channel is the ENUM, and the enum has three values.
        If someone adds a magnitude-bearing member, this reddens."""
        assert {v.value for v in VerdictClass} == {"pass", "fail", "ineligible"}

    def test_tail_floor_envelope_rejects_tail_shaving(self) -> None:
        """Kimi's exploit: shave the far tails, win everywhere else. The
        frozen envelope must catch it at eligibility."""
        batch, _ = _make_batch(k_brackets=12)
        gate = FrozenGate(batch, FAST)
        shaved = []
        for lad in batch.ladders:
            w = lad.copy()
            w[0] *= 0.01
            w[-1] *= 0.01
            shaved.append(w / w.sum())
        assert gate.tail_floor_violation(shaved) is True
        assert gate.tail_floor_violation(batch.ladders) is False


# ---------------- runner: partition + feedback -------------------------------


class _SpyGenerator:
    """Records exactly what the runner shows it — the leak detector."""

    taxonomy = "spy"

    def __init__(self, geom: FittedGeometry) -> None:
        self.geom = geom
        self.seen_feedback: list[list[str]] = []
        self._null = NullJitterGenerator(geom)

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:
        self.seen_feedback.append(list(feedback))
        return self._null.propose(seed, feedback)


class TestInformationPartition:
    def test_frozen_arm_never_sees_feedback(self) -> None:
        """A1-12, structurally: F's generator is called with an empty list,
        always — even after A has accumulated history."""
        batch, geom = _make_batch(n_events=30, n_days=3)
        gate = FrozenGate(batch, FAST)
        spy_a, spy_f = _SpyGenerator(geom), _SpyGenerator(geom)
        pair = PairState(0, spy_a, spy_f)
        for block in range(2):
            run_block(pair, block, gate, FAST)
        assert all(fb == [] for fb in spy_f.seen_feedback)
        assert any(fb for fb in spy_a.seen_feedback[1:])  # A DID accumulate

    def test_a_history_contains_only_a_own_verdicts(self) -> None:
        """The partition's OTHER direction, caught by mutation testing: a
        runner that appends F's verdicts into the shared history poisons A
        with cross-arm information — and the F-sees-nothing test cannot see
        it. A's history length must equal A's OWN slot count exactly."""
        batch, geom = _make_batch(n_events=30, n_days=3)
        gate = FrozenGate(batch, FAST)
        pair = PairState(0, NullJitterGenerator(geom), NullJitterGenerator(geom))
        for block in range(3):
            run_block(pair, block, gate, FAST)
        n_a_slots = sum(b.n_slots for b in pair.blocks if b.arm is Arm.ADAPTIVE)
        assert len(pair.feedback_a) == n_a_slots

    def test_feedback_is_verdict_classes_only(self) -> None:
        """The strings A sees are drawn from the 3-value enum — no deltas,
        no leg values, no CIs can transit a channel this narrow."""
        batch, geom = _make_batch(n_events=30, n_days=3)
        gate = FrozenGate(batch, FAST)
        spy = _SpyGenerator(geom)
        pair = PairState(0, spy, NullJitterGenerator(geom))
        run_block(pair, 0, gate, FAST)
        run_block(pair, 1, gate, FAST)
        allowed = {v.value for v in VerdictClass}
        for fb in spy.seen_feedback:
            assert set(fb) <= allowed

    def test_generator_error_is_a_non_pass_not_a_crash(self) -> None:
        class Boom:
            taxonomy = "boom"

            def propose(self, seed, feedback):  # noqa: ARG002
                raise InvalidArtifact("nonsense")

        batch, geom = _make_batch(n_events=30, n_days=3)
        gate = FrozenGate(batch, FAST)
        pair = PairState(0, Boom(), NullJitterGenerator(geom))
        res = run_block(pair, 0, gate, FAST)
        a = res[Arm.ADAPTIVE]
        assert a.n_slots == FAST.slots_per_block  # ITT: all slots counted
        assert a.n_pass == 0
        assert all(r.status is SlotStatus.INVALID_ARTIFACT for r in a.records)


# ---------------- worlds -----------------------------------------------------


class TestWorlds:
    def test_incumbent_world_redraws_outcomes_from_the_incumbent(self) -> None:
        batch, _ = _make_batch(n_events=200)
        world = incumbent_generated(batch, seed=1)
        assert world.ladders is batch.ladders
        assert world.realized != batch.realized  # redrawn, not copied

    def test_incumbent_world_is_seed_reproducible(self) -> None:
        batch, _ = _make_batch()
        a = incumbent_generated(batch, seed=7)
        b = incumbent_generated(batch, seed=7)
        assert a.realized == b.realized

    def test_shuffled_labels_preserve_marginal_frequencies(self) -> None:
        batch, _ = _make_batch(n_events=100)
        world = shuffled_labels(batch, seed=5)
        assert sorted(world.realized) == sorted(batch.realized)
        assert world.realized != batch.realized


# ---------------- trend statistic + canary criteria --------------------------


class TestTrendAndCanary:
    def test_trend_statistic_unit_is_the_pair(self) -> None:
        """K pairs -> min achievable p = 2^-K (the correction-#1 invariant,
        carried into the harness)."""
        batch, geom = _make_batch(n_events=30, n_days=3)
        gate = FrozenGate(batch, FAST)
        pairs = []
        for pid in range(4):
            pair = PairState(pid, NullJitterGenerator(geom), NullJitterGenerator(geom))
            run_block(pair, 0, gate, FAST)
            run_block(pair, 1, gate, FAST)
            pairs.append(pair)
        tv = trend_statistic(pairs)
        assert tv.p_dominance >= 1.0 / 2.0**4 - 1e-12

    def test_canary_threshold_derivation_asserts_failability(self) -> None:
        """Correction #6's pinned replacement: a threshold at the attainable
        ceiling must raise BEFORE the canary runs, not pass silently."""
        with pytest.raises(RuntimeError, match="UNFAILABLE"):
            derive_threshold([20] * 100, slots_per_block=20)
        assert derive_threshold([0, 0, 1, 0, 2] * 40, slots_per_block=20) <= 2

    def test_canary_threshold_requires_a_distribution(self) -> None:
        with pytest.raises(ValueError):
            derive_threshold([], slots_per_block=20)
