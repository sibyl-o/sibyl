"""P-A7-1 pins: the A7 constants table, the measurement-lane score S, the
proximity ring, the margin buckets, and the byte-untouched deploy gate.

Amendment authority: docs/preregistration/
DRAFT-2026-08-21-instrument-lane-amendment-a7.md (IN FORCE, signed
2026-08-21 12:12 EDT). The deploy-lane ``FrozenGate.evaluate`` must remain
verbatim; the score path is a NEW method beside it.
"""

from __future__ import annotations

import hashlib
import inspect
import math
import random

import numpy as np
import pytest

from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate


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


class TestA7Constants:
    def test_table_pins_signed_surface(self):
        from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS

        assert A7_CONSTANTS["alpha_pass"] == 0.10
        assert A7_CONSTANTS["proximity_min_nats"] == 1e-3
        assert A7_CONSTANTS["bucket_edge_m3_bits"] == -0.01
        assert A7_CONSTANTS["bucket_edge_m2_bits"] == -0.1
        assert A7_CONSTANTS["block_slots"] == 20
        assert A7_CONSTANTS["master_seed"] == 20260828
        assert A7_CONSTANTS["min_ref_gated"] == 300
        assert A7_CONSTANTS["min_bar_training_blocks"] == 40
        assert A7_CONSTANTS["min_validation_blocks_per_stream"] == 20
        assert A7_CONSTANTS["partition_train_to_validation"] == (2, 1)
        assert A7_CONSTANTS["near_ring_pass_ceiling"] == 0.50
        assert A7_CONSTANTS["a5_ceiling_k"] == 4
        assert A7_CONSTANTS["a5_n_band"] == (190, 200)

    def test_table_is_immutable(self):
        from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS

        with pytest.raises(TypeError):
            A7_CONSTANTS["alpha_pass"] = 0.5  # type: ignore[index]

    def test_sentinel_token_is_fixed_width(self):
        """§2.4 v2.1: every token rendering — the five real tokens AND the
        frozen-arm sentinel — must occupy identical byte width, or the
        envelope itself is an arm-identifying side channel."""
        from sibyl.research.rsi_experiment.a7_constants import (
            FEED_TOKEN_WIDTH,
            SENTINEL_TOKEN,
            TOKEN_RENDERINGS,
        )

        assert len(SENTINEL_TOKEN) == FEED_TOKEN_WIDTH
        assert set(TOKEN_RENDERINGS) == {"m1", "m2", "m3", "duplicate", "ineligible"}
        for rendered in TOKEN_RENDERINGS.values():
            assert len(rendered) == FEED_TOKEN_WIDTH


class TestScore:
    def test_score_matches_hand_arithmetic_and_min(self):
        """S = min-leg mean signed log-score delta in bits, over the same
        eleven legs; recomputed here leg-by-leg from the gate's own
        published baselines."""
        from sibyl.research.rsi_experiment.gate import _realized_cell

        batch = _make_batch()
        gate = FrozenGate(batch)
        chal = [np.roll(lad, 1) for lad in batch.ladders]  # distinct, ugly
        sv = gate.score(chal)
        q = np.array([_realized_cell(chal[i], batch.realized[i]) for i in range(batch.n)])
        assert set(sv.leg_d_bits) == set(gate._base) | {"tau*", "tau*_day"}
        for name, p_leg in gate._base.items():
            expected = float(np.mean(np.log(q) - np.log(p_leg)) / math.log(2.0))
            assert sv.leg_d_bits[name] == pytest.approx(expected, abs=1e-12)
        assert sv.score_s_bits == pytest.approx(min(sv.leg_d_bits.values()), abs=0)
        assert sv.score_s_bits < 0  # an ugly challenger scores negative

    def test_near_incumbent_trips_proximity_ring_not_identity(self):
        """Inside 1e-3 nats mean |Δlog| but outside the 1e-9 identity
        tolerance ⇒ INELIGIBLE_PROXIMITY, and no score is emitted."""
        from sibyl.research.rsi_experiment.state import SlotStatus

        batch = _make_batch()
        gate = FrozenGate(batch)
        chal = [lad * np.exp(1e-5) / np.sum(lad * np.exp(1e-5)) for lad in batch.ladders]
        sv = gate.score(chal)
        assert sv.status is SlotStatus.INELIGIBLE_PROXIMITY
        assert sv.score_s_bits is None

    def test_far_challenger_is_scored_not_ring_tripped(self):
        from sibyl.research.rsi_experiment.state import SlotStatus

        batch = _make_batch()
        gate = FrozenGate(batch)
        chal = [np.roll(lad, 2) for lad in batch.ladders]
        sv = gate.score(chal)
        assert sv.status is SlotStatus.GATED_SCORED
        assert sv.distance_nats > 1e-3

    def test_score_is_deterministic(self):
        batch = _make_batch()
        gate = FrozenGate(batch)
        chal = [np.roll(lad, 1) for lad in batch.ladders]
        assert gate.score(chal).score_s_bits == gate.score(chal).score_s_bits


class TestMarginBuckets:
    def test_bucket_edges_pinned_including_boundaries(self):
        from sibyl.research.rsi_experiment.a7_constants import margin_bucket

        assert margin_bucket(0.02) == "m3"
        assert margin_bucket(-0.01) == "m3"  # S >= -0.01 is m3, boundary in
        assert margin_bucket(-0.010000001) == "m2"
        assert margin_bucket(-0.1) == "m2"  # -0.1 <= S < -0.01, boundary in
        assert margin_bucket(-0.100000001) == "m1"
        assert margin_bucket(-5.0) == "m1"

    def test_bucket_rejects_non_finite(self):
        from sibyl.research.rsi_experiment.a7_constants import margin_bucket

        with pytest.raises(ValueError):
            margin_bucket(float("nan"))


class TestDeployLaneUntouched:
    def test_evaluate_source_is_byte_identical_to_a6(self):
        """The deploy-lane gate is retained VERBATIM (§2.1): pin the exact
        source of evaluate/_i_stat/_tau_star so a measurement-lane edit can
        never silently drift the promotion bar."""
        from sibyl.research.rsi_experiment import gate as gate_mod

        src = "".join(
            inspect.getsource(f)
            for f in (
                gate_mod._i_stat,
                gate_mod.FrozenGate._tau_star,
                gate_mod.FrozenGate.evaluate,
            )
        )
        digest = hashlib.sha256(src.encode()).hexdigest()
        assert digest == "c4786fde504f2a4aa52f9074fb20ac08f885e754f3102512d9ba879c64ff1398"
