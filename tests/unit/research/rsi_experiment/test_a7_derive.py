"""P-A7-5b(2) pins: the derive spine — the frozen order (forms →
extension/terminal → bar → VIABILITY → band → ceilings → criteria hook)
and the verdict taxonomy.
"""

from __future__ import annotations

# self-contained builders (repo convention: tests/ is not a package on CI)
import json as _fixture_json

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
        "params": {"nu": 3.0 + slot, "scale_mult": 1.0, "shift_sd": 0.0}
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
    p.write_text("\n".join(_fixture_json.dumps(r) for r in rows) + "\n")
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


def _big_corpus(tmp_path, *, rounds=3, n_units=16, blocks=2, slots=10, f_val_hot=6):
    """A corpus that clears the volume floors: 16 units × 20 slots × 3
    rounds = 960 slots/stream. Scores spread; a few f-validation rows
    pushed above the eventual bar so viability can clear."""
    from sibyl.research.rsi_experiment.a7_bar import bar_partition

    rows = []
    i = 0
    hot = 0
    for rnd in range(rounds):
        for stream in ("f", "a_own", "a_null"):
            for cidx in range(n_units):
                for b in range(blocks):
                    for s in range(slots):
                        i += 1
                        sb = -0.02 - 0.001 * ((i * 7) % 197) - 0.0001 * (i % 13)
                        part = bar_partition(20260828, rnd=rnd, cidx=cidx, block=b)
                        if stream == "f" and part == "validation":
                            if hot < f_val_hot and s == 0:
                                sb = 0.5
                                hot += 1
                            elif f_val_hot == 0:
                                # cold mode: the validation population is
                                # genuinely degraded far below any train
                                # bar (a homogeneous population would pass
                                # ~alpha by construction — the relative
                                # bar's powerability property)
                                sb = -50.0
                        r = _row(stream, rnd, cidx, b, s, s_bits=sb)
                        r["params"] = {
                            "nu": 2.1 + (i % 470) * 0.1,
                            "scale_mult": 0.5 + (i % 16) * 0.09,
                            "shift_sd": -1.0 + (i % 21) * 0.095,
                        }
                        rows.append(r)
    return _write_corpus(tmp_path, rows), rounds


class TestDeriveSpine:
    def test_small_corpus_extends_below_cap(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_derive import derive_a7

        path = _write_corpus(tmp_path, _full_round(0))
        report = derive_a7(
            path,
            k_pairs=1,
            h_blocks=2,
            slots_per_block=2,
            expected_rounds=1,
            master_seed=20260828,
        )
        assert report.verdict == "extend"
        assert report.extension_reasons  # count floors named

    def test_small_corpus_at_cap_is_terminal_non_powerable(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_derive import derive_a7

        rows = []
        for rnd in range(6):  # at the cap
            rows += _full_round(rnd)
        path = _write_corpus(tmp_path, rows)
        report = derive_a7(
            path,
            k_pairs=1,
            h_blocks=2,
            slots_per_block=2,
            expected_rounds=6,
            master_seed=20260828,
        )
        assert report.verdict == "terminal"
        assert report.terminal_finding == "terminal_non_powerable"

    def test_healthy_corpus_reaches_the_criteria_hook(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_derive import derive_a7

        path, rounds = _big_corpus(tmp_path)
        called = {}

        def criteria_hook(corpus, certificate):
            called["corpus_rounds"] = corpus.n_rounds
            called["bar"] = certificate.bar_m_bits
            return {"verdict": "sealed"}

        report = derive_a7(
            path,
            k_pairs=8,
            h_blocks=2,
            slots_per_block=10,
            expected_rounds=rounds,
            master_seed=20260828,
            criteria_hook=criteria_hook,
        )
        assert report.verdict == "sealed"
        assert called["corpus_rounds"] == rounds
        assert report.certificate is not None
        assert report.criteria == {"verdict": "sealed"}
        # round 19 (OpenAI/DeepSeek/Kimi): the EXACT frozen sequence on
        # the sealed path — a superset cannot detect a reordering
        assert [c.name for c in report.checks] == [
            "volume",
            "composition",
            "instrument_constancy",
            "oos_viability",
            "validation_band",
            "duplicate_share",
            "abstain_share",
            "invalid_share",
            "top_bucket_concentration",
            "near_ring_pass_share",
        ]

    def test_missing_criteria_hook_on_healthy_corpus_is_structural(self, tmp_path):
        """The spine NEVER seals without the criteria binding — a healthy
        corpus with no hook is a structural error, not a silent seal."""
        from sibyl.research.rsi_experiment.a7_derive import A7DeriveStructural, derive_a7

        path, rounds = _big_corpus(tmp_path)
        with pytest.raises(A7DeriveStructural):
            derive_a7(
                path,
                k_pairs=8,
                h_blocks=2,
                slots_per_block=10,
                expected_rounds=rounds,
                master_seed=20260828,
            )

    def test_viability_floor_terminal_when_validation_cold(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_derive import derive_a7

        path, rounds = _big_corpus(tmp_path, f_val_hot=0)  # no hot validation rows
        report = derive_a7(
            path,
            k_pairs=8,
            h_blocks=2,
            slots_per_block=10,
            expected_rounds=rounds,
            master_seed=20260828,
            criteria_hook=lambda c, cert: {"verdict": "sealed"},
        )
        assert report.verdict == "terminal"
        assert "viability" in report.terminal_finding

    def test_failing_criteria_hook_is_terminal_never_sealed(self, tmp_path):
        """Round 19 (Kimi/GLM): the hook contract — a hook that reports
        terminal prevents sealing without touching the spine; never exit-1."""
        from sibyl.research.rsi_experiment.a7_derive import derive_a7

        path, rounds = _big_corpus(tmp_path)
        report = derive_a7(
            path,
            k_pairs=8,
            h_blocks=2,
            slots_per_block=10,
            expected_rounds=rounds,
            master_seed=20260828,
            criteria_hook=lambda c, cert: {"verdict": "terminal", "finding": "crit2_unstable"},
        )
        assert report.verdict == "terminal"
        assert report.terminal_finding == "crit2_unstable"

    def test_malformed_hook_result_is_structural(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_derive import A7DeriveStructural, derive_a7

        path, rounds = _big_corpus(tmp_path)
        with pytest.raises(A7DeriveStructural):
            derive_a7(
                path,
                k_pairs=8,
                h_blocks=2,
                slots_per_block=10,
                expected_rounds=rounds,
                master_seed=20260828,
                criteria_hook=lambda c, cert: {"sealed": True},  # old shape: malformed
            )

    def test_band_breach_extends_below_cap_and_viability_dominates(self, tmp_path, monkeypatch):
        """Round 19 (GLM/Kimi): the band ROUTING branch, tested directly —
        the point bar sits centrally in its own bootstrap distribution by
        construction, so a NATURAL breach corpus is nearly unbuildable; the
        band statistic itself is P-A7-4's tested territory. A crafted
        certificate with a breaching band routes extend below cap; and with
        viability ALSO failing, terminal dominates (the round-19 swap)."""
        import dataclasses

        from sibyl.research.rsi_experiment import a7_derive as mod
        from sibyl.research.rsi_experiment.a7_derive import derive_a7

        path, rounds = _big_corpus(tmp_path)
        real_derive_bar = mod.derive_bar

        def breaching_bar(rows, *, alpha, master_seed):
            cert = real_derive_bar(rows, alpha=alpha, master_seed=master_seed)
            # band far below the true f-validation rate ⇒ breach; bar
            # unchanged ⇒ viability still clears (hot rows above it)
            return dataclasses.replace(cert, validation_rate_band=(0.0, 1e-9))

        monkeypatch.setattr(mod, "derive_bar", breaching_bar)
        report = derive_a7(
            path,
            k_pairs=8,
            h_blocks=2,
            slots_per_block=10,
            expected_rounds=rounds,
            master_seed=20260828,
            criteria_hook=lambda c, cert: {"verdict": "sealed"},
        )
        assert report.verdict == "extend"
        assert report.extension_reasons == ["validation_band_breach"]

        # dominance: band breach AND dead viability ⇒ TERMINAL, never extend
        def breaching_bar_high(rows, *, alpha, master_seed):
            cert = real_derive_bar(rows, alpha=alpha, master_seed=master_seed)
            return dataclasses.replace(
                cert,
                validation_rate_band=(0.0, 1e-9),
                bar_m_bits=1e9,  # nothing passes ⇒ viability 0 < 5
            )

        monkeypatch.setattr(mod, "derive_bar", breaching_bar_high)
        report2 = derive_a7(
            path,
            k_pairs=8,
            h_blocks=2,
            slots_per_block=10,
            expected_rounds=rounds,
            master_seed=20260828,
            criteria_hook=lambda c, cert: {"verdict": "sealed"},
        )
        assert report2.verdict == "terminal"
        assert report2.terminal_finding == "oos_viability_below_floor"
        assert report2.extension_reasons == []
