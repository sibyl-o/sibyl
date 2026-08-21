"""P-A7-3 pins (pure functions): the three-stream schedule, donor-token
permutation for a_null, per-block world seeds shared across streams, and
the A7 row schema constants.
"""

from __future__ import annotations

import pytest


class TestScheduleA7:
    def test_schedule_covers_three_streams_with_donor_causality(self):
        from sibyl.research.rsi_experiment.a7_collector import collection_schedule_a7

        sched = collection_schedule_a7(n_units=4)
        assert len(sched) == 12  # 3 streams × 4 units
        for stream in ("f", "a_own", "a_null"):
            assert [i for s, i in sched if s == stream] == [0, 1, 2, 3]
        # donor causality: a_null_i needs f_{(i+1) % n} complete
        pos = {(s, i): k for k, (s, i) in enumerate(sched)}
        for i in range(4):
            donor = (i + 1) % 4
            assert pos[("f", donor)] < pos[("a_null", i)], f"a_null_{i} before its donor f_{donor}"

    def test_schedule_deterministic_and_rejects_tiny(self):
        from sibyl.research.rsi_experiment.a7_collector import collection_schedule_a7

        assert collection_schedule_a7(n_units=2) == collection_schedule_a7(n_units=2)
        with pytest.raises(ValueError):
            collection_schedule_a7(n_units=1)


class TestDonorTokens:
    def test_donor_token_keys_extracts_own_outcome_keys(self):
        """The donor's per-attempt OWN-outcome token keys, slot order —
        fail-closed on a gated-scored row without its token."""
        from sibyl.research.rsi_experiment.a7_collector import donor_token_keys

        rows = [
            {"status": "gated_scored", "fed_token": "MRG2"},
            {"status": "abstained", "fed_token": "INEL"},
            {"status": "duplicate", "fed_token": "DUPE"},
            {"status": "error", "fed_token": "INEL"},
        ]
        assert donor_token_keys(rows) == ["m2", "ineligible", "duplicate", "ineligible"]

    def test_donor_token_keys_fails_closed_on_missing_token(self):
        from sibyl.research.rsi_experiment.a7_collector import donor_token_keys
        from sibyl.research.rsi_experiment.canary import InstrumentRefusal

        with pytest.raises(InstrumentRefusal):
            donor_token_keys([{"status": "gated_scored", "fed_token": None}])

    def test_anull_token_lists_permute_within_cells_and_attach_positionally(self):
        """a_null: OWN attempt stems + donor-permuted TOKENS positionally;
        overflow beyond donor supply renders 'ineligible' and is counted."""
        from sibyl.research.rsi_experiment.a7_collector import anull_token_lists

        donor = ["m1", "m2", "m3", "duplicate"]  # one block of 4
        perms = [[2, 0, 3, 1]]
        lists, overflow = anull_token_lists(
            donor, perms, h_blocks=1, slots_per_block=4, own_attempt_counts=[0, 1, 2, 3]
        )
        # slot t sees the first t permuted donor tokens (sequential reveal)
        assert lists[0] == []
        assert lists[1] == ["m3"]
        assert lists[2] == ["m3", "m1"]
        assert lists[3] == ["m3", "m1", "duplicate"]
        assert overflow == 0

    def test_anull_overflow_pads_ineligible_and_counts(self):
        from sibyl.research.rsi_experiment.a7_collector import anull_token_lists

        donor = ["m1", "m2"]  # short donor supply
        perms = [[1, 0]]
        lists, overflow = anull_token_lists(
            donor, perms, h_blocks=1, slots_per_block=2, own_attempt_counts=[3, 4]
        )
        # own attempts exceed revealed donor tokens → padded 'ineligible'
        assert lists[0] == ["ineligible", "ineligible", "ineligible"]
        assert lists[1] == ["m2", "ineligible", "ineligible", "ineligible"]
        assert overflow == 6  # pad 3 at slot 0 + pad 3 at slot 1

    def test_anull_rejects_non_permutation(self):
        from sibyl.research.rsi_experiment.a7_collector import anull_token_lists

        with pytest.raises(ValueError):
            anull_token_lists(
                ["m1", "m2"], [[0, 0]], h_blocks=1, slots_per_block=2, own_attempt_counts=[0, 0]
            )


class TestBlockWorlds:
    def test_world_seed_shared_across_streams_distinct_across_blocks(self):
        from sibyl.research.rsi_experiment.a7_collector import world_seed_a7

        s_f = world_seed_a7(20260828, rnd=0, cidx=3, block=1)
        s_own = world_seed_a7(20260828, rnd=0, cidx=3, block=1)
        assert s_f == s_own  # stream-independent by construction (no stream arg)
        assert world_seed_a7(20260828, rnd=0, cidx=3, block=0) != s_f
        assert world_seed_a7(20260828, rnd=0, cidx=2, block=1) != s_f
        assert world_seed_a7(20260828, rnd=1, cidx=3, block=1) != s_f

    def test_world_block_id_is_canonical(self):
        from sibyl.research.rsi_experiment.a7_collector import world_block_id

        assert world_block_id(rnd=2, cidx=7, block=1) == "r2-u7-b1"


class TestA7RowSchema:
    def test_schema_version_and_streams(self):
        from sibyl.research.rsi_experiment.a7_collector import (
            A7_CORPUS_SCHEMA_VERSION,
            A7_STREAMS,
        )
        from sibyl.research.rsi_experiment.corpus import CORPUS_SCHEMA_VERSION

        assert A7_CORPUS_SCHEMA_VERSION == CORPUS_SCHEMA_VERSION + 1
        assert A7_STREAMS == ("f", "a_own", "a_null")


class TestCollectA7Round:
    """Integration: one mini round, 3 streams × 2 units × (2 blocks × 2
    slots). The scripted generator proposes distinct triples per call."""

    @staticmethod
    def _round(tmp_path, script_fn=None):
        import random as _random

        import numpy as np

        from sibyl.research.rsi_experiment.a7_collector import (
            A7CollectionConfig,
            collect_a7_round,
        )
        from sibyl.research.rsi_experiment.generators import Proposal

        _rng = _random.Random(11)

        def _geom_batch(seed):
            # tiny deterministic batch builder standing in for the world
            # machinery: 8 events, 4 brackets
            rng = _random.Random(seed % (2**31))
            ladders, realized, days = [], [], []
            for i in range(8):
                raw = np.array([rng.random() + 0.1 for _ in range(4)])
                ladders.append(raw / raw.sum())
                realized.append(rng.randrange(4))
                days.append(i % 2)
            from sibyl.research.rsi_experiment.gate import EventBatch

            return EventBatch(ladders, realized, days)

        calls = {"n": 0}

        def default_script(stream, cidx, slot_no, feedback):
            calls["n"] += 1
            nu = 3.0 + (calls["n"] % 40) * 0.5
            return {"nu": nu, "scale_mult": 1.0 + (calls["n"] % 3) * 0.1, "shift_sd": 0.0}

        script = script_fn or default_script

        class _Gen:
            taxonomy = "scripted_a7c"

            def __init__(self, stream, cidx, batch_for):
                self.stream, self.cidx, self.batch_for = stream, cidx, batch_for
                self.received: list[list[str]] = []

            def propose(self, seed, feedback):
                self.received.append(list(feedback))
                item = script(self.stream, self.cidx, len(self.received) - 1, feedback)
                if item == "ABSTAIN":
                    return None
                batch = self.batch_for(len(self.received) - 1)
                k = 1 + (hash(str(item)) % 2)
                ladders = [np.roll(lad, k) for lad in batch.ladders]
                return Proposal(ladders, self.taxonomy, params=dict(item))

        gens = {}

        def gen_factory(stream, cidx, batches):
            g = _Gen(stream, cidx, lambda slot_no: batches[slot_no // 2])
            gens[(stream, cidx)] = g
            return g

        cc = A7CollectionConfig(
            master_seed=20260828,
            k_pairs=1,
            h_blocks=2,
            slots_per_block=2,
            model_id="test-model",
            instrument_sha="deadbeef",
            ledger_path=tmp_path / "a7corpus.jsonl",
        )
        rows = collect_a7_round(0, cc, batch_builder=_geom_batch, generator_factory=gen_factory)
        return rows, gens, cc

    def test_round_is_complete_and_streams_share_worlds(self, tmp_path):
        rows, gens, cc = self._round(tmp_path)
        assert len(rows) == 3 * 2 * 4  # streams × units × slots
        by = lambda **kw: [r for r in rows.values() if all(r[k] == v for k, v in kw.items())]  # noqa: E731
        for stream in ("f", "a_own", "a_null"):
            assert len(by(stream=stream)) == 8
        # worlds shared across streams at the same (unit, block)
        f_wid = {(r["collection_index"], r["block"]): r["world_block_id"] for r in by(stream="f")}
        for s in ("a_own", "a_null"):
            for r in by(stream=s):
                assert r["world_block_id"] == f_wid[(r["collection_index"], r["block"])]

    def test_conditions_render_correctly_per_stream(self, tmp_path):
        rows, gens, cc = self._round(tmp_path)
        # f: sentinel tokens only
        for ln in gens[("f", 0)].received[3]:
            assert ln.endswith("NONE")
        # a_own: real own tokens, never sentinel
        own_lines = gens[("a_own", 0)].received[3]
        assert own_lines and not any(ln.endswith("NONE") for ln in own_lines)
        # a_null: tokens attached positionally from the donor — real codes,
        # own stems (own params rendered, donor tokens)
        null_lines = gens[("a_null", 0)].received[3]
        assert null_lines and not any(ln.endswith("NONE") for ln in null_lines)

    def test_rows_persist_scores_and_a7_schema(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_collector import A7_CORPUS_SCHEMA_VERSION

        rows, gens, cc = self._round(tmp_path)
        scored = [r for r in rows.values() if r["status"] == "gated_scored"]
        assert scored
        for r in scored:
            assert r["schema_version"] == A7_CORPUS_SCHEMA_VERSION
            assert isinstance(r["score_s_bits"], float)
            assert len(r["leg_d_bits"]) == 11
            assert r["fed_token"] in ("MRG1", "MRG2", "MRG3")
            assert r["world_block_id"]
        # PASS never appears as a status; deploy verdict fields absent/None
        assert not [r for r in rows.values() if r["status"] == "pass"]

    def test_resume_never_redraws(self, tmp_path):
        rows1, gens1, cc = self._round(tmp_path)
        n_calls_1 = sum(len(g.received) for g in gens1.values())
        assert n_calls_1 == 24  # every slot drew exactly once live
        # second invocation over the same ledger: everything committed,
        # zero generator calls
        rows2, gens2, _ = self._round(tmp_path)
        n_calls_2 = sum(len(g.received) for g in gens2.values())
        assert len(rows2) == len(rows1)
        assert n_calls_2 == 0
