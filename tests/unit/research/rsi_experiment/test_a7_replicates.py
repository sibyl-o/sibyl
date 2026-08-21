"""P-A7-5c(1) pins: the A7 replicate family — a_own→ADAPTIVE / f→FROZEN
pinning, dims sealing, error-unit pool exclusion, measurement-pass
counting vs the sealed bar, determinism.
"""

from __future__ import annotations

import random

import numpy as np
import pytest


def _geom(n_events=8, k=4, seed=5):
    from sibyl.research.rsi_experiment.generators import FittedGeometry

    rng = random.Random(seed)
    mus, sigmas, lo, hi = [], [], [], []
    for _ in range(n_events):
        mu, s = 11.0 + rng.gauss(0, 0.01), 0.004 + 0.001 * rng.random()
        edges = np.linspace(mu - 2.5 * s, mu + 2.5 * s, k - 1)
        mus.append(mu)
        sigmas.append(s)
        lo.append(np.concatenate([[-np.inf], edges]))
        hi.append(np.concatenate([edges, [np.inf]]))
    return FittedGeometry(mus, sigmas, lo, hi)


def _batch_from_geom(geom):
    """Incumbent = a t-family fit on the same geometry (the realistic case;
    a uniform-random incumbent is tail-heavy and tail-floors every t-family
    proposal, gating nothing)."""
    from sibyl.research.rsi_experiment.gate import EventBatch
    from sibyl.research.rsi_experiment.generators import _t_family_ladder

    rng = random.Random(7)
    ladders, realized, days = [], [], []
    for i in range(len(geom.mus)):
        lad = _t_family_ladder(geom, i, nu=25.0, scale_mult=1.0 + 0.02 * rng.random(), shift=0.0)
        ladders.append(np.asarray(lad))
        realized.append(rng.randrange(len(lad)))
        days.append(i % 2)
    return EventBatch(ladders, realized, days)


class _ScriptedGen:
    """Deterministic param sequence through the REAL ladder builder."""

    taxonomy = "scripted"

    def __init__(self, geom, seq):
        self._geom, self._seq, self._pos = geom, seq, 0

    def propose(self, seed, feedback):  # noqa: ARG002
        from sibyl.research.rsi_experiment.generators import Proposal, _t_family_ladder

        p = self._seq[self._pos]
        self._pos += 1
        if p is None:
            return None
        ladders = [
            _t_family_ladder(
                self._geom,
                i,
                nu=p["nu"],
                scale_mult=p["scale_mult"],
                shift=p["shift_sd"] * self._geom.sigmas[i],
            )
            for i in range(len(self._geom.mus))
        ]
        return Proposal(ladders, self.taxonomy, params=dict(p))


def _mini_a7_rows(geom, batch, *, rounds=1, n_units=2, blocks=2, slots=2, error_unit=None):
    """Fixture built by RUNNING the real A7 machinery — statuses are the
    machinery's own verdicts, never hand-claimed (the fake-that-doesn't-
    model-the-API lesson). A7 statuses are world-draw-independent, so rows
    built under this batch replay exactly under any fresh world.
    ``error_unit`` post-stamps one row ERROR — legal because the pool
    excludes that unit, so it is never replayed."""
    from sibyl.research.rsi_experiment.gate import FrozenGate
    from sibyl.research.rsi_experiment.runner import PairState, run_a7_block
    from sibyl.research.rsi_experiment.state import Arm, ExperimentConfig

    cfg = ExperimentConfig(k_pairs=1, h_blocks=blocks, slots_per_block=slots, master_seed=424242)
    gate = FrozenGate(batch, cfg)
    arm_stream = {Arm.ADAPTIVE: "a_own", Arm.FROZEN: "f"}
    rows, i = [], 0
    for rnd in range(rounds):
        for cidx in range(n_units):
            seqs = {}
            for key in ("a", "f"):
                seq = []
                for _ in range(blocks * slots):
                    i += 1
                    seq.append(
                        {
                            "nu": 4.0 + (i % 17) * 0.5,
                            "scale_mult": 0.95 + (i % 7) * 0.02,
                            "shift_sd": -0.12 + (i % 11) * 0.025,
                        }
                    )
                seqs[key] = seq
            gen_a, gen_f = _ScriptedGen(geom, seqs["a"]), _ScriptedGen(geom, seqs["f"])
            pair = PairState.create(0, gen_a, gen_f, cfg)
            for b in range(blocks):
                res = run_a7_block(pair, b, gate, cfg)
                for arm, block_result in res.items():
                    for rec in block_result.records:
                        rows.append(
                            {
                                "stream": arm_stream[arm],
                                "round": rnd,
                                "collection_index": cidx,
                                "block": rec.slot.block,
                                "slot": rec.slot.slot_index,
                                "status": rec.status.value,
                                "params": dict(rec.params) if rec.params else None,
                                "invalid_text": rec.detail,
                            }
                        )
    assert any(r["status"] == "gated_scored" for r in rows), "fixture produced no gated slots"
    if error_unit is not None:
        stream, rnd, cidx = error_unit
        for r in rows:
            if (r["stream"], r["round"], r["collection_index"]) == (stream, rnd, cidx):
                r["status"], r["params"] = "error", None
                break
    return rows


class TestA7Replicates:
    def _fixture(self, **kw):
        geom = _geom()
        batch = _batch_from_geom(geom)
        return geom, batch, _mini_a7_rows(geom, batch, **kw)

    def _run(self, geom, batch, rows, *, n_replicates=3, bar=0.0, seed=99):
        from sibyl.research.rsi_experiment.a7_replicates import run_a7_replicates

        return run_a7_replicates(
            rows,
            geom=geom,
            base_batch=batch,
            n_replicates=n_replicates,
            k_pairs=2,
            h_blocks=2,
            slots_per_block=2,
            base_seed=seed,
            bar_m_bits=bar,
        )

    def test_family_shapes_and_determinism(self):
        geom, batch, rows = self._fixture()
        r1 = self._run(geom, batch, rows)
        r2 = self._run(geom, batch, rows)
        assert r1.n_replicates == 3
        assert len(r1.replicate_pass_counts) == 3
        assert len(r1.slope_delta_vectors) == 3
        assert all(len(v) == 2 for v in r1.slope_delta_vectors)  # K=2 pairs
        assert r1.replicate_pass_counts == r2.replicate_pass_counts
        assert r1.slope_delta_vectors == r2.slope_delta_vectors

    def test_error_units_are_excluded_from_the_pool(self):
        _geom_, _batch_, rows = self._fixture(error_unit=("a_own", 0, 0))
        from sibyl.research.rsi_experiment.a7_replicates import a7_pool_units

        pool = a7_pool_units(rows)
        # the errored a_own unit voids (0, cidx 0) — only cidx 1 remains
        assert all(cidx != 0 for (_rnd, cidx) in pool)
        assert (0, 1) in pool

    def test_pass_counting_is_measurement_passes_vs_bar(self):
        geom, batch, rows = self._fixture()
        low = self._run(geom, batch, rows, bar=-100.0)  # everything gated passes
        high = self._run(geom, batch, rows, bar=100.0)  # nothing passes
        assert all(c > 0 for c in low.replicate_pass_counts)
        assert all(c == 0 for c in high.replicate_pass_counts)

    def test_dims_sealed_to_corpus(self):
        from sibyl.research.rsi_experiment.a7_replicates import run_a7_replicates
        from sibyl.research.rsi_experiment.llm_nulls import ReplayIntegrityError

        geom, batch, rows = self._fixture()
        with pytest.raises(ReplayIntegrityError):
            run_a7_replicates(
                rows,
                geom=geom,
                base_batch=batch,
                n_replicates=1,
                k_pairs=2,
                h_blocks=4,  # reshape: 4×1 vs the corpus 2×2
                slots_per_block=1,
                base_seed=1,
                bar_m_bits=0.0,
            )

    def test_non_finite_bar_refuses(self):
        from sibyl.research.rsi_experiment.a7_replicates import run_a7_replicates
        from sibyl.research.rsi_experiment.llm_nulls import ReplayIntegrityError

        geom, batch, rows = self._fixture()
        with pytest.raises(ReplayIntegrityError, match="finite"):
            run_a7_replicates(
                rows,
                geom=geom,
                base_batch=batch,
                n_replicates=1,
                k_pairs=2,
                h_blocks=2,
                slots_per_block=2,
                base_seed=1,
                bar_m_bits=float("nan"),
            )


def _consistency_pair(replayed_statuses, *, recorded_slots=None):
    """Minimal PairState + recorded rows for direct assertion tests: one
    block, ADAPTIVE arm carries the given statuses, FROZEN arm mirrors."""
    from sibyl.research.rsi_experiment.runner import PairState
    from sibyl.research.rsi_experiment.state import (
        Arm,
        BlockResult,
        ProposalSlot,
        SlotRecord,
        SlotStatus,
    )

    pair = PairState(0, (None, None), 0)  # generators unused by the assertion
    for arm in (Arm.ADAPTIVE, Arm.FROZEN):
        br = BlockResult(0, arm, 0)
        for s, status in enumerate(replayed_statuses):
            rec = SlotRecord(ProposalSlot(0, arm, 0, s))
            rec.finalize(SlotStatus(status))
            if SlotStatus(status) is SlotStatus.GATED_SCORED:
                rec.score_s_bits = -0.5
            br.records.append(rec)
        pair.blocks.append(br)
    return pair


def _consistency_rows(statuses, *, slots=None):
    return [
        {"block": 0, "slot": i if slots is None else slots[i], "status": st}
        for i, st in enumerate(statuses)
    ]


class TestA7ReplayConsistencyClasses:
    """Round-20 (OpenAI) contract: identity/proximity evaluate at REALIZED
    cells, so gate-derived statuses may move within their class under a
    fresh world; replay-determined statuses must reproduce exactly."""

    def _assert(self, recorded_statuses, replayed_statuses, *, recorded_slots=None):
        from sibyl.research.rsi_experiment.a7_replicates import assert_a7_replay_consistency
        from sibyl.research.rsi_experiment.state import Arm

        pair = _consistency_pair(replayed_statuses)
        rows = _consistency_rows(recorded_statuses, slots=recorded_slots)
        assert_a7_replay_consistency(pair, {Arm.ADAPTIVE: rows, Arm.FROZEN: rows})

    def test_gate_derived_statuses_may_move_within_class(self):
        # recorded gated_scored replaying as proximity (and vice versa) is
        # legitimate world variance, never a corruption verdict
        self._assert(
            ["gated_scored", "ineligible_proximity"],
            ["ineligible_proximity", "gated_scored"],
        )

    def test_replay_determined_statuses_must_match_exactly(self):
        from sibyl.research.rsi_experiment.llm_nulls import ReplayIntegrityError

        with pytest.raises(ReplayIntegrityError, match="replay-determined"):
            self._assert(["duplicate", "gated_scored"], ["abstained", "gated_scored"])

    def test_gate_derived_cannot_leave_the_class(self):
        from sibyl.research.rsi_experiment.llm_nulls import ReplayIntegrityError

        with pytest.raises(ReplayIntegrityError, match="non-gate-derived"):
            self._assert(["gated_scored", "gated_scored"], ["abstained", "gated_scored"])

    def test_slot_identity_is_pinned(self):
        from sibyl.research.rsi_experiment.llm_nulls import ReplayIntegrityError

        with pytest.raises(ReplayIntegrityError, match="misaligned"):
            self._assert(
                ["gated_scored", "gated_scored"],
                ["gated_scored", "gated_scored"],
                recorded_slots=[1, 0],  # swapped recorded slot ids
            )

    def test_score_iff_gated_invariant(self):
        from sibyl.research.rsi_experiment.a7_replicates import assert_a7_replay_consistency
        from sibyl.research.rsi_experiment.llm_nulls import ReplayIntegrityError
        from sibyl.research.rsi_experiment.state import Arm

        pair = _consistency_pair(["gated_scored"])
        for b in pair.blocks:
            for rec in b.records:
                rec.score_s_bits = None  # gated without a score — machinery bug
        rows = _consistency_rows(["gated_scored"])
        with pytest.raises(ReplayIntegrityError, match="score presence"):
            assert_a7_replay_consistency(pair, {Arm.ADAPTIVE: rows, Arm.FROZEN: rows})
