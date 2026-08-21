"""P-A7-4 pins: the immutable bar partition, the exact quantile estimator,
the trajectory-grain block bootstrap, per-stream pass table, extension
triggers (count/composition floors ONLY), and TERMINAL_NON_POWERABLE.
"""

from __future__ import annotations

import pytest


def _scored_row(stream, rnd, cidx, block, slot, s_bits, master=20260828):
    from sibyl.research.rsi_experiment.a7_constants import TOKEN_RENDERINGS, margin_bucket

    return {
        "schema_version": 2,
        "stream": stream,
        "round": rnd,
        "pair": cidx // 2,
        "arm": "A" if cidx % 2 == 0 else "F",
        "collection_index": cidx,
        "block": block,
        "slot": slot,
        "status": "gated_scored",
        "params": {"nu": 3.0 + slot, "scale_mult": 1.0, "shift_sd": 0.0},
        "score_s_bits": float(s_bits),
        "leg_d_bits": {str(k): float(s_bits) for k in range(11)},
        "distance_nats": 0.01,
        "fed_token": TOKEN_RENDERINGS[margin_bucket(float(s_bits))],
        "world_block_id": f"r{rnd}-u{cidx}-b{block}",
    }


class TestPartition:
    def test_partition_is_deterministic_and_immutable(self):
        from sibyl.research.rsi_experiment.a7_bar import bar_partition

        a = bar_partition(20260828, rnd=0, cidx=3, block=1)
        assert a in ("train", "validation")
        assert bar_partition(20260828, rnd=0, cidx=3, block=1) == a

    def test_partition_ratio_is_roughly_two_to_one(self):
        from sibyl.research.rsi_experiment.a7_bar import bar_partition

        cells = [
            bar_partition(20260828, rnd=r, cidx=c, block=b)
            for r in range(6)
            for c in range(16)
            for b in range(2)
        ]
        frac_train = cells.count("train") / len(cells)
        assert 0.55 < frac_train < 0.78  # 2:1 target over 192 cells

    def test_partition_covers_extension_rounds_without_recomputation(self):
        """Rounds beyond the minimum get their assignment from the SAME
        pure function — pre-assigned by construction, no state."""
        from sibyl.research.rsi_experiment.a7_bar import bar_partition

        assert bar_partition(20260828, rnd=5, cidx=0, block=0) in ("train", "validation")


class TestBarEstimator:
    def test_exact_estimator_smallest_value_with_bounded_exceedance(self):
        """bar_M = smallest reference value b with #{S_i > b} <= floor(α·n).
        With S = 1..10 and α=0.2 → allow 2 → b = 8 (exceeded by 9,10)."""
        from sibyl.research.rsi_experiment.a7_bar import bar_quantile

        s = [float(x) for x in range(1, 11)]
        assert bar_quantile(s, alpha=0.2) == 8.0

    def test_ties_counted_by_strict_exceedance(self):
        from sibyl.research.rsi_experiment.a7_bar import bar_quantile

        s = [1.0, 2.0, 2.0, 2.0, 3.0]
        # α=0.2 → allow 1 → smallest b with at most one strict exceeder:
        # b=2.0 (only 3.0 exceeds)
        assert bar_quantile(s, alpha=0.2) == 2.0

    def test_rational_allowance_is_exact_for_below_decimal_alphas(self):
        """Round 16 (Kimi): float(0.15)*200 rounds under 30; the rational
        allowance must still be exactly 30 — pinned via the resulting bar."""
        from sibyl.research.rsi_experiment.a7_bar import bar_quantile

        s = [float(x) for x in range(1, 201)]
        # alpha=0.15, n=200 -> allow exactly 30 -> bar = 170
        assert bar_quantile(s, alpha=0.15) == 170.0

    def test_empty_reference_raises(self):
        from sibyl.research.rsi_experiment.a7_bar import bar_quantile

        with pytest.raises(ValueError):
            bar_quantile([], alpha=0.1)


class TestDeriveBar:
    @staticmethod
    def _rows(n_rounds=3, n_units=4, blocks=2, slots=4):
        """Deterministic S surface: f-stream scores spread by unit/slot."""
        rows = {}
        i = 0
        for rnd in range(n_rounds):
            for stream in ("f", "a_own", "a_null"):
                for cidx in range(n_units):
                    for b in range(blocks):
                        for s in range(slots):
                            i += 1
                            sb = -0.02 - 0.01 * ((i * 7) % 13)
                            r = _scored_row(stream, rnd, cidx, b, s, sb)
                            rows[f"{stream}-r{rnd}-p{cidx // 2}-{r['arm']}-b{b}-s{s}"] = r
        return rows

    def test_certificate_shape_and_reference_scope(self):
        from sibyl.research.rsi_experiment.a7_bar import derive_bar

        rows = self._rows()
        cert = derive_bar(rows, alpha=0.10, master_seed=20260828)
        assert cert.n_ref > 0
        assert cert.n_blocks_ref > 0
        assert isinstance(cert.bar_m_bits, float)
        lo, hi = cert.block_bootstrap_ci
        assert lo <= cert.bar_m_bits <= hi
        # per-stream pass table covers the three streams' VALIDATION cells
        assert set(cert.per_stream_pass) == {"f", "a_own", "a_null"}
        for rate in cert.per_stream_pass.values():
            assert 0.0 <= rate <= 1.0

    def test_reference_uses_only_f_train_cells(self):
        """Poisoning validation or non-f rows with extreme S must not move
        the bar."""
        from sibyl.research.rsi_experiment.a7_bar import bar_partition, derive_bar

        rows = self._rows()
        cert1 = derive_bar(rows, alpha=0.10, master_seed=20260828)
        poisoned = dict(rows)
        j = 0
        for k, r in rows.items():
            in_train = (
                bar_partition(
                    20260828, rnd=r["round"], cidx=r["collection_index"], block=r["block"]
                )
                == "train"
            )
            if r["stream"] != "f" or not in_train:
                j += 1
                poisoned[k] = dict(r, score_s_bits=99.0, fed_token="MRG3")
        assert j > 0
        cert2 = derive_bar(poisoned, alpha=0.10, master_seed=20260828)
        # round 16 (DeepSeek/Kimi/Grok): FULL-certificate invariance — a
        # scoping regression inside the bootstrap would move the CI without
        # moving the point estimate; only per_stream_pass may differ
        assert cert2.bar_m_bits == cert1.bar_m_bits
        assert cert2.n_ref == cert1.n_ref
        assert cert2.n_blocks_ref == cert1.n_blocks_ref
        assert cert2.block_bootstrap_ci == cert1.block_bootstrap_ci
        assert cert2.alpha_pass == cert1.alpha_pass
        assert cert2.per_stream_pass != cert1.per_stream_pass  # poison IS visible there

    def test_bootstrap_is_seeded_deterministic(self):
        from sibyl.research.rsi_experiment.a7_bar import derive_bar

        rows = self._rows()
        c1 = derive_bar(rows, alpha=0.10, master_seed=20260828)
        c2 = derive_bar(rows, alpha=0.10, master_seed=20260828)
        assert c1.block_bootstrap_ci == c2.block_bootstrap_ci


class TestExtensionAndViability:
    def test_extension_triggers_are_count_floors_only(self):
        """The trigger predicate sees COUNTS, never S or pass statistics —
        pinned by the signature itself returning reasons from a closed
        vocabulary."""
        from sibyl.research.rsi_experiment.a7_bar import extension_triggers

        reasons = extension_triggers(
            n_ref=100,
            n_train_blocks=10,
            n_validation_blocks_min_per_stream=5,
            duplicate_share=0.6,
        )
        assert "n_ref_below_floor" in reasons
        assert "train_blocks_below_floor" in reasons
        assert "validation_blocks_below_floor" in reasons
        assert "duplicate_share_above_ceiling" in reasons
        assert (
            extension_triggers(
                n_ref=400,
                n_train_blocks=64,
                n_validation_blocks_min_per_stream=32,
                duplicate_share=0.1,
            )
            == []
        )

    def test_oos_viability_counts_validation_passes_only(self):
        from sibyl.research.rsi_experiment.a7_bar import bar_partition, oos_viability

        rows = TestDeriveBar._rows()
        # push a few f-VALIDATION rows above an easy bar
        n_pushed = 0
        for r in rows.values():
            if r["stream"] != "f":
                continue
            if (
                bar_partition(
                    20260828, rnd=r["round"], cidx=r["collection_index"], block=r["block"]
                )
                == "validation"
            ):
                r["score_s_bits"] = 5.0
                n_pushed += 1
                if n_pushed >= 6:
                    break
        got = oos_viability(rows, bar_m_bits=0.0, master_seed=20260828)
        assert got == n_pushed

    def test_terminal_non_powerable_constant_exists(self):
        from sibyl.research.rsi_experiment.a7_bar import TERMINAL_NON_POWERABLE

        assert TERMINAL_NON_POWERABLE == "terminal_non_powerable"
