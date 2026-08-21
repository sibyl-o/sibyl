"""P-A7-5c(2) pins: the criteria binding — hook contract (sealed payload,
terminal on instability, structural raise on unfailability), §2.9 α_pass
consistency publication, zero-pass structural note.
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
    taxonomy = "scripted"

    def __init__(self, geom, seq):
        self._geom, self._seq, self._pos = geom, seq, 0

    def propose(self, seed, feedback):  # noqa: ARG002
        from sibyl.research.rsi_experiment.generators import Proposal, _t_family_ladder

        p = self._seq[self._pos]
        self._pos += 1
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


def _grid_corpus(geom, batch, *, rounds=2, blocks=2, slots=4):
    """Machinery-built FULL-GRID corpus (k_pairs=1 → cidx 0/1), loadable by
    direct A7Corpus construction. a_null mirrors a_own's rows at the same
    coordinates — it is never replayed, only counted."""
    from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
    from sibyl.research.rsi_experiment.collector import unit_map
    from sibyl.research.rsi_experiment.gate import FrozenGate
    from sibyl.research.rsi_experiment.runner import PairState, run_a7_block
    from sibyl.research.rsi_experiment.state import Arm, ExperimentConfig

    cfg = ExperimentConfig(k_pairs=1, h_blocks=blocks, slots_per_block=slots, master_seed=424242)
    gate = FrozenGate(batch, cfg)
    arm_stream = {Arm.ADAPTIVE: "a_own", Arm.FROZEN: "f"}
    rows, i = [], 0
    for rnd in range(rounds):
        for cidx in range(2):
            seq_a, seq_f = [], []
            for seq in (seq_a, seq_f):
                for j in range(blocks * slots):
                    i += 1
                    # alternate near-incumbent / detuned-wide proposals so no
                    # single block can hold slots_per_block top scorers (a
                    # saturated arm-block makes crit1 unfailable at toy scale)
                    detune = 1.30 if j % 2 else 1.0
                    seq.append(
                        {
                            "nu": 4.0 + (i % 17) * 0.5,
                            "scale_mult": (0.95 + (i % 7) * 0.02) * detune,
                            "shift_sd": -0.12 + (i % 11) * 0.025,
                        }
                    )
            pair = PairState.create(0, _ScriptedGen(geom, seq_a), _ScriptedGen(geom, seq_f), cfg)
            want_pair, want_arm = unit_map(cidx, k_pairs=1)
            for b in range(blocks):
                res = run_a7_block(pair, b, gate, cfg)
                for arm, block_result in res.items():
                    for rec in block_result.records:
                        base = {
                            "round": rnd,
                            "pair": want_pair,
                            "arm": want_arm,
                            "collection_index": cidx,
                            "block": rec.slot.block,
                            "slot": rec.slot.slot_index,
                            "status": rec.status.value,
                            "params": dict(rec.params) if rec.params else None,
                            "invalid_text": rec.detail,
                            "score_s_bits": rec.score_s_bits,
                            "world_block_id": f"r{rnd}-u{cidx}-b{rec.slot.block}",
                        }
                        rows.append({**base, "stream": arm_stream[arm]})
                        if arm is Arm.ADAPTIVE:
                            rows.append({**base, "stream": "a_null"})
    assert any(r["status"] == "gated_scored" for r in rows)
    return A7Corpus(rows, k_pairs=1, h_blocks=blocks, slots_per_block=slots)


def _cert(bar):
    from sibyl.research.rsi_experiment.a7_bar import BarCertificate

    return BarCertificate(
        bar_m_bits=bar,
        n_ref=10,
        n_blocks_ref=4,
        block_bootstrap_ci=(bar - 0.5, bar + 0.5),
        per_stream_pass={"f": 0.1, "a_own": 0.1, "a_null": 0.1},
        alpha_pass=0.10,
        validation_rate_band=(0.0, 0.3),
        corpus_sha256="testsha",
    )


def _constants(**over):
    from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS

    c = dict(A7_CONSTANTS)
    c.update(
        {
            "n_replicates": 6,
            "n_pseudo_canaries_per_fold": 2,
            "canary_k": 2,
            "canary_h": 2,
            "block_slots": 4,
            "a5_n_band": (1, 200),
            "relative_range_limit": 10.0,
        }
    )
    c.update(over)
    return c


class TestA7Criteria:
    # The sealed-path tests run in the ZERO-measurement-pass regime (a bar
    # above every fresh-world score) — the A6 sealed-fixture pattern:
    # stability is then STRUCTURAL (LOGO thresholds invariant at 0, crit2
    # coherently INERT, concentration vacuous), not tuned luck at toy scale.
    # Nonzero pass mechanics are pinned by test_a7_replicates; nonzero §2.9
    # rates by test_alpha_pass_consistency_rates below.

    def _sealed_run(self, *, bar=100.0, **const_over):
        from sibyl.research.rsi_experiment.a7_criteria import make_a7_criteria_hook

        geom = _geom()
        batch = _batch_from_geom(geom)
        corpus = _grid_corpus(geom, batch)
        hook = make_a7_criteria_hook(
            batch=batch, geom=geom, base_seed=31, constants=_constants(**const_over)
        )
        return hook(corpus, _cert(bar))

    def test_sealed_verdict_and_payload(self):
        result = self._sealed_run()
        assert result["verdict"] == "sealed"
        sc = result["sealed_criteria"]
        assert isinstance(sc["crit1_threshold"], int)
        assert "crit2_inert" in sc and "crit3_critical_distance" in sc
        assert sc["crit3_critical_distance"] > 0  # real KS numbers, bar-free
        assert sc["n_gate_floor_per_arm"] == 30
        assert result["certificate"]["r_total"] == 6
        assert all(c["ok"] for c in result["checks"])

    def test_alpha_pass_consistency_rates(self):
        from sibyl.research.rsi_experiment.a7_criteria import alpha_pass_consistency
        from sibyl.research.rsi_experiment.a7_replicates import run_a7_replicates

        geom = _geom()
        batch = _batch_from_geom(geom)
        corpus = _grid_corpus(geom, batch)
        family = run_a7_replicates(
            corpus.rows,
            geom=geom,
            base_batch=batch,
            n_replicates=6,
            k_pairs=2,
            h_blocks=2,
            slots_per_block=4,
            base_seed=31,
            bar_m_bits=-5.0,
        )
        apc = alpha_pass_consistency(corpus, -5.0, family, _constants())
        assert apc["alpha_pass"] == 0.10
        for stream in ("f", "a_own", "a_null"):
            assert apc["corpus"][stream]["rate"] > 0
        assert apc["replicates"]["passes"] > 0
        assert 0.0 < apc["replicates"]["rate"] <= 1.0
        assert apc["replicates"]["rate_upper_bound_rule_of_three"] is None

    def test_stability_failure_is_terminal_not_extendable(self, monkeypatch):
        import itertools

        import sibyl.research.rsi_experiment.a7_criteria as mod
        from sibyl.research.rsi_experiment.derivation import TERMINAL_UNSTABLE

        counter = itertools.count()
        monkeypatch.setattr(mod, "_crit1_threshold", lambda counts, config: next(counter))
        result = self._sealed_run()
        assert result["verdict"] == "terminal"
        assert result["finding"] == TERMINAL_UNSTABLE

    def test_unfailable_crit1_raises_structural(self, monkeypatch):
        import sibyl.research.rsi_experiment.a7_criteria as mod

        # LOGO folds agree (stability passes) at the attainable max → the
        # sealed threshold equals slots_per_block → unfailable → raise
        monkeypatch.setattr(mod, "_crit1_threshold", lambda counts, config: 4)
        with pytest.raises(RuntimeError, match="UNFAILABLE"):
            self._sealed_run()

    def test_zero_pass_seals_with_structural_note(self):
        result = self._sealed_run(bar=100.0)
        assert result["verdict"] == "sealed"
        # the honest wording: corpus is ALSO zero-pass here (bar above all)
        assert "ZERO replicate passes AND zero f-stream" in (result["structural_note"] or "")
        assert result["sealed_criteria"]["crit1_threshold"] == 0
        assert result["certificate"]["inert"] is True

    def test_sealed_payload_carries_family_config_and_reference_digest(self):
        result = self._sealed_run(bar=100.0)
        fc = result["family_config"]
        assert fc["crit1_max_over"] == "both_arms"
        assert fc["k_pairs"] == 2 and fc["n_replicates"] == 6
        assert len(fc["crit3_reference_sha256"]) == 64
        assert result["a5_gates_verdict"] is False
        assert "alpha_pass_consistency" in result

    def test_family_zero_with_viable_corpus_raises_exchangeability(self, monkeypatch):
        import sibyl.research.rsi_experiment.a7_criteria as mod
        from sibyl.research.rsi_experiment.llm_nulls import LlmNullReplicates

        # a corpus that HAS f-stream passes under the bar, but a family that
        # reproduces zero — replay/scoring drift, machinery not data
        fake = LlmNullReplicates()
        fake.n_replicates = 6
        fake.replicate_pass_counts = [0] * 6
        fake.gated_per_replicate = [10] * 6
        monkeypatch.setattr(mod, "run_a7_replicates", lambda *a, **k: fake)
        with pytest.raises(RuntimeError, match="exchangeability broken"):
            self._sealed_run(bar=-5.0)  # corpus scores exceed -5 → bar-viable

    def test_empty_fold_pool_is_terminal_not_a_raise(self):
        from sibyl.research.rsi_experiment.a7_criteria import make_a7_criteria_hook

        geom = _geom()
        batch = _batch_from_geom(geom)
        corpus = _grid_corpus(geom, batch)
        # void every round-1 unit: one ERROR row per replay-stream trajectory
        for stream in ("f", "a_own"):
            for cidx in (0, 1):
                for r in corpus.rows:
                    if (r["stream"], r["round"], r["collection_index"]) == (stream, 1, cidx):
                        r["status"], r["params"] = "error", None
                        break
        hook = make_a7_criteria_hook(batch=batch, geom=geom, base_seed=31, constants=_constants())
        result = hook(corpus, _cert(100.0))
        assert result["verdict"] == "terminal"
        assert result["checks"][0]["name"] == "fold_pools"

    def test_obf_final_alpha_is_seed_invariant_constant(self):
        # round 20 (GLM): the A5 promotion alpha rides ExperimentConfig's
        # A2-frozen default — pin the VALUE and its master_seed-invariance
        from sibyl.research.rsi_experiment.state import ExperimentConfig

        a = ExperimentConfig(k_pairs=1, h_blocks=1, slots_per_block=1, master_seed=1)
        b = ExperimentConfig(k_pairs=1, h_blocks=1, slots_per_block=1, master_seed=999999)
        assert a.obf_final_alpha == 0.0240
        assert b.obf_final_alpha == 0.0240
