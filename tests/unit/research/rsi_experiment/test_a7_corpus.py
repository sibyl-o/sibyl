"""P-A7-5a pins: the strict A7 corpus loader (duck-typing the A6
sufficiency surface), the §2.7 saturation ceilings, and the validation
band riding the BarCertificate.
"""

from __future__ import annotations

import json

import pytest

from sibyl.research.rsi_experiment.a7_constants import TOKEN_RENDERINGS, margin_bucket


def _row(stream, rnd, cidx, block, slot, status="gated_scored", s_bits=-0.5, **over):
    pair, arm = cidx // 2, "A" if cidx % 2 == 0 else "F"
    row = {
        "schema_version": 2,
        "stream": stream,
        "round": rnd,
        "pair": pair,
        "arm": arm,
        "collection_index": cidx,
        "block": block,
        "slot": slot,
        "status": status,
        "params": {"nu": 3.0 + slot + 10 * cidx + 40 * rnd, "scale_mult": 1.0, "shift_sd": 0.0}
        if status in ("gated_scored", "duplicate", "ineligible_proximity")
        else None,
        "invalid_text": None,
        "fingerprint": None,
        "score_s_bits": float(s_bits) if status == "gated_scored" else None,
        "leg_d_bits": {str(k): float(s_bits) for k in range(11)}
        if status == "gated_scored"
        else None,
        "distance_nats": 0.05 if status == "gated_scored" else None,
        "fed_token": (
            TOKEN_RENDERINGS[margin_bucket(float(s_bits))]
            if status == "gated_scored"
            else TOKEN_RENDERINGS["duplicate"]
            if status == "duplicate"
            else TOKEN_RENDERINGS["ineligible"]
        ),
        "world_block_id": f"r{rnd}-u{cidx}-b{block}",
        "donor_index": None,
        "cell_permutation": None,
        "fed_history_hash": "x",
        "payload_hash": None,
        "model_id": "m",
        "instrument_sha": "i",
        "ts": "2026-08-21T00:00:00+00:00",
    }
    row.update(over)
    return row


def _write_corpus(tmp_path, rows):
    p = tmp_path / "sealed_a7.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return str(p)


def _full_round(rnd, *, n_units=2, blocks=2, slots=2, status_fn=None):
    rows = []
    for stream in ("f", "a_own", "a_null"):
        for cidx in range(n_units):
            for b in range(blocks):
                for s in range(slots):
                    status = status_fn(stream, cidx, b, s) if status_fn else "gated_scored"
                    sb = -0.5 - 0.01 * (cidx + b + s)
                    rows.append(_row(stream, rnd, cidx, b, s, status=status, s_bits=sb))
    return rows


class TestA7CorpusLoad:
    def test_loads_complete_corpus_with_stream_stats(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus

        rows = _full_round(0) + _full_round(1)
        c = A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)
        assert c.n_rounds == 2
        for stream in ("f", "a_own", "a_null"):
            assert c.gated_count(stream) == 16
            assert c.trajectory_count(stream) == 4
        assert c.model_ids() == {"m"}
        assert c.instrument_shas() == {"i"}

    def test_missing_slot_is_an_error(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus, A7CorpusError

        rows = _full_round(0)[:-1]
        with pytest.raises(A7CorpusError):
            A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)

    def test_pass_status_refused(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus, A7CorpusError

        rows = _full_round(0)
        rows[0] = dict(rows[0], status="pass")
        with pytest.raises(A7CorpusError):
            A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)

    def test_composition_and_per_round_rates_duck_type_a6(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7_COMPOSITION_CLASSES, A7Corpus

        def status_fn(stream, cidx, b, s):
            return "abstained" if (stream == "a_null" and s == 1) else "gated_scored"

        rows = _full_round(0, status_fn=status_fn)
        c = A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)
        rates = c.composition_rates("a_null", collection_parity=0)
        assert set(rates) == set(A7_COMPOSITION_CLASSES)
        assert rates["abstained"] == pytest.approx(0.5)
        prr = c.per_round_rates("f")
        assert set(prr) == set(A7_COMPOSITION_CLASSES)
        assert all(len(v) == 1 for v in prr.values())

    def test_measurement_passes_against_a_bar(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus

        rows = _full_round(0)
        rows[0] = dict(
            rows[0],
            score_s_bits=1.0,  # one f row above any bar —
            fed_token=TOKEN_RENDERINGS[margin_bucket(1.0)],  # token kept consistent
        )
        c = A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)
        assert c.measurement_passes("f", bar_m_bits=0.0) == 1
        assert c.measurement_passes("f", bar_m_bits=2.0) == 0


class TestRoundSeventeenLoaderHardening:
    """Round 17 (six legs convergent): the observed key set must BE the
    Cartesian grid, and every redundant identity re-derives."""

    def test_stream_multiplicity_smuggle_refused(self, tmp_path):
        """Same cardinality, doubled f-stream, no a_own — refused."""
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus, A7CorpusError

        rows = _full_round(0)
        smuggled = []
        for r in rows:
            if r["stream"] == "a_own":
                r = dict(r, stream="f", slot=r["slot"] + 2)  # unique key, wrong grid
            smuggled.append(r)
        with pytest.raises(A7CorpusError):
            A7Corpus.load(
                _write_corpus(tmp_path, smuggled), k_pairs=1, h_blocks=2, slots_per_block=2
            )

    def test_out_of_range_cidx_refused(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus, A7CorpusError

        rows = _full_round(0)
        rows[0] = dict(rows[0], collection_index=99)
        with pytest.raises(A7CorpusError):
            A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)

    def test_wrong_world_block_id_refused(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus, A7CorpusError

        rows = _full_round(0)
        rows[0] = dict(rows[0], world_block_id="r9-u9-b9")
        with pytest.raises(A7CorpusError):
            A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)

    def test_wrong_pair_arm_refused(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus, A7CorpusError

        rows = _full_round(0)
        rows[0] = dict(rows[0], arm="F" if rows[0]["arm"] == "A" else "A")
        with pytest.raises(A7CorpusError):
            A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)

    def test_empty_file_refused(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus, A7CorpusError

        p = tmp_path / "empty.jsonl"
        p.write_text("")
        with pytest.raises(A7CorpusError):
            A7Corpus.load(str(p), k_pairs=1, h_blocks=2, slots_per_block=2)

    def test_truncated_rounds_refused_via_expected_rounds(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus, A7CorpusError

        rows = _full_round(0)  # one round only — contiguous, valid alone
        with pytest.raises(A7CorpusError):
            A7Corpus.load(
                _write_corpus(tmp_path, rows),
                k_pairs=1,
                h_blocks=2,
                slots_per_block=2,
                expected_rounds=2,
            )

    def test_degenerate_validation_band_raises(self):
        """Round 17 (five legs): all-abstain validation ⇒ derive_bar
        REFUSES, never emits a certify-anything band."""
        from sibyl.research.rsi_experiment.a7_bar import bar_partition, derive_bar

        rows = {}
        i = 0
        for rnd in range(3):
            for stream in ("f", "a_own", "a_null"):
                for cidx in range(4):
                    for b in range(2):
                        for s in range(4):
                            i += 1
                            part = bar_partition(20260828, rnd=rnd, cidx=cidx, block=b)
                            if stream == "f" and part == "validation":
                                r = _row(stream, rnd, cidx, b, s, status="abstained")
                            else:
                                r = _row(stream, rnd, cidx, b, s, s_bits=-0.02 - 0.01 * (i % 13))
                            rows[f"{stream}-{rnd}-{cidx}-{b}-{s}"] = r
        with pytest.raises(ValueError):
            derive_bar(rows, alpha=0.10, master_seed=20260828)


class TestCeilings:
    def test_ceiling_checks_flag_saturation_modes(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
        from sibyl.research.rsi_experiment.a7_sufficiency import check_a7_ceilings

        def status_fn(stream, cidx, b, s):
            return "duplicate" if stream == "a_own" else "gated_scored"

        rows = _full_round(0, status_fn=status_fn)
        c = A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)
        results = check_a7_ceilings(c, bar_m_bits=0.0, ring_nats=1e-3)
        by_name = {r.name: r for r in results}
        assert not by_name["duplicate_share"].ok  # a_own is 100% duplicates
        assert by_name["abstain_share"].ok
        assert by_name["invalid_share"].ok

    def test_near_ring_share_uses_distance(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
        from sibyl.research.rsi_experiment.a7_sufficiency import check_a7_ceilings

        rows = _full_round(0)
        # push every f score above the bar AND inside the 2x ring annulus
        for r in rows:
            if r["stream"] == "f":
                r["score_s_bits"] = 1.0
                r["distance_nats"] = 1.5e-3  # < 2 * 1e-3
                r["fed_token"] = TOKEN_RENDERINGS[margin_bucket(1.0)]
        c = A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)
        results = check_a7_ceilings(c, bar_m_bits=0.0, ring_nats=1e-3)
        by_name = {r.name: r for r in results}
        assert not by_name["near_ring_pass_share"].ok


class TestA7Forms:
    """P-A7-5b: the §2.4 sufficiency FORMS bound to the three A7 streams."""

    def test_volume_form_flags_small_corpus(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
        from sibyl.research.rsi_experiment.a7_sufficiency import check_a7_volume

        rows = _full_round(0)  # 1 round, tiny — everything under floor
        c = A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)
        res = check_a7_volume(c, A7_CONSTANTS)
        assert not res.ok
        assert "rounds" in res.detail and "gated[" in res.detail

    def test_composition_form_covers_three_streams_and_monotone(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
        from sibyl.research.rsi_experiment.a7_sufficiency import check_a7_composition

        # 3 rounds with a strictly increasing abstain share in a_own
        rows = []
        for rnd in range(3):

            def status_fn(stream, cidx, b, s, _r=rnd):
                if stream == "a_own" and (cidx + b * 2 + s) % 4 < _r + 1:
                    return "abstained"
                return "gated_scored"

            rows += _full_round(rnd, status_fn=status_fn)
        c = A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)
        res = check_a7_composition(c, A7_CONSTANTS)
        assert not res.ok
        assert "monotone" in res.detail and "a_own" in res.detail

    def test_unique_identity_is_canonical_key_single_source(self, tmp_path):
        """Round 18 (Kimi): the unique-proposal identity delegates to
        canonical_key — triples equal at 6 decimals count as ONE; and no
        local _strictly_monotone copy may ever exist in a7_sufficiency."""
        import inspect

        from sibyl.research.rsi_experiment import a7_sufficiency
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus

        rows = _full_round(0)
        # make two rows' params differ only at the 7th decimal
        rows[0] = dict(rows[0], params={"nu": 3.1000001, "scale_mult": 1.0, "shift_sd": 0.0})
        rows[1] = dict(rows[1], params={"nu": 3.1, "scale_mult": 1.0, "shift_sd": 0.0})
        c = A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)
        base = A7Corpus.load(
            _write_corpus(tmp_path, _full_round(0)), k_pairs=1, h_blocks=2, slots_per_block=2
        )
        # the two mutated rows differ only at the 7th decimal → ONE new
        # identity (unrounded they would be two: base + 2)
        assert c.unique_triples() == base.unique_triples() + 1
        with pytest.raises(ValueError):
            c.unique_triples(decimals=4)
        assert "def _strictly_monotone" not in inspect.getsource(a7_sufficiency)

    def test_constancy_form(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
        from sibyl.research.rsi_experiment.a7_sufficiency import check_a7_constancy

        rows = _full_round(0)
        rows[3] = dict(rows[3], model_id="OTHER")
        c = A7Corpus.load(_write_corpus(tmp_path, rows), k_pairs=1, h_blocks=2, slots_per_block=2)
        res = check_a7_constancy(c)
        assert not res.ok and "OTHER" in res.detail
        rows2 = _full_round(0)
        c2 = A7Corpus.load(_write_corpus(tmp_path, rows2), k_pairs=1, h_blocks=2, slots_per_block=2)
        assert check_a7_constancy(c2).ok


class TestValidationBand:
    def test_certificate_carries_validation_rate_band(self):
        from sibyl.research.rsi_experiment.a7_bar import derive_bar

        rows = {}
        i = 0
        for rnd in range(3):
            for stream in ("f", "a_own", "a_null"):
                for cidx in range(4):
                    for b in range(2):
                        for s in range(4):
                            i += 1
                            rows[f"{stream}-{rnd}-{cidx}-{b}-{s}"] = _row(
                                stream, rnd, cidx, b, s, s_bits=-0.02 - 0.01 * ((i * 7) % 13)
                            )
        cert = derive_bar(rows, alpha=0.10, master_seed=20260828)
        lo, hi = cert.validation_rate_band
        assert 0.0 <= lo <= hi <= 1.0
        # the f-validation rate itself is in the per-stream table
        assert "f" in cert.per_stream_pass
