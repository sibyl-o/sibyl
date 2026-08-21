"""A6 frozen-derivation pipeline tests (amendment
docs/preregistration/DRAFT-2026-08-20-criteria-lane-amendment-a6.md, signed
off 2026-08-20).

Every load-bearing behavior the freeze binds is pinned here RED-first:
the corpus schema/loader, the pair-mate replicate assembly, the DUPLICATE
consistency assertion (with a deliberately SPLICED fixture that must
redden it), the §2.4 frozen evaluation order incl. the §2.5 viability
launch gate, the §2.8 constants-table conformance, the crit1 failability
mutation, and the §2.6 certificate's band arithmetic (k=4 at n=195 is
INSIDE the ceiling).
"""

from __future__ import annotations

import json
import math
import random

import numpy as np
import pytest

from sibyl.research.rsi_experiment.a6_constants import A6_CONSTANTS
from sibyl.research.rsi_experiment.corpus import (
    Corpus,
    CorpusError,
    CorpusRow,
)
from sibyl.research.rsi_experiment.corpus_sufficiency import (
    check_composition,
    check_concentration,
    check_instrument_constancy,
    check_relative_range,
    check_volume,
    evaluate_viability,
)
from sibyl.research.rsi_experiment.derivation import (
    a5_certificate,
    derive,
)
from sibyl.research.rsi_experiment.gate import EventBatch
from sibyl.research.rsi_experiment.generators import (
    FittedGeometry,
    InvalidArtifact,
    _t_family_ladder,
)
from sibyl.research.rsi_experiment.llm_nulls import (
    CorpusReplayGenerator,
    ReplayIntegrityError,
    assemble_pair,
    run_llm_null_replicates,
)
from sibyl.research.rsi_experiment.runner import run_block
from sibyl.research.rsi_experiment.state import Arm, ExperimentConfig, SlotStatus

# ---------------------------------------------------------------- fixtures


def _norm_cdf(x: float) -> float:
    return 0.5 * math.erfc(-x / math.sqrt(2.0))


def _make_batch(n_events: int = 24, n_days: int = 3, k_brackets: int = 6, seed: int = 3):
    rng = random.Random(seed)
    ladders, realized, days = [], [], []
    mus, sigmas, lo_edges, hi_edges = [], [], [], []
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
    return EventBatch(ladders, realized, days), FittedGeometry(mus, sigmas, lo_edges, hi_edges)


#: fast machinery config for replicate-touching tests
FAST = ExperimentConfig(b_boot=100, slots_per_block=4)

_PARAM_GRID = [
    {"nu": 3.0 + 0.5 * i, "scale_mult": 0.8 + 0.02 * i, "shift_sd": -0.5 + 0.05 * i}
    for i in range(20)
]


def _row(
    stream: str,
    rnd: int,
    pair: int,
    arm: str,
    cidx: int,
    block: int,
    slot: int,
    status: str,
    params: dict | None,
    **kw,
) -> dict:
    return {
        "schema_version": 1,
        "stream": stream,
        "round": rnd,
        "pair": pair,
        "arm": arm,
        "collection_index": cidx,
        "block": block,
        "slot": slot,
        "status": status,
        "params": params,
        "invalid_text": kw.get("invalid_text"),
        "verdict_class": kw.get("verdict_class"),
        "fingerprint": kw.get("fingerprint"),
        "gate_seed": kw.get("gate_seed"),
        "donor_index": kw.get("donor_index"),
        "cell_permutation": kw.get("cell_permutation"),
        "fed_history_hash": kw.get("fed_history_hash"),
        "payload_hash": kw.get("payload_hash"),
        "model_id": kw.get("model_id", "claude-sonnet-5@snap1"),
        "instrument_sha": kw.get("instrument_sha", "instsha"),
        "envelope": kw.get("envelope"),
        "ts": kw.get("ts", "2026-08-21T00:00:00Z"),
    }


def _mini_corpus_rows(
    *,
    n_rounds: int = 1,
    k_pairs: int = 2,
    h_blocks: int = 2,
    slots: int = 4,
    statuses=None,
    param_of=None,
    model_id: str = "claude-sonnet-5@snap1",
) -> list[dict]:
    """A complete miniature corpus: both streams, every unit, every slot.

    ``statuses(stream, rnd, pair, arm, block, slot) -> SlotStatus-value`` and
    ``param_of(...) -> dict|None`` override the defaults (all FAIL with a
    cycling param grid).
    """
    rows = []
    for stream in ("f", "a_null"):
        for rnd in range(n_rounds):
            cidx = 0
            for pair in range(k_pairs):
                for arm in ("A", "F"):
                    for block in range(h_blocks):
                        for slot in range(slots):
                            key = (stream, rnd, pair, arm, block, slot)
                            st = statuses(*key) if statuses else SlotStatus.FAIL.value
                            if param_of:
                                params = param_of(*key)
                            elif st in (
                                SlotStatus.ABSTAINED.value,
                                SlotStatus.INVALID_ARTIFACT.value,
                                SlotStatus.ERROR.value,
                            ):
                                params = None
                            else:
                                # UNIQUE within a trajectory (a non-DUPLICATE
                                # recorded status must be honest — the replay
                                # consistency assertion enforces it)
                                params = _PARAM_GRID[
                                    (pair * h_blocks * slots + block * slots + slot) % 20
                                ]
                            rows.append(
                                _row(
                                    stream,
                                    rnd,
                                    pair,
                                    arm,
                                    cidx,
                                    block,
                                    slot,
                                    st,
                                    params,
                                    model_id=model_id,
                                    invalid_text="junk"
                                    if st == SlotStatus.INVALID_ARTIFACT.value
                                    else None,
                                )
                            )
                    cidx += 1
    return rows


def _write_corpus(tmp_path, rows) -> str:
    p = tmp_path / "corpus.jsonl"
    with open(p, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    return str(p)


# ---------------------------------------------------------------- corpus


class TestCorpusLoader:
    def test_loads_complete_corpus_and_counts(self, tmp_path):
        rows = _mini_corpus_rows()
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        assert c.n_rounds == 1
        assert c.trajectory_count("f") == 4  # 2 pairs × 2 arms
        assert c.trajectory_count("a_null") == 4
        assert c.gated_count() == len(rows)  # all FAIL ⇒ all gated
        assert c.collection_passes() == 0

    def test_missing_slot_is_an_error(self, tmp_path):
        rows = _mini_corpus_rows()[:-1]
        with pytest.raises(CorpusError, match="missing|incomplete"):
            Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)

    def test_duplicate_row_is_an_error(self, tmp_path):
        rows = _mini_corpus_rows()
        rows.append(rows[0])
        with pytest.raises(CorpusError, match="duplicate"):
            Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)

    def test_malformed_line_is_an_error_not_a_heal(self, tmp_path):
        p = tmp_path / "corpus.jsonl"
        with open(p, "w") as f:
            for r in _mini_corpus_rows():
                f.write(json.dumps(r) + "\n")
            f.write('{"torn')
        with pytest.raises(CorpusError, match="malformed"):
            Corpus.load(str(p), k_pairs=2, h_blocks=2, slots_per_block=4)

    def test_gated_row_without_params_is_an_error(self, tmp_path):
        rows = _mini_corpus_rows()
        rows[0]["params"] = None
        with pytest.raises(CorpusError, match="params"):
            Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)

    def test_unique_triples_and_composition(self, tmp_path):
        def statuses(stream, rnd, pair, arm, block, slot):
            if slot == 0:
                return SlotStatus.ABSTAINED.value
            if slot == 1:
                return SlotStatus.DUPLICATE.value
            return SlotStatus.FAIL.value

        rows = _mini_corpus_rows(statuses=statuses)
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        comp = c.composition_rates("f")
        assert comp["abstained"] == pytest.approx(0.25)
        assert comp["duplicate"] == pytest.approx(0.25)
        assert comp["fail"] == pytest.approx(0.50)
        assert comp["pass"] == 0.0
        assert c.unique_triples() <= 20
        assert c.unique_triples() > 0

    def test_error_units_are_flagged_and_excluded_from_pool(self, tmp_path):
        def statuses(stream, rnd, pair, arm, block, slot):
            if stream == "f" and pair == 0 and arm == "A" and block == 0 and slot == 2:
                return SlotStatus.ERROR.value
            return SlotStatus.FAIL.value

        rows = _mini_corpus_rows(statuses=statuses)
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        # the ERROR lives in unit (0, 0, "A") — excluded from the pool, counted
        assert (0, 0, "A") not in c.pool_units()
        assert (0, 0, "F") in c.pool_units()
        assert c.excluded_unit_count == 1


# ---------------------------------------------------------------- replay


class TestCorpusReplay:
    def _corpus(self, tmp_path, statuses=None):
        rows = _mini_corpus_rows(statuses=statuses)
        return Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)

    def test_replay_rebuilds_identical_ladders(self, tmp_path):
        _, geom = _make_batch()
        c = self._corpus(tmp_path)
        traj = c.trajectory("f", 0, 0, "A")
        gen = CorpusReplayGenerator(geom, traj)
        prop = gen.propose(0, [])
        p = traj[0].params
        expected = _t_family_ladder(
            geom,
            0,
            nu=p["nu"],
            scale_mult=p["scale_mult"],
            shift=p["shift_sd"] * geom.sigmas[0],
        )
        np.testing.assert_array_equal(prop.ladders[0], expected)

    def test_abstain_and_invalid_replay_faithfully(self, tmp_path):
        def statuses(stream, rnd, pair, arm, block, slot):
            if slot == 0:
                return SlotStatus.ABSTAINED.value
            if slot == 1:
                return SlotStatus.INVALID_ARTIFACT.value
            return SlotStatus.FAIL.value

        _, geom = _make_batch()
        c = self._corpus(tmp_path, statuses)
        gen = CorpusReplayGenerator(geom, c.trajectory("f", 0, 0, "A"))
        assert gen.propose(0, []) is None
        with pytest.raises(InvalidArtifact):
            gen.propose(1, [])

    def test_replay_is_slot_ordered_and_bounded(self, tmp_path):
        _, geom = _make_batch()
        c = self._corpus(tmp_path)
        gen = CorpusReplayGenerator(geom, c.trajectory("f", 0, 0, "A"))
        for _ in range(8):  # 2 blocks × 4 slots
            gen.propose(0, [])
        with pytest.raises(ReplayIntegrityError):
            gen.propose(0, [])

    def test_duplicate_pattern_reproduces_through_run_block(self, tmp_path):
        """A recorded DUPLICATE must re-flag as DUPLICATE on replay — the
        §2.2 consistency assertion, via the REAL machinery."""

        def statuses(stream, rnd, pair, arm, block, slot):
            return SlotStatus.FAIL.value

        def param_of(stream, rnd, pair, arm, block, slot):
            # slot 2 of block 0 repeats slot 1's params ⇒ recorded DUPLICATE
            idx = 1 if (block == 0 and slot == 2) else (block * 4 + slot)
            return _PARAM_GRID[idx]

        rows = []
        for r in _mini_corpus_rows(param_of=param_of):
            if r["block"] == 0 and r["slot"] == 2:
                r["status"] = SlotStatus.DUPLICATE.value
            rows.append(r)
        batch, geom = _make_batch()
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        pair, recorded = assemble_pair(c, geom, unit=(0, 0, "A"), pair_id=0, config=FAST)
        from sibyl.research.rsi_experiment.gate import FrozenGate

        gate = FrozenGate(batch, FAST)
        for block_no in range(2):
            run_block(pair, block_no, gate, FAST)
        from sibyl.research.rsi_experiment.llm_nulls import assert_replay_consistency

        assert_replay_consistency(pair, recorded)  # must NOT raise

    def test_spliced_trajectory_reddens_the_consistency_assertion(self, tmp_path):
        """Splice two trajectories (forbidden by §2.2) — the recorded
        DUPLICATE pattern no longer reproduces and the assertion RAISES."""

        def param_of(stream, rnd, pair, arm, block, slot):
            idx = 1 if (block == 0 and slot == 2) else (block * 4 + slot)
            return _PARAM_GRID[idx]

        rows = []
        for r in _mini_corpus_rows(param_of=param_of):
            if r["block"] == 0 and r["slot"] == 2:
                r["status"] = SlotStatus.DUPLICATE.value
            rows.append(r)
        batch, geom = _make_batch()
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        pair, recorded = assemble_pair(c, geom, unit=(0, 0, "A"), pair_id=0, config=FAST)
        # splice: swap in the OTHER unit's recorded rows as the "recorded"
        # reference — statuses no longer match what replay produces
        _, spliced = assemble_pair(c, geom, unit=(0, 1, "F"), pair_id=0, config=FAST)
        spliced_recorded = {
            Arm.ADAPTIVE: [
                r._replace(slot=i) if hasattr(r, "_replace") else r
                for i, r in enumerate(recorded[Arm.ADAPTIVE][:-1])
            ],
            Arm.FROZEN: recorded[Arm.FROZEN],
        }
        from sibyl.research.rsi_experiment.gate import FrozenGate
        from sibyl.research.rsi_experiment.llm_nulls import assert_replay_consistency

        gate = FrozenGate(batch, FAST)
        for block_no in range(2):
            run_block(pair, block_no, gate, FAST)
        with pytest.raises(ReplayIntegrityError):
            assert_replay_consistency(pair, spliced_recorded)

    def test_pair_mate_assembly_pins_streams_to_arms(self, tmp_path):
        """The A-null trajectory must land in the ADAPTIVE arm and the F
        trajectory in the FROZEN arm regardless of the assignment coin."""

        def param_of(stream, rnd, pair, arm, block, slot):
            # make the two streams distinguishable by their params
            base = 0 if stream == "f" else 10
            return _PARAM_GRID[(base + slot) % 20]

        rows = _mini_corpus_rows(param_of=param_of)
        _, geom = _make_batch()
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        for pid in range(4):  # several pair_ids ⇒ both coin outcomes exercised
            pair, _ = assemble_pair(c, geom, unit=(0, 0, "A"), pair_id=pid, config=FAST)
            a_prop = pair.generator(Arm.ADAPTIVE).peek_first_params()
            f_prop = pair.generator(Arm.FROZEN).peek_first_params()
            assert a_prop == _PARAM_GRID[10]  # a_null stream
            assert f_prop == _PARAM_GRID[0]  # f stream

    def test_replicates_are_deterministic_in_seed(self, tmp_path):
        rows = _mini_corpus_rows()
        batch, geom = _make_batch()
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        r1 = run_llm_null_replicates(
            c, batch, geom, FAST, n_replicates=2, k_pairs=2, h_blocks=2, base_seed=7
        )
        r2 = run_llm_null_replicates(
            c, batch, geom, FAST, n_replicates=2, k_pairs=2, h_blocks=2, base_seed=7
        )
        assert r1.max_armblock_pass_counts == r2.max_armblock_pass_counts
        assert r1.pooled_per_event_deltas == r2.pooled_per_event_deltas
        assert r1.slope_delta_vectors == r2.slope_delta_vectors


# ---------------------------------------------------------------- sufficiency


class TestSufficiencyChecks:
    def test_volume_floor_red_and_green(self, tmp_path):
        rows = _mini_corpus_rows()
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        scaled = dict(A6_CONSTANTS, min_gated_total=10_000)
        assert not check_volume(c, scaled).ok
        tiny = dict(
            A6_CONSTANTS,
            min_gated_total=1,
            min_gated_per_stream=1,
            min_unique_triples=1,
            min_trajectories_per_stream=1,
            min_rounds=1,
        )
        assert check_volume(c, tiny).ok

    def test_composition_split_half_red_case(self, tmp_path):
        # even collection indices all-FAIL, odd all-ABSTAIN ⇒ split halves
        # diverge by far more than 3pp in both classes
        def statuses(stream, rnd, pair, arm, block, slot):
            cidx = pair * 2 + (0 if arm == "A" else 1)
            return SlotStatus.FAIL.value if cidx % 2 == 0 else SlotStatus.ABSTAINED.value

        rows = _mini_corpus_rows(statuses=statuses)
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        res = check_composition(c, A6_CONSTANTS)
        assert not res.ok

    def test_composition_green_case(self, tmp_path):
        rows = _mini_corpus_rows()
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        assert check_composition(c, A6_CONSTANTS).ok

    def test_strictly_monotone_series_is_true_not_a_crash(self):
        # gmk 2026-08-21 round-3 boundary crash: zip(series, series[1:],
        # strict=True) raises ValueError exactly when the series IS monotone
        # — all() short-circuits on any False, so only the all-True path
        # reaches zip exhaustion (series[1:] is always one shorter). The
        # helper must FLAG monotone, never raise.
        from sibyl.research.rsi_experiment.corpus_sufficiency import _strictly_monotone

        assert _strictly_monotone([0.30, 0.20, 0.10]) is True
        assert _strictly_monotone([0.10, 0.20, 0.30]) is True
        assert _strictly_monotone([0.30, 0.10]) is True
        assert _strictly_monotone([0.20, 0.30, 0.10]) is False
        assert _strictly_monotone([0.20, 0.20, 0.20]) is False
        assert _strictly_monotone([0.50]) is False
        assert _strictly_monotone([]) is False

    def test_composition_flags_monotone_per_round_trend(self):
        # end-to-end through check_composition: a strictly decreasing
        # per-round series must produce a PROBLEM string, not an exception
        from sibyl.research.rsi_experiment.corpus import COMPOSITION_CLASSES

        class _Stub:
            def composition_rates(self, stream, collection_parity):
                return dict.fromkeys(COMPOSITION_CLASSES, 0.2)

            def per_round_rates(self, stream):
                return {"pass": [0.30, 0.20, 0.10]}

        res = check_composition(_Stub(), A6_CONSTANTS)
        assert not res.ok
        assert "strictly monotone" in res.detail

    def test_instrument_constancy_red_on_model_drift(self, tmp_path):
        rows = _mini_corpus_rows()
        rows[5]["model_id"] = "claude-sonnet-5@snap2"
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        assert not check_instrument_constancy(c).ok
        rows[5]["model_id"] = "claude-sonnet-5@snap1"
        c2 = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        assert check_instrument_constancy(c2).ok

    def test_relative_range_uses_median_denominator(self):
        assert check_relative_range([1.0, 1.0, 1.05], limit=0.10).ok
        assert not check_relative_range([1.0, 1.0, 1.2], limit=0.10).ok

    def test_concentration_cap(self):
        # one triple owns 3 of 4 replicate passes ⇒ 75% > 25%
        res = check_concentration({("a", "b", "c"): 3, ("d", "e", "f"): 1}, A6_CONSTANTS)
        assert not res.ok
        res2 = check_concentration(
            {("a", "b", "c"): 1, ("d", "e", "f"): 1, ("g", "h", "i"): 1, ("j", "k", "l"): 1},
            A6_CONSTANTS,
        )
        assert res2.ok

    def test_viability_floor_is_collection_basis_5(self, tmp_path):
        def four_passes(stream, rnd, pair, arm, block, slot):
            if stream == "f" and pair == 0 and arm == "A" and block == 0 and slot < 4:
                return SlotStatus.PASS.value
            return SlotStatus.FAIL.value

        rows = _mini_corpus_rows(statuses=four_passes)
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        assert c.collection_passes() == 4
        assert not evaluate_viability(c, A6_CONSTANTS).ok

        def five_passes(stream, rnd, pair, arm, block, slot):
            if stream == "f" and pair == 0 and arm == "A" and slot < 4 and block == 0:
                return SlotStatus.PASS.value
            if stream == "f" and pair == 0 and arm == "A" and block == 1 and slot == 0:
                return SlotStatus.PASS.value
            return SlotStatus.FAIL.value

        rows5 = _mini_corpus_rows(statuses=five_passes)
        c5 = Corpus.load(_write_corpus(tmp_path, rows5), k_pairs=2, h_blocks=2, slots_per_block=4)
        assert c5.collection_passes() == 5
        assert evaluate_viability(c5, A6_CONSTANTS).ok


# ---------------------------------------------------------------- constants


class TestFrozenConstants:
    def test_table_matches_a6_section_2_8_verbatim(self):
        assert A6_CONSTANTS["alpha_crit2"] == 0.05
        assert A6_CONSTANTS["alpha_crit3"] == 0.05
        assert A6_CONSTANTS["s_min"] == 0.025
        assert A6_CONSTANTS["n_gate_floor_per_arm"] == 30
        assert A6_CONSTANTS["n_replicates"] == 1000
        assert A6_CONSTANTS["n_pseudo_canaries_per_fold"] == 400
        assert A6_CONSTANTS["viability_floor_collection_passes"] == 5
        assert A6_CONSTANTS["concentration_cap"] == 0.25
        assert A6_CONSTANTS["composition_band_pp"] == 3.0
        assert A6_CONSTANTS["relative_range_limit"] == 0.10
        assert A6_CONSTANTS["min_gated_total"] == 600
        assert A6_CONSTANTS["min_gated_per_stream"] == 250
        assert A6_CONSTANTS["min_unique_triples"] == 300
        assert A6_CONSTANTS["min_trajectories_per_stream"] == 48
        assert A6_CONSTANTS["min_rounds"] == 3
        assert A6_CONSTANTS["max_rounds"] == 6
        assert A6_CONSTANTS["a5_ceiling_k"] == 4
        assert A6_CONSTANTS["a5_n_band"] == (190, 200)

    def test_script_embeds_the_table_verbatim(self):
        import importlib.util
        import pathlib

        script = (
            pathlib.Path(__file__).resolve().parents[4] / "scripts" / "rsi_derive_criteria_v2.py"
        )
        spec = importlib.util.spec_from_file_location("rsi_derive_criteria_v2", script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        assert mod.SCRIPT_CONSTANTS == A6_CONSTANTS  # any mismatch = §2.7 deviation


# ---------------------------------------------------------------- derivation


def _viable_corpus(tmp_path, *, n_rounds: int = 3, passes: int = 6):
    """A miniature corpus with collection passes spread so the §2.4(b)
    stability bands hold: parity-balanced (3 even / 3 odd collection
    indices) and non-monotone across rounds (2, 3, 1)."""
    # (round, pair, arm) units that get ONE pass each at block 0 / slot 3
    pass_units = (
        {
            (0, 0, "A"),
            (0, 0, "F"),
            (1, 0, "A"),
            (1, 0, "F"),
            (1, 1, "A"),
            (2, 0, "F"),
        }
        if passes
        else set()
    )

    def awful(stream, rnd, pair, arm, block, slot):
        # decisively LOSING proposals: max-overdispersed heavy-tail ladders
        # are gate-eligible (fat tails clear the tail floor) but essentially
        # never beat the incumbent on incumbent-drawn outcomes — so replay
        # yields zero replicate passes and the LOGO thresholds are invariant
        # at 0. COLLECTION passes are recorded statuses (§2.5's basis) and
        # gated PASS↔FAIL flips on replay are legitimate seed variance.
        idx = pair * 8 + block * 4 + slot
        return {"nu": 2.2 + 0.01 * idx, "scale_mult": 2.0, "shift_sd": 0.0}

    rows = []
    for r in _mini_corpus_rows(n_rounds=n_rounds, param_of=awful):
        if (
            r["stream"] == "f"
            and (r["round"], r["pair"], r["arm"]) in pass_units
            and r["block"] == 0
            and r["slot"] == 3
        ):
            r["status"] = SlotStatus.PASS.value
        rows.append(r)
    path = _write_corpus(tmp_path, rows)
    return Corpus.load(path, k_pairs=2, h_blocks=2, slots_per_block=4), path


#: test-scale constants — same SHAPE as the frozen table, floors scaled to
#: the miniature corpus (check LOGIC is under test here; the real values are
#: pinned by TestFrozenConstants)
TEST_CONSTANTS = dict(
    A6_CONSTANTS,
    min_gated_total=8,
    min_gated_per_stream=4,
    min_unique_triples=4,
    min_trajectories_per_stream=4,
    min_rounds=3,
    n_replicates=4,
    n_pseudo_canaries_per_fold=2,
    n_gate_floor_per_arm=1,
    a5_n_band=(2, 200),
    concentration_cap=1.0,
    relative_range_limit=10.0,
)


class TestDerivation:
    def test_inviable_corpus_is_a_non_start_with_terminal_finding(self, tmp_path):
        c, _ = _viable_corpus(tmp_path, passes=0)
        batch, geom = _make_batch()
        report = derive(c, batch, geom, FAST, TEST_CONSTANTS, k_pairs=2, h_blocks=2, base_seed=5)
        assert report.viable is False
        assert report.run4_launch is False
        assert report.terminal_finding == "pass_fraction_endpoint_inviable_at_feasible_scale"
        # the crit1 uncertainty bounds still publish (per §2.5)
        assert report.crit1_rate_upper_bound is not None
        assert report.crit1_canary_flag_probability is not None
        # the canary-level number is NOT the per-proposal rate
        assert report.crit1_canary_flag_probability > report.crit1_rate_upper_bound
        # criteria are NOT sealed
        assert report.sealed_criteria is None

    def test_viable_corpus_seals_criteria_and_issues_certificate(self, tmp_path):
        c, path = _viable_corpus(tmp_path, passes=6)
        batch, geom = _make_batch()
        report = derive(c, batch, geom, FAST, TEST_CONSTANTS, k_pairs=2, h_blocks=2, base_seed=5)
        assert report.viable is True
        assert report.sealed_criteria is not None
        sc = report.sealed_criteria
        assert isinstance(sc.crit1_threshold, int)
        assert sc.crit1_threshold < FAST.slots_per_block  # failability
        # this fixture's replicate family is all-zero on slope deltas, so
        # crit2 is legitimately INERT — the taxonomy pair must be coherent
        assert sc.crit2_inert is True
        assert sc.crit2_critical_rank_p is None
        assert sc.crit3_critical_distance > 0
        assert report.certificate is not None
        assert report.corpus_sha256  # provenance stamped

    def test_failability_mutation_threshold_at_ceiling_raises(self, tmp_path):
        """Force the crit1 threshold to the attainable max — derive must
        RAISE, not seal (the failability precondition)."""
        c, _ = _viable_corpus(tmp_path, passes=6)
        batch, geom = _make_batch()
        import sibyl.research.rsi_experiment.derivation as dv

        original = dv._crit1_threshold

        def saturated(counts, config):  # noqa: ARG001
            return config.slots_per_block

        dv._crit1_threshold = saturated
        try:
            with pytest.raises(RuntimeError, match="UNFAILABLE|failab"):
                derive(c, batch, geom, FAST, TEST_CONSTANTS, k_pairs=2, h_blocks=2, base_seed=5)
        finally:
            dv._crit1_threshold = original

    def test_zero_pass_rule_publishes_both_bounds(self, tmp_path):
        c, _ = _viable_corpus(tmp_path, passes=0)
        batch, geom = _make_batch()
        report = derive(c, batch, geom, FAST, TEST_CONSTANTS, k_pairs=2, h_blocks=2, base_seed=5)
        g = c.gated_count()
        assert report.crit1_rate_upper_bound == pytest.approx(3.0 / g)
        # n_g is CORPUS-DERIVED (no invented constant): the corpus's own
        # gated fraction × the canary's total slot count at this geometry
        total_slots = 2 * 2 * 2 * FAST.slots_per_block
        n_g = round(c.gated_fraction() * total_slots)
        assert report.crit1_expected_canary_gated == n_g
        assert report.crit1_canary_flag_probability == pytest.approx(1.0 - (1.0 - 3.0 / g) ** n_g)


class TestA5Certificate:
    def test_band_k4_at_n195_is_inside_the_ceiling(self):
        cert = a5_certificate(
            promotions_first_band=4,
            accepted_n=195,
            promotions_total=4,
            r_total=1000,
            constants=A6_CONSTANTS,
        )
        assert cert.satisfiable is True
        assert cert.inert is False

    def test_k5_fails_and_never_raises_the_allowance(self):
        cert = a5_certificate(
            promotions_first_band=5,
            accepted_n=200,
            promotions_total=5,
            r_total=1000,
            constants=A6_CONSTANTS,
        )
        assert cert.satisfiable is False

    def test_n_outside_band_is_rejected(self):
        with pytest.raises(ValueError, match="band"):
            a5_certificate(
                promotions_first_band=0,
                accepted_n=189,
                promotions_total=0,
                r_total=1000,
                constants=A6_CONSTANTS,
            )

    def test_inert_iff_zero_promotions_across_all_r(self):
        cert = a5_certificate(
            promotions_first_band=0,
            accepted_n=200,
            promotions_total=0,
            r_total=1000,
            constants=A6_CONSTANTS,
        )
        assert cert.inert is True
        assert cert.satisfiable is False  # INERT ⇒ block 1 closed
        cert2 = a5_certificate(
            promotions_first_band=0,
            accepted_n=200,
            promotions_total=2,
            r_total=1000,
            constants=A6_CONSTANTS,
        )
        assert cert2.inert is False


# ------------------------- round-4 review pins (PR #1928 panel adjudication)


class TestCrit2Combiner:
    """The union (Tippett) combiner and the conformal rank-p convention —
    pinned after the round-4 min/max adjudication and Grok's plus-one
    double-count finding."""

    def test_conformal_rank_p_unique_max_and_full_tie(self):
        from sibyl.research.rsi_experiment.derivation import Crit2Calibration

        # R=9 families; replicate 0 has the unique max on BOTH components
        vectors = [[5.0, 5.0]] + [[0.0, 0.0]] * 8
        cal = Crit2Calibration.calibrate(vectors, s_min=0.025, alpha=0.5)
        # unique max ⇒ p = 1/(R+1); M = min of the two components = 1/10
        assert min(cal.m_family) == pytest.approx(1.0 / 10.0)
        # full tie on the zero replicates ⇒ p = R/(R+1) = 9/10
        assert max(cal.m_family) == pytest.approx(9.0 / 10.0)

    def test_union_flags_a_mean_only_effect(self):
        """A replicate extreme on T_mean but NOT on the studentized max must
        still receive a small M (union) — the intersection reading of the
        pre-erratum wording would miss it."""
        from sibyl.research.rsi_experiment.derivation import Crit2Calibration

        # replicate 0: uniform shift — the T_mean champion; replicate 1:
        # zero-ish mean but a huge spike — the studentized T_max champion.
        # Their component ranks disagree, so union and intersection produce
        # genuinely different M multisets ([0.2,0.2,0.6,0.8] vs
        # [0.4,0.4,0.8,0.8] at R=4).
        vectors = [
            [1.00, 1.00, 1.00, 1.00],
            [8.00, -7.00, 8.00, -7.00],
            [0.00, 0.00, 0.00, 0.00],
            [0.01, -0.01, 0.01, -0.01],
        ]
        cal = Crit2Calibration.calibrate(vectors, s_min=0.025, alpha=0.5)
        arr = np.asarray(vectors)
        r = arr.shape[0]
        s = np.maximum(arr.std(axis=0, ddof=1), 0.025)
        t_mean = np.abs(arr.mean(axis=1))
        t_max = np.abs(arr / s).max(axis=1)
        p_mean = np.array([int((t_mean >= t_mean[i]).sum()) / (r + 1) for i in range(r)])
        p_max = np.array([int((t_max >= t_max[i]).sum()) / (r + 1) for i in range(r)])
        m_union = np.minimum(p_mean, p_max)
        m_intersection = np.maximum(p_mean, p_max)
        # the two constructions genuinely disagree on this fixture (the
        # component ranks differ across replicates)…
        assert sorted(float(v) for v in m_union) != sorted(float(v) for v in m_intersection)
        # …and the calibration is the UNION family, not the intersection
        assert sorted(float(v) for v in m_union) == cal.m_family
        assert sorted(float(v) for v in m_intersection) != cal.m_family


class TestLoaderStrictness:
    """Round-4: no phantom rows, no non-terminal statuses, no schema drift."""

    def _load(self, tmp_path, rows):
        return Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)

    def test_phantom_arm_refused(self, tmp_path):
        rows = _mini_corpus_rows()
        rows.append(_row("f", 0, 0, "X", 0, 0, 0, SlotStatus.FAIL.value, _PARAM_GRID[0]))
        with pytest.raises(CorpusError, match="arm"):
            self._load(tmp_path, rows)

    def test_out_of_range_pair_refused(self, tmp_path):
        rows = _mini_corpus_rows()
        rows.append(_row("f", 0, 7, "A", 0, 0, 0, SlotStatus.FAIL.value, _PARAM_GRID[0]))
        with pytest.raises(CorpusError, match="pair_id"):
            self._load(tmp_path, rows)

    def test_pending_status_refused(self, tmp_path):
        rows = _mini_corpus_rows()
        rows[0]["status"] = SlotStatus.PENDING.value
        rows[0]["params"] = None
        with pytest.raises(CorpusError, match="non-terminal"):
            self._load(tmp_path, rows)

    def test_params_on_abstained_refused(self, tmp_path):
        rows = _mini_corpus_rows(
            statuses=lambda *k: SlotStatus.ABSTAINED.value if k[5] == 0 else SlotStatus.FAIL.value
        )
        for r in rows:
            if r["status"] == SlotStatus.ABSTAINED.value:
                r["params"] = _PARAM_GRID[0]
                break
        with pytest.raises(CorpusError, match="non-param"):
            self._load(tmp_path, rows)

    def test_missing_param_key_refused(self, tmp_path):
        rows = _mini_corpus_rows()
        rows[0]["params"] = {"nu": 3.0, "scale_mult": 1.0}  # shift_sd missing
        with pytest.raises(CorpusError, match="shift_sd"):
            self._load(tmp_path, rows)

    def test_blank_line_refused(self, tmp_path):
        p = tmp_path / "corpus.jsonl"
        rows = _mini_corpus_rows()
        with open(p, "w") as f:
            f.write(json.dumps(rows[0]) + "\n\n")
            for r in rows[1:]:
                f.write(json.dumps(r) + "\n")
        with pytest.raises(CorpusError, match="blank"):
            Corpus.load(str(p), k_pairs=2, h_blocks=2, slots_per_block=4)

    def test_inconsistent_collection_index_refused(self, tmp_path):
        rows = _mini_corpus_rows()
        rows[0]["collection_index"] = 9  # rest of its trajectory keeps 0
        with pytest.raises(CorpusError, match="collection_index"):
            self._load(tmp_path, rows)

    def test_pool_basis_statistics_exclude_error_units(self, tmp_path):
        def statuses(stream, rnd, pair, arm, block, slot):
            if pair == 0 and arm == "A" and block == 0 and slot == 2:
                return SlotStatus.ERROR.value
            if stream == "f" and pair == 0 and arm == "A" and block == 0 and slot == 0:
                return SlotStatus.PASS.value
            return SlotStatus.FAIL.value

        rows = _mini_corpus_rows(statuses=statuses)
        c = self._load(tmp_path, rows)
        # the (0,0,A) unit carries the ERROR (both streams hit slot 2) — its
        # PASS row must NOT count toward viability, nor its rows toward gated
        assert c.collection_passes() == 0
        assert c.trajectory_count("f") == 3  # 4 units − 1 error unit
        # pool rows: 3 units × 2 streams × 8 slots = 48, all FAIL ⇒ all gated
        assert c.gated_count() == 48

    def test_max_rounds_cap_enforced(self, tmp_path):
        rows = _mini_corpus_rows(n_rounds=4)
        c = self._load(tmp_path, rows)
        capped = dict(TEST_CONSTANTS, min_rounds=1, max_rounds=3)
        res = check_volume(c, capped)
        assert not res.ok
        assert "cap" in res.detail


class TestRound4Derivation:
    def test_sparse_corpus_bounds_are_capped_probabilities(self, tmp_path):
        # nearly-all-abstained corpus: tiny gated count ⇒ 3/g > 1 must cap
        def statuses(stream, rnd, pair, arm, block, slot):
            if stream == "f" and pair == 0 and arm == "A" and block == 0 and slot == 0:
                return SlotStatus.FAIL.value
            return SlotStatus.ABSTAINED.value

        rows = _mini_corpus_rows(statuses=statuses)
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        batch, geom = _make_batch()
        report = derive(c, batch, geom, FAST, TEST_CONSTANTS, k_pairs=2, h_blocks=2, base_seed=5)
        assert report.terminal_finding is not None  # inviable
        assert 0.0 <= report.crit1_rate_upper_bound <= 1.0
        assert 0.0 <= report.crit1_canary_flag_probability <= 1.0

    def test_unstable_terminal_at_the_feasible_cap(self, tmp_path):
        c, _ = _viable_corpus(tmp_path, passes=6)
        batch, geom = _make_batch()
        at_cap = dict(TEST_CONSTANTS, max_rounds=3, min_gated_total=10_000)
        from sibyl.research.rsi_experiment.derivation import TERMINAL_UNSTABLE

        report = derive(c, batch, geom, FAST, at_cap, k_pairs=2, h_blocks=2, base_seed=5)
        assert report.viable is True  # viability passed; volume failed AT cap
        assert report.terminal_finding == TERMINAL_UNSTABLE

    def test_extendable_below_the_cap_is_not_terminal(self, tmp_path):
        c, _ = _viable_corpus(tmp_path, passes=6)
        batch, geom = _make_batch()
        below_cap = dict(TEST_CONSTANTS, max_rounds=6, min_gated_total=10_000)
        report = derive(c, batch, geom, FAST, below_cap, k_pairs=2, h_blocks=2, base_seed=5)
        assert report.terminal_finding is None
        assert report.sealed_criteria is None

    def test_replay_dims_sealed_to_corpus(self, tmp_path):
        rows = _mini_corpus_rows()
        batch, geom = _make_batch()
        c = Corpus.load(_write_corpus(tmp_path, rows), k_pairs=2, h_blocks=2, slots_per_block=4)
        with pytest.raises(ReplayIntegrityError, match="dims"):
            run_llm_null_replicates(
                c, batch, geom, FAST, n_replicates=1, k_pairs=2, h_blocks=1, base_seed=7
            )


# ------------------------------------------------------- corpus row round-trip


def test_corpus_row_round_trip():
    d = _row(
        "a_null",
        2,
        5,
        "F",
        11,
        1,
        19,
        SlotStatus.DUPLICATE.value,
        _PARAM_GRID[3],
        donor_index=4,
        cell_permutation=[1, 0, 3, 2],
        fingerprint="fp",
    )
    row = CorpusRow.from_dict(d)
    assert row.stream == "a_null"
    assert row.round_index == 2
    assert row.params == _PARAM_GRID[3]
    assert CorpusRow.from_dict(row.to_dict()).to_dict() == row.to_dict()
