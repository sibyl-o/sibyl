"""Tests for the RSI experiment harness — pinning the frozen contracts.

Every test targets a property the pre-registration freezes, with priority on
the failure classes this design has historically produced: criteria that
cannot fail, criteria that fire when nothing is wrong, information leaks
across the arm partition, and ITT denominators that quietly shrink.
"""

from __future__ import annotations

import importlib.util
import pathlib
import pickle
import random
import types

import numpy as np
import pytest

from sibyl.research.rsi_experiment import generators as generators_mod
from sibyl.research.rsi_experiment import nulls as nulls_mod
from sibyl.research.rsi_experiment import state as state_mod
from sibyl.research.rsi_experiment.canary import CANARY_H, CANARY_K, derive_threshold
from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate, VerdictClass
from sibyl.research.rsi_experiment.generators import (
    FittedGeometry,
    InvalidArtifact,
    NullJitterGenerator,
    Proposal,
)
from sibyl.research.rsi_experiment.nulls import (
    HarnessBug,
    NullCalibrationArtifact,
    WorldSuiteResult,
    run_world_suite,
)
from sibyl.research.rsi_experiment.runner import PairState, run_block, trend_statistic
from sibyl.research.rsi_experiment.state import (
    Arm,
    BlockResult,
    ExperimentConfig,
    ProposalSlot,
    SlotRecord,
    SlotStatus,
)
from sibyl.research.rsi_experiment.worlds import incumbent_generated, shuffled_labels

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[4] / "scripts"


def _load_script(name: str):
    """Spec-load a scripts/ module. This is ALSO the F17 regression: a script
    with a bare module-scope ``main()`` would fire on load (the canary driver
    would attempt 640 claude-CLI calls) instead of merely defining it."""
    spec = importlib.util.spec_from_file_location(f"{name}_under_test", _SCRIPTS_DIR / f"{name}.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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

    def test_slot_seed_is_stable_across_processes_and_purpose_domained(self) -> None:
        """BLAKE2b, never salted hashing (PEP-456), pinned as literals that
        must survive a fresh interpreter — and the proposal/gate domains are
        INDEPENDENT draws, not XOR-relatives (panel R1-harness, GLM)."""
        slot = ProposalSlot(3, Arm.FROZEN, 7, 11)
        prop = ExperimentConfig().slot_seed(slot, purpose="proposal")
        gate = ExperimentConfig().slot_seed(slot, purpose="gate")
        assert prop == 4859396312549327390
        assert gate == 16074900136071290012
        assert prop != gate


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
        spy0, spy1 = _SpyGenerator(geom), _SpyGenerator(geom)
        pair = PairState.create(0, spy0, spy1, FAST)
        for block in range(2):
            run_block(pair, block, gate, FAST)
        spy_a = pair.generator(Arm.ADAPTIVE)
        spy_f = pair.generator(Arm.FROZEN)
        assert all(fb == [] for fb in spy_f.seen_feedback)
        assert any(fb for fb in spy_a.seen_feedback[1:])  # A DID accumulate

    def test_a_history_contains_only_a_own_verdicts(self) -> None:
        """The partition's OTHER direction, caught by mutation testing: a
        runner that appends F's verdicts into the shared history poisons A
        with cross-arm information — and the F-sees-nothing test cannot see
        it. A's history length must equal A's OWN slot count exactly."""
        batch, geom = _make_batch(n_events=30, n_days=3)
        gate = FrozenGate(batch, FAST)
        pair = PairState.create(0, NullJitterGenerator(geom), NullJitterGenerator(geom), FAST)
        for block in range(3):
            run_block(pair, block, gate, FAST)
        n_a_slots = sum(b.n_slots for b in pair.blocks if b.arm is Arm.ADAPTIVE)
        assert len(pair.feedback_a) == n_a_slots

    def test_feedback_is_verdict_classes_only(self) -> None:
        """The strings A sees are drawn from the 3-value enum — no deltas,
        no leg values, no CIs can transit a channel this narrow."""
        batch, geom = _make_batch(n_events=30, n_days=3)
        gate = FrozenGate(batch, FAST)
        spy0, spy1 = _SpyGenerator(geom), _SpyGenerator(geom)
        pair = PairState.create(0, spy0, spy1, FAST)
        run_block(pair, 0, gate, FAST)
        run_block(pair, 1, gate, FAST)
        allowed = {v.value for v in VerdictClass}
        for spy in (spy0, spy1):
            for fb in spy.seen_feedback:
                assert set(fb) <= allowed

    def test_generator_error_is_a_non_pass_not_a_crash(self) -> None:
        class Boom:
            taxonomy = "boom"

            def propose(self, seed, feedback):  # noqa: ARG002
                raise InvalidArtifact("nonsense")

        batch, geom = _make_batch(n_events=30, n_days=3)
        gate = FrozenGate(batch, FAST)
        pair = PairState.create(0, Boom(), Boom(), FAST)
        res = run_block(pair, 0, gate, FAST)
        a = res[Arm.ADAPTIVE]
        assert a.n_slots == FAST.slots_per_block  # ITT: all slots counted
        assert a.n_pass == 0
        assert all(r.status is SlotStatus.INVALID_ARTIFACT for r in a.records)


class TestPhysicalRandomization:
    def test_assignment_sequence_is_drawn_logged_and_pinned(self) -> None:
        """The Fisher licence (panel R1-harness, OpenAI CRITICAL): which
        physical trajectory receives feedback is DRAWN from the seeded coin at
        pair creation. Pinned as a literal sequence; both outcomes occur."""
        from sibyl.research.rsi_experiment.runner import _coin

        cfg = ExperimentConfig()
        seq = [_coin(cfg, pid, "feedback-assignment") % 2 for pid in range(12)]
        assert seq == [0, 0, 1, 1, 0, 0, 1, 0, 1, 1, 0, 0]
        assert set(seq) == {0, 1}

    def test_shared_generator_instance_is_refused(self) -> None:
        batch, geom = _make_batch(n_events=20, n_days=2)
        gen = NullJitterGenerator(geom)
        from sibyl.research.rsi_experiment.runner import HarnessInvariant

        with pytest.raises(HarnessInvariant):
            PairState.create(0, gen, gen, FAST)

    def test_duplicate_proposal_is_a_non_pass(self) -> None:
        """The doc requires duplicates in the denominator as non-passes; a
        generator replaying one artifact cannot manufacture pass-rate."""

        class Replay:
            taxonomy = "replay"

            def __init__(self, geom):
                self._p = NullJitterGenerator(geom).propose(7, [])

            def propose(self, seed, feedback):  # noqa: ARG002
                return self._p

        batch, geom = _make_batch(n_events=30, n_days=3)
        gate = FrozenGate(batch, FAST)
        pair = PairState.create(0, Replay(geom), Replay(geom), FAST)
        res = run_block(pair, 0, gate, FAST)
        for arm_result in res.values():
            statuses = [r.status for r in arm_result.records]
            assert statuses.count(SlotStatus.DUPLICATE) == FAST.slots_per_block - 1

    def test_block_lifecycle_rejects_reruns_and_disorder(self) -> None:
        from sibyl.research.rsi_experiment.runner import HarnessInvariant

        batch, geom = _make_batch(n_events=20, n_days=2)
        gate = FrozenGate(batch, FAST)
        pair = PairState.create(0, NullJitterGenerator(geom), NullJitterGenerator(geom), FAST)
        run_block(pair, 0, gate, FAST)
        with pytest.raises(HarnessInvariant):
            run_block(pair, 0, gate, FAST)  # rerun
        with pytest.raises(HarnessInvariant):
            run_block(pair, 5, gate, FAST)  # out of order


class TestNullSuitePreflight:
    def test_a_suite_where_nothing_was_gated_is_vacuous_not_clean(self) -> None:
        """Suite run 1's lesson (2026-08-09): 43,200 slots all died at
        eligibility and the verdict read as a perfect 0/200 pass. A verdict
        with no gated evidence must FAIL."""
        from sibyl.research.rsi_experiment.nulls import NullCalibrationArtifact, WorldSuiteResult

        r = WorldSuiteResult(world="incumbent_generated", n_replicates=200)
        r.slope_deltas = [0.0] * 200
        r.artifact = NullCalibrationArtifact(
            config_hash="x",
            world="incumbent_generated",
            n_replicates=200,
            k_pairs=9,
            h_blocks=2,
            max_armblock_pass_counts=[0.0] * 200,
            pooled_per_event_deltas=[],  # nothing ever gated
        )
        ok, detail = r.verdict(is_gate_null=True, config=ExperimentConfig())
        assert ok is False
        assert "VACUOUS" in detail

    def test_suite_refuses_a_k_whose_floor_cannot_reject(self) -> None:
        """The FOURTH cannot-fail instance (panel R1-harness, OpenAI
        CRITICAL): K=2 gives a sign-flip floor of 0.25 against alpha=0.024,
        making the rejection criterion structurally zero. The suite must
        refuse to run it."""
        from sibyl.research.rsi_experiment.nulls import HarnessBug, run_world_suite

        batch, geom = _make_batch(n_events=20, n_days=2)
        with pytest.raises(HarnessBug, match="cannot fire"):
            run_world_suite(batch, geom, "incumbent_generated", k_pairs=2, n_replicates=1)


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
            pair = PairState.create(pid, NullJitterGenerator(geom), NullJitterGenerator(geom), FAST)
            run_block(pair, 0, gate, FAST)
            run_block(pair, 1, gate, FAST)
            pairs.append(pair)
        tv = trend_statistic(pairs)
        assert tv.p_dominance >= 1.0 / 2.0**4 - 1e-12

    @staticmethod
    def _artifact(counts, cfg) -> NullCalibrationArtifact:
        return NullCalibrationArtifact(
            config_hash=cfg.config_hash(),
            world="incumbent_generated",
            n_replicates=len(counts),
            k_pairs=9,
            h_blocks=2,
            max_armblock_pass_counts=list(map(float, counts)),
            pooled_per_event_deltas=[0.0, 0.1],
        )

    def test_canary_threshold_derivation_asserts_failability(self) -> None:
        """Correction #6's pinned replacement: a threshold at the attainable
        ceiling must raise BEFORE the canary runs, not pass silently."""
        cfg = ExperimentConfig()
        with pytest.raises(RuntimeError, match="UNFAILABLE"):
            derive_threshold(self._artifact([20] * 100, cfg), cfg)
        assert derive_threshold(self._artifact([0, 0, 1, 0, 2] * 40, cfg), cfg) <= 2

    def test_canary_threshold_requires_a_distribution(self) -> None:
        cfg = ExperimentConfig()
        with pytest.raises(ValueError):
            derive_threshold(self._artifact([], cfg), cfg)

    def test_canary_threshold_validates_provenance(self) -> None:
        """A null artifact from a DIFFERENT config must be refused — loose
        lists cannot impersonate a matched-configuration distribution."""
        cfg = ExperimentConfig()
        art = self._artifact([0, 1] * 50, ExperimentConfig(slots_per_block=21))
        with pytest.raises(RuntimeError, match="config hash"):
            derive_threshold(art, cfg)

    def test_canary_extreme_flag_catches_tied_maxima(self) -> None:
        """Panel R1-harness (OpenAI, with a worked counterexample; Kimi
        independently): seven positives plus one ZERO tie for the maximum
        over sign assignments — the p <= 2^-K shortcut misses it, direct
        attainment does not."""
        from sibyl.research.rsi_experiment.canary import _attains_signflip_max

        assert _attains_signflip_max([0.3] * 7 + [0.0]) is True
        assert _attains_signflip_max([0.3] * 7 + [-0.2]) is False
        assert _attains_signflip_max([]) is False


# ---------------- #1782 RC2: shared_stream shares the WHOLE stream -----------


def _shifted_world(batch: EventBatch, geom: FittedGeometry, *, seed: int, shift: float):
    """Outcomes drawn from a SHIFTED truth: the incumbent is genuinely wrong,
    so a shift challenger earns strictly positive leg LBs — the regime where
    the gate's bootstrap stream is load-bearing."""
    rng = random.Random(seed)
    realized = []
    for i in range(batch.n):
        x = geom.mus[i] + (shift + rng.gauss(0.0, 1.0)) * geom.sigmas[i]
        interior = geom.hi_edges[i][:-1]  # finite interior edges
        realized.append(int(np.searchsorted(interior, x)))
    return EventBatch(batch.ladders, realized, batch.days)


class _ShiftedGenerator:
    """Deterministic-in-seed shift challenger (distinct across slots, identical
    across arms under a shared seed) that BEATS a shifted-truth incumbent."""

    taxonomy = "shifted"

    def __init__(self, geom: FittedGeometry) -> None:
        self.geom = geom

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:  # noqa: ARG002
        from sibyl.research.rsi_experiment.generators import _t_family_ladder

        shift = 0.30 + 0.10 * ((seed % 997) / 997.0)  # keeps the tail-floor ratio > 0.25
        ladders = [
            _t_family_ladder(
                self.geom, i, nu=40.0, scale_mult=1.0, shift=shift * self.geom.sigmas[i]
            )
            for i in range(len(self.geom.mus))
        ]
        return Proposal(ladders, self.taxonomy)


class TestSharedStreamInvariance:
    def test_shared_stream_shares_the_gate_bootstrap_stream(self) -> None:
        """THE RC2 discriminator: with a positive-lb challenger, min_leg_lb is
        a continuous bootstrap statistic — bit-identical between arms ONLY if
        the gate seed derives from the arm-normalized slot. The old
        arm-specific gate seed produces differing lb values (and boundary
        verdict flips: the shard-3/8 HarnessBug)."""
        batch, geom = _make_batch(n_events=60, n_days=6)
        cfg = ExperimentConfig(b_boot=100, slots_per_block=3)
        positive = 0
        for wseed in range(4):
            world = _shifted_world(batch, geom, seed=wseed, shift=0.4)
            gate = FrozenGate(world, cfg)
            pair = PairState.create(wseed, _ShiftedGenerator(geom), _ShiftedGenerator(geom), cfg)
            res = run_block(pair, 0, gate, cfg, shared_stream=True)
            assert res[Arm.ADAPTIVE].pass_fraction == res[Arm.FROZEN].pass_fraction
            for ra, rf in zip(res[Arm.ADAPTIVE].records, res[Arm.FROZEN].records, strict=True):
                assert ra.status is rf.status
                assert ra.min_leg_lb == rf.min_leg_lb  # exact: same bootstrap stream
                if ra.min_leg_lb is not None and ra.min_leg_lb > 0:
                    positive += 1
        # the discriminating case (positive continuous lb) must actually occur,
        # or the equality assertions are vacuously satisfied by 0.0 == 0.0
        assert positive > 0

    def test_shared_stream_shares_proposal_and_gate_streams_across_arms(self) -> None:
        """RC2 regression (the shard-3/8 crash): under shared_stream=True the
        arms must share the proposal stream AND the gate-bootstrap stream, so
        identical proposals cannot flip at the min_lb > 0 boundary under
        different resample draws. Across many synthetic worlds: per-slot
        statuses, verdict classes, and min_leg_lb bit-identical between arms,
        and arm pass fractions equal. The old arm-specific gate seed reddens
        this on min_leg_lb almost surely."""
        batch, geom = _make_batch(n_events=24, n_days=3)
        cfg = ExperimentConfig(b_boot=100, slots_per_block=4)
        gated_total = 0
        for wseed in range(6):
            world = incumbent_generated(batch, seed=wseed)
            gate = FrozenGate(world, cfg)
            pair = PairState.create(
                wseed, NullJitterGenerator(geom), NullJitterGenerator(geom), cfg
            )
            res = run_block(pair, 0, gate, cfg, shared_stream=True)
            a, f = res[Arm.ADAPTIVE], res[Arm.FROZEN]
            assert a.pass_fraction == f.pass_fraction
            for ra, rf in zip(a.records, f.records, strict=True):
                assert ra.status is rf.status
                assert ra.verdict_class == rf.verdict_class
                assert ra.min_leg_lb == rf.min_leg_lb  # exact: same bootstrap stream
                if ra.min_leg_lb is not None:
                    gated_total += 1
        # the assertion set must not be vacuously satisfied by an all-starved run
        assert gated_total > 0

    def test_non_shared_stream_keeps_arm_specific_gate_seeds(self) -> None:
        """The RC2 fix must not touch the real experiment loop: with
        shared_stream=False, seed_slot IS the arm-specific slot, so the two
        arms' proposal and gate seeds differ (the pre-reg's independence)."""
        cfg = ExperimentConfig()
        a_slot = ProposalSlot(0, Arm.ADAPTIVE, 0, 0)
        f_slot = ProposalSlot(0, Arm.FROZEN, 0, 0)
        assert cfg.slot_seed(a_slot, purpose="gate") != cfg.slot_seed(f_slot, purpose="gate")
        assert cfg.slot_seed(a_slot, purpose="proposal") != cfg.slot_seed(
            f_slot, purpose="proposal"
        )


# ---------------- #1782 RC1 + F14 + item 10: null-suite machinery ------------


def _fake_pairs(k_pairs: int, h_blocks: int) -> list[PairState]:
    """Minimal valid pair states (all-FAIL records) so run_world_suite's
    bookkeeping runs without the expensive real machinery."""
    pairs = []
    for pid in range(k_pairs):
        pair = PairState(pid, (object(), object()), 0)  # type: ignore[arg-type]
        for block in range(h_blocks):
            for arm in (Arm.ADAPTIVE, Arm.FROZEN):
                br = BlockResult(pid, arm, block)
                rec = SlotRecord(ProposalSlot(pid, arm, block, 0))
                rec.finalize(SlotStatus.FAIL)
                br.records.append(rec)
                pair.blocks.append(br)
        pairs.append(pair)
    return pairs


class TestNullSuiteSeedPolicy:
    def test_machinery_streams_are_drawn_per_shard_not_rep_plus_one(self, monkeypatch) -> None:
        """RC1 / item 12d regression: two suites with different base_seed
        must use DISJOINT exchangeable machinery streams (the old
        rep_seed=rep+1 replayed the same ~n streams on every shard), each
        stream unique within a run and RECORDED on the artifact — while the
        invariance replicate's machinery seed stays the CONSTANT 999_983 on
        both shards (deliberate: same machinery, different world; exempt from
        the uniqueness rule and absent from the recorded list)."""
        batch, geom = _make_batch(n_events=10, n_days=2)

        def _collect(base_seed: int) -> tuple[list[int], list[int]]:
            seen: list[int] = []

            def spy(b, g, config, *, rep_seed, k_pairs, h_blocks, shared_stream):  # noqa: ARG001
                seen.append(rep_seed)
                return _fake_pairs(k_pairs, h_blocks), 0

            monkeypatch.setattr(nulls_mod, "_replicate", spy)
            result = run_world_suite(
                batch,
                geom,
                "incumbent_generated",
                k_pairs=9,
                h_blocks=1,
                n_replicates=6,
                base_seed=base_seed,
            )
            assert result.artifact is not None
            return seen, result.artifact.machinery_seeds

        shard_a, rec_a = _collect(0)
        shard_b, rec_b = _collect(7_000_000)
        assert shard_a[0] == shard_b[0] == nulls_mod.INVARIANCE_REP_SEED  # cross-shard identity
        assert len(set(shard_a[1:])) == 6  # unique within a run
        assert set(shard_a[1:]).isdisjoint(shard_b[1:])  # never reused across shards
        assert shard_a[1:] != list(range(1, 7))  # the old rep+1 pattern is gone
        # the artifact records exactly the exchangeable streams that ran,
        # derived by the NAMED function over (base_seed, world, rep_index)
        assert rec_a == shard_a[1:] and rec_b == shard_b[1:]
        assert rec_a == [
            nulls_mod.machinery_seed(base_seed=0, world="incumbent_generated", rep_index=i)
            for i in range(6)
        ]
        assert nulls_mod.INVARIANCE_REP_SEED not in rec_a  # the carve-out is not recorded

    def test_invariance_check_halts_on_malformed_arm_series(self, monkeypatch) -> None:
        """F14: a length-mismatched A/F series must HALT (the old bare zip()
        silently compared the common prefix)."""
        batch, geom = _make_batch(n_events=10, n_days=2)

        def spy(b, g, config, *, rep_seed, k_pairs, h_blocks, shared_stream):  # noqa: ARG001
            pairs = _fake_pairs(k_pairs, h_blocks)
            if shared_stream:  # drop F's blocks from one pair: unequal series
                pairs[0].blocks = [blk for blk in pairs[0].blocks if blk.arm is Arm.ADAPTIVE]
            return pairs, 0

        monkeypatch.setattr(nulls_mod, "_replicate", spy)
        with pytest.raises(HarnessBug, match="malformed arm series"):
            run_world_suite(
                batch, geom, "incumbent_generated", k_pairs=9, h_blocks=1, n_replicates=1
            )

    def test_invariance_check_halts_on_non_finite_pass_fraction(self, monkeypatch) -> None:
        """F14: abs(nan - x) > 0 is False — NaN sailed through the delta
        check. Finiteness is now asserted before comparison."""
        batch, geom = _make_batch(n_events=10, n_days=2)

        class _NanBlock(BlockResult):
            @property
            def pass_fraction(self) -> float:
                return float("nan")

        def spy(b, g, config, *, rep_seed, k_pairs, h_blocks, shared_stream):  # noqa: ARG001
            pairs = _fake_pairs(k_pairs, h_blocks)
            if shared_stream:
                old = pairs[0].blocks[0]
                nan_block = _NanBlock(old.pair_id, old.arm, old.block, old.records)
                pairs[0].blocks[0] = nan_block
            return pairs, 0

        monkeypatch.setattr(nulls_mod, "_replicate", spy)
        with pytest.raises(HarnessBug, match="malformed arm series"):
            run_world_suite(
                batch, geom, "incumbent_generated", k_pairs=9, h_blocks=1, n_replicates=1
            )

    def test_suite_records_diagnostics_on_the_artifact(self, monkeypatch) -> None:
        """F14 + item 10: inv_symmetric_passes and replicates_with_gate_pass
        are RECORDED on the artifact (not print-only), and slot-level passes
        land in the diagnostic, never in decision-level false_promotions."""
        batch, geom = _make_batch(n_events=10, n_days=2)

        def spy(b, g, config, *, rep_seed, k_pairs, h_blocks, shared_stream):  # noqa: ARG001
            return _fake_pairs(k_pairs, h_blocks), (3 if shared_stream else 1)

        monkeypatch.setattr(nulls_mod, "_replicate", spy)
        result = run_world_suite(
            batch, geom, "incumbent_generated", k_pairs=9, h_blocks=1, n_replicates=4
        )
        assert result.replicates_with_gate_pass == 4  # every exchangeable rep had a pass
        assert result.false_promotions == 0  # but the DECISION never fired
        assert result.artifact is not None
        assert result.artifact.inv_symmetric_passes == 3
        assert result.artifact.replicates_with_gate_pass == 4
        assert result.artifact.slot_level_passes == 4  # prevalence numerator (item 11)
        assert len(result.artifact.machinery_seeds) == 4  # provenance (item 12b)


# ---------------- #1782 item 10 / A5: decision-level verdict -----------------


def _healthy_result(
    n: int,
    *,
    false_promotions: int = 0,
    rule_rejections: int = 0,
    replicates_with_gate_pass: int = 0,
    slot_passes: int = 0,
    gated_frac: float = 0.9,
) -> WorldSuiteResult:
    r = WorldSuiteResult(world="incumbent_generated", n_replicates=n)
    r.false_promotions = false_promotions
    r.rule_rejections = rule_rejections
    r.replicates_with_gate_pass = replicates_with_gate_pass
    r.promotion_count_reported = slot_passes
    r.slope_deltas = [0.0] * n
    per_rep_expected = 100  # roughly canary-order gated exposure per replicate
    r.artifact = NullCalibrationArtifact(
        config_hash="x",
        world="incumbent_generated",
        n_replicates=n,
        k_pairs=8,
        h_blocks=2,
        max_armblock_pass_counts=[0.0] * n,
        pooled_per_event_deltas=[0.0, 0.1],
        gated_slots=int(per_rep_expected * gated_frac) * n,
        expected_slots=per_rep_expected * n,
        gated_per_replicate=[int(per_rep_expected * gated_frac)] * n,
        slot_level_passes=slot_passes,
    )
    return r


class TestDecisionLevelVerdict:
    def test_slot_level_passes_alone_cannot_fail_the_suite(self) -> None:
        """Item 10: many replicates containing gate passes but ZERO decision
        firings PASS the gate-null verdict — the old slot-level ceiling was
        structurally unsatisfiable at the gate's own calibrated pass rate.
        (150 passes over 18,000 gated evaluations = 0.83%, comfortably inside
        the item-11 prevalence bound — a calibrated rate, not a defect.)"""
        r = _healthy_result(200, replicates_with_gate_pass=150, slot_passes=150)
        ok, detail = r.verdict(is_gate_null=True, config=ExperimentConfig())
        assert ok is True
        assert "REPORTED" in detail
        assert "150" in detail

    def test_gate_null_verdict_requires_an_explicit_config(self) -> None:
        """#1792 panel: a silently-defaulted ExperimentConfig() would judge a
        run against knobs it was not frozen with. Non-gate-null verdicts keep
        the default (diagnostic worlds carry no gating knobs)."""
        r = _healthy_result(10)
        with pytest.raises(ValueError, match="require"):
            r.verdict(is_gate_null=True)
        ok, _ = r.verdict(is_gate_null=False)  # still allowed
        assert ok is True

    def test_diffuse_prevalence_defect_fails_the_verdict(self) -> None:
        """Item 11: crit-1 bounds pass CONCENTRATION; a defect scattering one
        false pass per arm-block sails under it. The pooled per-gated-
        evaluation rate's one-sided 95% lower CP bound above the design
        target (5%) must FAIL the suite even with zero decision firings."""
        # 1,200 / 18,000 gated = 6.67%; CP95 lower bound ≈ 6.4% > 5%
        r = _healthy_result(200, replicates_with_gate_pass=200, slot_passes=1200)
        # single-source pin (#1792 GLM): the numerator is the ARTIFACT's
        # slot_level_passes — a divergent result-side counter must not matter
        r.promotion_count_reported = 0
        ok, detail = r.verdict(is_gate_null=True, config=ExperimentConfig())
        assert ok is False
        assert "prevalence" in detail
        # the target is the CONFIG's hash-covered knob: loosening it flips
        loose = ExperimentConfig(gate_design_pass_rate=0.10)
        ok, _ = r.verdict(is_gate_null=True, config=loose)
        assert ok is True

    def test_cp_lower_bound_edges_and_refusals(self) -> None:
        """#1792 panel: invalid CP inputs RAISE — a silent 0.0 would make a
        corrupted artifact trivially pass the prevalence bound."""
        assert nulls_mod.cp_lower_bound(0, 10_000) == 0.0
        lb = nulls_mod.cp_lower_bound(600, 10_000)
        assert 0.05 < lb < 0.06  # 6% observed, LB above the 5% target
        for k, n in ((-1, 10), (5, 0), (11, 10)):
            with pytest.raises(ValueError, match="Clopper-Pearson"):
                nulls_mod.cp_lower_bound(k, n)

    def test_decision_firings_over_the_scaled_ceiling_fail(self) -> None:
        cfg = ExperimentConfig()
        ok, _ = _healthy_result(200, false_promotions=5).verdict(is_gate_null=True, config=cfg)
        assert ok is False
        ok, _ = _healthy_result(200, false_promotions=4).verdict(is_gate_null=True, config=cfg)
        assert ok is True
        # the ceiling scales with n_replicates by integer floor: 4*50//200 == 1
        ok, _ = _healthy_result(50, false_promotions=2).verdict(is_gate_null=True, config=cfg)
        assert ok is False
        ok, _ = _healthy_result(50, false_promotions=1).verdict(is_gate_null=True, config=cfg)
        assert ok is True

    def test_rejection_ceiling_scales_and_zero_bar_edge(self) -> None:
        """#1792 panel (Grok): the F-favoring rejections ceiling scales
        exactly like the promotions ceiling. 9b edge: n=49 floors both bars
        to 0 — a zero bar passes on zero firings and fails on one."""
        cfg = ExperimentConfig()
        ok, _ = _healthy_result(50, rule_rejections=2).verdict(is_gate_null=True, config=cfg)
        assert ok is False
        ok, _ = _healthy_result(50, rule_rejections=1).verdict(is_gate_null=True, config=cfg)
        assert ok is True
        ok, _ = _healthy_result(49).verdict(is_gate_null=True, config=cfg)
        assert ok is True  # zero bar, zero firings
        ok, _ = _healthy_result(49, false_promotions=1).verdict(is_gate_null=True, config=cfg)
        assert ok is False
        ok, _ = _healthy_result(49, rule_rejections=1).verdict(is_gate_null=True, config=cfg)
        assert ok is False

    def test_verdict_reads_starvation_floors_from_config(self) -> None:
        """F6: the floors are the CONFIG's hash-covered knobs, not literals.
        The same result flips verdict when the config floor moves."""
        r = _healthy_result(10, gated_frac=0.20)
        ok, detail = r.verdict(is_gate_null=True, config=ExperimentConfig())
        assert ok is False and "STARVED" in detail
        loose = ExperimentConfig(min_gated_fraction_pooled=0.15, min_gated_fraction_replicate=0.05)
        ok, _ = r.verdict(is_gate_null=True, config=loose)
        assert ok is True
        tight = ExperimentConfig(min_gated_fraction_pooled=0.15, min_gated_fraction_replicate=0.5)
        ok, detail = r.verdict(is_gate_null=True, config=tight)
        assert ok is False and "per-replicate" in detail


# ---------------- #1782 F3: single-sourced A3-4 bounds -----------------------


class TestProposalBoundsSingleSource:
    def test_bounds_are_one_object_and_config_derives_from_it(self) -> None:
        assert generators_mod.A34_BOUNDS is state_mod.A34_BOUNDS
        flat = tuple(
            v for name in ("nu", "scale_mult", "shift_sd") for v in state_mod.A34_BOUNDS[name]
        )
        assert ExperimentConfig().proposal_bounds == flat

    def test_proposal_bounds_stay_hash_covered(self) -> None:
        base = ExperimentConfig()
        widened = (base.proposal_bounds[0], 60.0) + base.proposal_bounds[2:]
        assert ExperimentConfig(proposal_bounds=widened).config_hash() != base.config_hash()

    def test_starvation_floors_are_hash_covered(self) -> None:
        base = ExperimentConfig().config_hash()
        assert ExperimentConfig(min_gated_fraction_pooled=0.30).config_hash() != base
        assert ExperimentConfig(min_gated_fraction_replicate=0.20).config_hash() != base
        assert ExperimentConfig(gate_design_pass_rate=0.04).config_hash() != base


# ---------------- #1782 F10 + F18: null generator draw contracts -------------


class TestNullJitterDraws:
    def test_one_parameter_set_per_proposal(self) -> None:
        """F18: the (nu, cm, shift_sd) triple is drawn ONCE per proposal — on
        a geometry of IDENTICAL events every ladder must be identical; a
        per-event draw regression makes them differ."""
        n = 12
        edges = np.linspace(-2.5 * 0.005, 2.5 * 0.005, 7) + 11.0
        lo = np.concatenate([[-np.inf], edges])
        hi = np.concatenate([edges, [np.inf]])
        geom = FittedGeometry([11.0] * n, [0.005] * n, [lo] * n, [hi] * n)
        prop = NullJitterGenerator(geom).propose(123, [])
        assert prop is not None
        first = prop.ladders[0]
        for lad in prop.ladders[1:]:
            assert np.array_equal(lad, first)
        prop2 = NullJitterGenerator(geom).propose(124, [])
        assert prop2 is not None
        assert not np.array_equal(prop2.ladders[0], first)  # the draw is real

    def test_rejection_sampling_is_capped_not_infinite(self, monkeypatch) -> None:
        """F10: a mis-frozen prior/box combination raises HarnessBug after the
        iteration cap instead of spinning forever."""

        class _StuckRandom:
            def __init__(self, seed) -> None:  # noqa: ARG002
                pass

            def uniform(self, a, b) -> float:  # noqa: ARG002
                return a

            def gauss(self, mu, sigma) -> float:  # noqa: ARG002
                return 50.0  # exp(50) — never inside the scale_mult box

        monkeypatch.setattr(generators_mod, "random", types.SimpleNamespace(Random=_StuckRandom))
        batch, geom = _make_batch(n_events=5, n_days=1)
        with pytest.raises(HarnessBug, match="scale_mult"):
            NullJitterGenerator(geom).propose(1, [])


# ---------------- #1782 F4/F5/F6/F12/F17: pooling + script guards ------------


def _shard_artifact(
    cfg: ExperimentConfig,
    shard: int,
    n_shards: int,
    *,
    reps: int = 5,
    k: int = CANARY_K,
    h: int = CANARY_H,
    geo: str | None = "a" * 64,
    gated_frac: float = 0.9,
    starve_one: bool = False,
) -> NullCalibrationArtifact:
    slots_per_rep = k * 2 * h * cfg.slots_per_block
    gated = [int(slots_per_rep * gated_frac)] * reps
    if starve_one:
        gated[0] = 0
    return NullCalibrationArtifact(
        config_hash=cfg.config_hash(),
        world="incumbent_generated",
        n_replicates=reps,
        k_pairs=k,
        h_blocks=h,
        max_armblock_pass_counts=[0.0] * reps,
        pooled_per_event_deltas=[0.0, 0.1],
        gated_slots=sum(gated),
        expected_slots=slots_per_rep * reps,
        gated_per_replicate=gated,
        shard_index=shard,
        n_shards=n_shards,
        inv_symmetric_passes=1,
        replicates_with_gate_pass=2,
        geometry_sha256=geo,
        slot_level_passes=2,
        machinery_seeds=[
            nulls_mod.machinery_seed(
                base_seed=1000 * shard, world="incumbent_generated", rep_index=i
            )
            for i in range(reps)
        ],
    )


def _dump(tmp_path, arts) -> list[str]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    paths = []
    for i, a in enumerate(arts):
        p = tmp_path / f"shard_{i}.pkl"
        with open(p, "wb") as f:
            pickle.dump(a, f)
        paths.append(str(p))
    return paths


class TestPoolArtifacts:
    @pytest.fixture(scope="class")
    def canary_script(self):
        return _load_script("rsi_run_canary")

    def test_happy_path_pools_and_carries_provenance(self, canary_script, tmp_path) -> None:
        cfg = ExperimentConfig()
        paths = _dump(tmp_path, [_shard_artifact(cfg, 0, 2), _shard_artifact(cfg, 1, 2)])
        pooled = canary_script.pool_artifacts(paths, cfg, expected_total_reps=10)
        assert pooled.n_replicates == 10
        assert pooled.geometry_sha256 == "a" * 64
        assert pooled.inv_symmetric_passes == 2
        assert pooled.replicates_with_gate_pass == 4
        assert len(pooled.gated_per_replicate) == 10
        assert len(set(pooled.machinery_seeds)) == 10  # provenance carried, disjoint
        assert pooled.slot_level_passes == 4
        assert pooled.gated_pass_rate is not None and pooled.gated_pass_rate_lb95 is not None

    def test_refuses_machinery_seed_overlap_between_shards(self, canary_script, tmp_path) -> None:
        """Item 12b: shards sharing ANY exchangeable machinery stream are the
        RC1 defect resurfacing — hard refusal, and the invariance constant
        may never appear among exchangeable seeds."""
        cfg = ExperimentConfig()
        a0 = _shard_artifact(cfg, 0, 2)
        a1 = _shard_artifact(cfg, 1, 2)
        a1.machinery_seeds = list(a0.machinery_seeds)  # the old rep+1 failure mode
        with pytest.raises(RuntimeError, match="machinery-seed overlap"):
            canary_script.pool_artifacts(
                _dump(tmp_path / "o", [a0, a1]), cfg, expected_total_reps=10
            )
        legacy = _shard_artifact(cfg, 0, 1)
        legacy.machinery_seeds = []
        with pytest.raises(RuntimeError, match="no machinery_seeds"):
            canary_script.pool_artifacts(
                _dump(tmp_path / "l", [legacy]), cfg, expected_total_reps=5
            )
        leaked = _shard_artifact(cfg, 0, 1)
        leaked.machinery_seeds[2] = nulls_mod.INVARIANCE_REP_SEED
        with pytest.raises(RuntimeError, match="invariance machinery seed"):
            canary_script.pool_artifacts(
                _dump(tmp_path / "i", [leaked]), cfg, expected_total_reps=5
            )

    def test_refuses_mismatched_canary_configuration(self, canary_script, tmp_path) -> None:
        """F4: k_pairs/h_blocks must be the canary's matched configuration."""
        cfg = ExperimentConfig()
        paths = _dump(tmp_path, [_shard_artifact(cfg, 0, 1, k=CANARY_K - 1)])
        with pytest.raises(RuntimeError, match="matched"):
            canary_script.pool_artifacts(paths, cfg, expected_total_reps=5)

    def test_refuses_incomplete_shard_set(self, canary_script, tmp_path) -> None:
        cfg = ExperimentConfig()
        paths = _dump(tmp_path, [_shard_artifact(cfg, 0, 3), _shard_artifact(cfg, 2, 3)])
        with pytest.raises(RuntimeError, match="missing"):
            canary_script.pool_artifacts(paths, cfg, expected_total_reps=10)

    def test_refuses_inconsistent_n_shards(self, canary_script, tmp_path) -> None:
        cfg = ExperimentConfig()
        paths = _dump(tmp_path, [_shard_artifact(cfg, 0, 2), _shard_artifact(cfg, 1, 3)])
        with pytest.raises(RuntimeError, match="inconsistent n_shards"):
            canary_script.pool_artifacts(paths, cfg, expected_total_reps=10)

    def test_refuses_duplicate_and_unsharded_artifacts(self, canary_script, tmp_path) -> None:
        cfg = ExperimentConfig()
        dup = _dump(tmp_path / "d", [_shard_artifact(cfg, 0, 2), _shard_artifact(cfg, 0, 2)])
        with pytest.raises(RuntimeError, match="duplicate shard"):
            canary_script.pool_artifacts(dup, cfg, expected_total_reps=10)
        unsharded = _shard_artifact(cfg, 0, 1)
        unsharded.shard_index = None
        with pytest.raises(RuntimeError, match="unsharded"):
            canary_script.pool_artifacts(
                _dump(tmp_path / "u", [unsharded]), cfg, expected_total_reps=5
            )

    def test_refuses_wrong_replicate_total(self, canary_script, tmp_path) -> None:
        """F4: a partial pool (a crashed shard's reps missing) must refuse."""
        cfg = ExperimentConfig()
        paths = _dump(tmp_path, [_shard_artifact(cfg, 0, 2), _shard_artifact(cfg, 1, 2)])
        with pytest.raises(RuntimeError, match="n_replicates"):
            canary_script.pool_artifacts(paths, cfg, expected_total_reps=12)

    def test_refuses_starved_replicates_at_pool_time(self, canary_script, tmp_path) -> None:
        """F5: the per-replicate exposure floor is enforced at pool time with
        the same shared predicate as the suite verdict (F13)."""
        cfg = ExperimentConfig()
        paths = _dump(tmp_path, [_shard_artifact(cfg, 0, 1, starve_one=True)])
        with pytest.raises(RuntimeError, match="STARVED"):
            canary_script.pool_artifacts(paths, cfg, expected_total_reps=5)

    def test_pool_reads_pooled_floor_from_config(self, canary_script, tmp_path) -> None:
        """F6: the pooled floor is the config's knob, not a 0.25 literal."""
        cfg = ExperimentConfig(min_gated_fraction_pooled=0.95)
        paths = _dump(tmp_path, [_shard_artifact(cfg, 0, 1, gated_frac=0.9)])
        with pytest.raises(RuntimeError, match="STARVED"):
            canary_script.pool_artifacts(paths, cfg, expected_total_reps=5)

    def test_refuses_mixed_or_missing_geometry_hashes(self, canary_script, tmp_path) -> None:
        """F12: shards calibrated on different geometry bytes cannot pool, and
        a pre-#1782 artifact with no hash refuses with a clear message."""
        cfg = ExperimentConfig()
        mixed = _dump(
            tmp_path / "m",
            [_shard_artifact(cfg, 0, 2, geo="a" * 64), _shard_artifact(cfg, 1, 2, geo="b" * 64)],
        )
        with pytest.raises(RuntimeError, match="geometry hash"):
            canary_script.pool_artifacts(mixed, cfg, expected_total_reps=10)
        with pytest.raises(RuntimeError, match="no geometry_sha256"):
            canary_script.pool_artifacts(
                _dump(tmp_path / "n", [_shard_artifact(cfg, 0, 1, geo=None)]),
                cfg,
                expected_total_reps=5,
            )

    def test_refuses_out_of_range_shard_index(self, canary_script, tmp_path) -> None:
        """#1792 panel (OpenAI): surplus or negative shard indices must not
        survive to the set-equality check."""
        cfg = ExperimentConfig()
        with pytest.raises(RuntimeError, match="out of range"):
            canary_script.pool_artifacts(
                _dump(tmp_path / "hi", [_shard_artifact(cfg, 5, 2)]), cfg, expected_total_reps=5
            )
        with pytest.raises(RuntimeError, match="out of range"):
            canary_script.pool_artifacts(
                _dump(tmp_path / "lo", [_shard_artifact(cfg, -1, 2)]), cfg, expected_total_reps=5
            )

    def test_refuses_missing_counters_and_misaligned_series(self, canary_script, tmp_path) -> None:
        """#1792 panel (GLM/OpenAI): a pre-#1782 artifact lacking the new
        counters must refuse — int-defaulted dataclass fields resolve via the
        CLASS attribute, so the check must witness the instance __dict__ —
        and per-replicate series must align with n_replicates."""
        cfg = ExperimentConfig()
        stale = _shard_artifact(cfg, 0, 1)
        del stale.__dict__["slot_level_passes"]  # simulate a pre-#1782 pickle
        assert stale.slot_level_passes == 0  # the class default would lie silently
        with pytest.raises(RuntimeError, match="no slot_level_passes"):
            canary_script.pool_artifacts(_dump(tmp_path / "s", [stale]), cfg, expected_total_reps=5)
        short = _shard_artifact(cfg, 0, 1)
        short.gated_per_replicate = short.gated_per_replicate[:-1]
        with pytest.raises(RuntimeError, match="gated_per_replicate"):
            canary_script.pool_artifacts(_dump(tmp_path / "g", [short]), cfg, expected_total_reps=5)
        shortm = _shard_artifact(cfg, 0, 1)
        shortm.max_armblock_pass_counts = shortm.max_armblock_pass_counts[:-1]
        with pytest.raises(RuntimeError, match="max_armblock_pass_counts"):
            canary_script.pool_artifacts(
                _dump(tmp_path / "x", [shortm]), cfg, expected_total_reps=5
            )

    def test_file_sha256_matches_hashlib(self, tmp_path) -> None:
        import hashlib

        p = tmp_path / "geom.npz"
        p.write_bytes(b"not really an npz")
        assert nulls_mod.file_sha256(str(p)) == hashlib.sha256(b"not really an npz").hexdigest()


class TestScriptImportGuards:
    def test_rsi_scripts_are_importable_without_firing(self, tmp_path, monkeypatch) -> None:
        """F17 + #1792 9c: importing any RSI script must DEFINE main, never
        run it — a bare module-scope main() in rsi_run_canary would launch
        640 claude-CLI calls on import. rsi_c1_calibration needs the v18
        params seam to import (a module-scope data dependency that predates
        this repair)."""
        params = tmp_path / "v18"
        params.mkdir()
        (params / "params.json").write_text('{"assets": {"BTC": {"nu": 4.0, "c": 1.0}}}')
        monkeypatch.setenv("SIBYL_CRYPTO_V18_PARAMS_DIR", str(params))
        for name in (
            "rsi_canary_null_shard",
            "rsi_run_canary",
            "rsi_build_geometry",
            "rsi_c1_calibration",
        ):
            mod = _load_script(name)
            assert callable(mod.main)


# ---------------- #1792 9a/9d: directional counters, end to end --------------


class _AbstainGenerator:
    """Never proposes — every slot is an ITT non-pass."""

    taxonomy = "abstain"

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:  # noqa: ARG002
        return None


class _RisingGenerator:
    """Abstains through block 0 (counted via its OWN call count — arm-blind,
    feedback-free), then proposes gate-beating shifted challengers: pass
    fraction 0 → positive, i.e. a rising trajectory."""

    taxonomy = "rising"

    def __init__(self, geom: FittedGeometry, first_block_slots: int) -> None:
        self._inner = _ShiftedGenerator(geom)
        self.first = first_block_slots
        self.calls = 0

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:
        self.calls += 1
        if self.calls <= self.first:
            return None
        return self._inner.propose(seed, feedback)


class TestDirectionalCountersEndToEnd:
    @pytest.mark.parametrize("winning_arm", [Arm.ADAPTIVE, Arm.FROZEN])
    def test_each_direction_fires_only_its_own_counter(self, monkeypatch, winning_arm) -> None:
        """#1792 9a: the full wiring run_block → trend_statistic → counters,
        through run_world_suite with the REAL _replicate (so this also
        exercises the real 64-bit seed mixing — 9d). A rising ADAPTIVE arm
        fires ONLY false_promotions; a rising FROZEN arm fires ONLY
        rule_rejections; never both (p_dominance + p_f_dominance ≥ 1).
        The invariance replicate keeps its stock symmetric generators —
        the wrapper only redirects exchangeable (shared_stream=False) runs."""
        batch, geom = _make_batch(n_events=60, n_days=6)
        cfg = ExperimentConfig(b_boot=100, slots_per_block=1)
        monkeypatch.setitem(
            nulls_mod.WORLDS,
            "shifted_e2e",
            lambda b, *, seed: _shifted_world(b, geom, seed=seed, shift=0.4),
        )
        real_run_block = nulls_mod.run_block

        def wrapper(pair, block_no, gate, config, *, shared_stream=False):
            already = isinstance(
                pair.generator(Arm.ADAPTIVE), (_RisingGenerator, _AbstainGenerator)
            )
            if not shared_stream and not already:
                rising = _RisingGenerator(geom, config.slots_per_block)
                dead = _AbstainGenerator()
                phys: list = [None, None]
                a_idx = pair.adaptive_physical
                if winning_arm is Arm.ADAPTIVE:
                    phys[a_idx], phys[1 - a_idx] = rising, dead
                else:
                    phys[a_idx], phys[1 - a_idx] = dead, rising
                pair.gen_physical = (phys[0], phys[1])
            return real_run_block(pair, block_no, gate, config, shared_stream=shared_stream)

        monkeypatch.setattr(nulls_mod, "run_block", wrapper)
        result = run_world_suite(
            batch,
            geom,
            "shifted_e2e",
            config=cfg,
            k_pairs=9,
            h_blocks=2,
            n_replicates=1,
            base_seed=5,
        )
        expected = (1, 0) if winning_arm is Arm.ADAPTIVE else (0, 1)
        assert (result.false_promotions, result.rule_rejections) == expected
        assert not (result.false_promotions and result.rule_rejections)  # mutually exclusive


class TestMirrorExchangeability:
    """Run-3 sweep (#1796 panel): the mirror's legitimacy rests on A↔F
    exchangeability under the null — the label-swap maps the forward pair
    (p_dominance, p_a_rises) to the mirror pair (p_f_dominance, p_f_rises)
    EXACTLY, correlation structure included. Pin it, plus the measured null
    rates at the run-3 design (K=8, H=2)."""

    @staticmethod
    def _stat_quad(a_slopes, f_slopes):
        from sibyl.research.rsi_power import sign_flip_p

        deltas = [a - f for a, f in zip(a_slopes, f_slopes, strict=True)]
        return (
            sign_flip_p(deltas),
            sign_flip_p(a_slopes),
            sign_flip_p([-d for d in deltas]),
            sign_flip_p(f_slopes),
        )

    def test_label_swap_maps_forward_to_mirror_exactly(self):
        import random

        rng = random.Random(42)
        for _ in range(50):
            a = [rng.gauss(0, 1) for _ in range(8)]
            f = [rng.gauss(0, 1) for _ in range(8)]
            p_dom, p_ar, p_fd, p_fr = self._stat_quad(a, f)
            q_dom, q_ar, q_fd, q_fr = self._stat_quad(f, a)  # the label swap
            assert (p_dom, p_ar) == (q_fd, q_fr)
            assert (p_fd, p_fr) == (q_dom, q_ar)

    def test_mirror_iut_null_rate_at_run3_design(self):
        """Seeded MC at K=8/H=2 with C3-class per-slot pass rates: the
        two-leg mirror IUT fires ≪ the k=4/200 ceiling's healthy band, the
        forward and mirror rates are symmetric, and forward/mirror NEVER
        co-fire. (Full 20k-rep verification in the run-3 sweep doc:
        mirror 0.01–0.13%/replicate across p_slot ∈ {0.01, 0.03}.)"""
        import random

        rng = random.Random(20260813)
        K, H, SLOTS, ALPHA, N = 8, 2, 20, 0.024, 2000

        def block_pf(p_slot):
            return sum(1 for _ in range(SLOTS) if rng.random() < p_slot) / SLOTS

        fwd = mir = 0
        for _ in range(N):
            a_slopes, f_slopes = [], []
            for _ in range(K):
                a = [block_pf(0.03) for _ in range(H)]
                f = [block_pf(0.03) for _ in range(H)]
                a_slopes.append(a[1] - a[0])
                f_slopes.append(f[1] - f[0])
            p_dom, p_ar, p_fd, p_fr = self._stat_quad(a_slopes, f_slopes)
            fired_fwd = p_dom <= ALPHA and p_ar <= ALPHA
            fired_mir = p_fd <= ALPHA and p_fr <= ALPHA
            assert not (fired_fwd and fired_mir)  # exclusivity, every rep
            fwd += fired_fwd
            mir += fired_mir
        # Healthy band: ≤ ~0.5% per replicate at 3× calibration (measured
        # 0.09–0.13% at 20k reps); allow generous MC slack at N=2000.
        assert mir / N < 0.01
        assert fwd / N < 0.01
