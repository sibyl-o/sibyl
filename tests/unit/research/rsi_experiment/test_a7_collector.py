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
