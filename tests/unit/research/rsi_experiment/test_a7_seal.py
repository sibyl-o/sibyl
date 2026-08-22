"""P-A7-7a pins: the A7 round-accounting + seal machinery — grid-based
complete-round count, canonical round digest, fed-history audit,
params-replay fidelity oracle, marker-gated seal.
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


_GEOM = _geom()


def _batch_builder(seed):
    """t-shaped incumbent over the shared geometry, seeded — the fidelity
    oracle replays params through the t-family, so the collection
    generator below must build its ladders the same way."""
    from sibyl.research.rsi_experiment.gate import EventBatch
    from sibyl.research.rsi_experiment.generators import _t_family_ladder

    rng = random.Random(seed % (2**31))
    ladders, realized, days = [], [], []
    for i in range(len(_GEOM.mus)):
        lad = _t_family_ladder(_GEOM, i, nu=25.0, scale_mult=1.0, shift=0.0)
        ladders.append(np.asarray(lad))
        realized.append(rng.randrange(len(lad)))
        days.append(i % 2)
    return EventBatch(ladders, realized, days)


def _collect(tmp_path):
    from sibyl.research.rsi_experiment.a7_collector import (
        A7CollectionConfig,
        collect_a7_round,
    )
    from sibyl.research.rsi_experiment.generators import Proposal, _t_family_ladder

    calls = {"n": 0}

    class _Gen:
        taxonomy = "scripted_t"

        def propose(self, seed, feedback):  # noqa: ARG002
            calls["n"] += 1
            i = calls["n"]
            p = {
                "nu": 4.0 + (i % 17) * 0.5,
                "scale_mult": (0.95 + (i % 7) * 0.02) * (1.3 if i % 2 else 1.0),
                "shift_sd": -0.12 + (i % 11) * 0.025,
            }
            ladders = [
                _t_family_ladder(
                    _GEOM,
                    j,
                    nu=p["nu"],
                    scale_mult=p["scale_mult"],
                    shift=p["shift_sd"] * _GEOM.sigmas[j],
                )
                for j in range(len(_GEOM.mus))
            ]
            return Proposal(ladders, self.taxonomy, params=dict(p))

    cc = A7CollectionConfig(
        master_seed=20260828,
        k_pairs=1,
        h_blocks=2,
        slots_per_block=2,
        model_id="test-model",
        instrument_sha="deadbeef",
        ledger_path=tmp_path / "a7corpus.jsonl",
    )
    rows = collect_a7_round(
        0, cc, batch_builder=_batch_builder, generator_factory=lambda s, c, b: _Gen()
    )
    return rows, cc


def _load_script(name):
    import importlib.util
    import pathlib
    import sys as _sys

    script = pathlib.Path(__file__).resolve().parents[4] / "scripts" / name
    spec = importlib.util.spec_from_file_location(name.removesuffix(".py"), script)
    mod = importlib.util.module_from_spec(spec)
    saved = list(_sys.path)
    try:
        spec.loader.exec_module(mod)
    finally:
        _sys.path[:] = saved  # the driver prunes sys.path at import
    return mod


class TestDeriveScriptConstants:
    def test_script_embeds_the_signed_table_verbatim(self):
        from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS

        mod = _load_script("rsi_derive_criteria_a7.py")
        # any mismatch = protocol deviation; the script aborts on it at
        # runtime, this pins it at CI time
        assert dict(mod.SCRIPT_CONSTANTS) == dict(A7_CONSTANTS)
        assert mod.DEFAULT_BASE_SEED == A7_CONSTANTS["master_seed"]


class TestDriverFreezeTables:
    def test_freeze_tables_match_the_tree(self):
        # the CI-time freeze ratchet: once the driver ships, ANY change to a
        # frozen derivation/instrument module reddens CI until the freeze is
        # DELIBERATELY re-recorded in the same PR — exactly the friction a
        # freeze wants
        import hashlib
        import pathlib

        mod = _load_script("rsi_a7_collect.py")
        root = pathlib.Path(__file__).resolve().parents[4]
        for rel, want in {**mod.FROZEN_HASHES, **mod.INSTRUMENT_HASHES}.items():
            got = hashlib.sha256((root / rel).read_bytes()).hexdigest()
            assert got == want, f"freeze drift: {rel}"

    def test_fresh_lineage_refuses_supersession(self):
        mod = _load_script("rsi_a7_collect.py")
        assert mod.SUPERSESSION_RULING_REF == ""
        with pytest.raises(RuntimeError, match="without a freeze-record ruling"):
            mod.supersession_record(["frozen_hashes"])
        # identity-drift classes: collection-key drift refuses, derivation
        # drift supersedes, key-set asymmetry refuses
        base = {"model": "m", "frozen_hashes": {"a": 1}, "driver_sha256": "x"}
        assert mod.evaluate_identity_drift(base, dict(base)) == ("ok", [])
        changed = dict(base, model="other")
        assert mod.evaluate_identity_drift(base, changed)[0] == "refuse"
        drifted = dict(base, driver_sha256="y")
        assert mod.evaluate_identity_drift(base, drifted)[0] == "supersession"
        assert mod.evaluate_identity_drift(base, {"model": "m"})[0] == "refuse"


class TestRoundAccounting:
    def test_complete_count_and_partial(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_collector import (
            complete_a7_round_count,
            has_partial_a7_round,
        )

        rows, cc = _collect(tmp_path)
        assert complete_a7_round_count(rows, cc) == 1
        assert has_partial_a7_round(rows, 1) is False
        # drop one row → round incomplete
        partial = dict(rows)
        partial.pop(next(iter(partial)))
        assert complete_a7_round_count(partial, cc) == 0
        assert has_partial_a7_round(partial, 0) is True

    def test_phantom_row_refuses(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_collector import (
            InstrumentRefusal,
            complete_a7_round_count,
        )

        rows, cc = _collect(tmp_path)
        bad = dict(rows)
        ghost = dict(next(iter(rows.values())))
        ghost["slot"] = 99
        bad["f:r0:p0:A:b0:s99"] = ghost
        with pytest.raises(InstrumentRefusal, match="outside the expected grid"):
            complete_a7_round_count(bad, cc)

    def test_round_digest_content_sensitive_ts_free(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_collector import a7_round_digest

        rows, cc = _collect(tmp_path)
        d1 = a7_round_digest(rows, 0, cc)
        stamped = {k: dict(v) for k, v in rows.items()}
        for v in stamped.values():
            v["ts"] = "2099-01-01T00:00:00+00:00"
        assert a7_round_digest(stamped, 0, cc) == d1  # timestamps are not content
        mutated = {k: dict(v) for k, v in rows.items()}
        next(iter(mutated.values()))["fed_token"] = "MRG3"
        assert a7_round_digest(mutated, 0, cc) != d1


class TestFedHistoryAudit:
    def test_real_round_passes_and_corruption_refuses(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_collector import (
            InstrumentRefusal,
            audit_a7_fed_history,
        )

        rows, cc = _collect(tmp_path)
        audit_a7_fed_history(rows, cc, 0)  # must not raise
        bad = {k: dict(v) for k, v in rows.items()}
        victim = next(k for k, v in bad.items() if v["stream"] == "a_null")
        bad[victim]["fed_history_hash"] = "0" * 32
        with pytest.raises(InstrumentRefusal, match="fed_history"):
            audit_a7_fed_history(bad, cc, 0)


class TestFidelity:
    def test_verify_returns_the_digest_of_the_verified_snapshot(self, tmp_path):
        # round 23 (OpenAI): verification and its marker are inseparable —
        # the caller marks the digest verify itself computed
        from sibyl.research.rsi_experiment.a7_collector import (
            a7_round_digest,
            verify_a7_round_fidelity,
        )

        rows, cc = _collect(tmp_path)
        digest = verify_a7_round_fidelity(0, _GEOM, cc, batch_builder=_batch_builder)
        assert digest == a7_round_digest(rows, 0, cc)

    def test_error_trajectory_prefix_still_replays(self, tmp_path):
        # round 23: an ERROR in block 1 leaves block 0 oracled (prefix
        # replay); an ERROR in block 0 skips the trajectory — neither raises
        from sibyl.research.rsi_experiment.a7_collector import (
            A7CorpusLedger,
            verify_a7_round_fidelity,
        )

        rows, cc = _collect(tmp_path)
        ledger = A7CorpusLedger(cc.ledger_path)
        victim = next(
            v
            for v in rows.values()
            if v["stream"] == "a_own" and v["block"] == 1 and v["slot"] == 1
        )
        forged = dict(victim)
        forged["status"], forged["params"] = "error", None
        forged["score_s_bits"] = None
        forged["leg_d_bits"] = None
        forged["distance_nats"] = None
        forged["fed_token"] = "INEL"
        ledger.append(forged)
        verify_a7_round_fidelity(0, _GEOM, cc, batch_builder=_batch_builder)  # must not raise

    def test_missing_row_refuses_in_audit(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_collector import (
            InstrumentRefusal,
            audit_a7_fed_history,
        )

        rows, cc = _collect(tmp_path)
        partial = dict(rows)
        partial.pop(next(iter(partial)))
        with pytest.raises(InstrumentRefusal, match="missing committed"):
            audit_a7_fed_history(partial, cc, 0)

    def test_real_round_verifies_and_status_corruption_refuses(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_collector import (
            A7CorpusLedger,
            InstrumentRefusal,
            verify_a7_round_fidelity,
        )

        rows, cc = _collect(tmp_path)
        verify_a7_round_fidelity(0, _GEOM, cc, batch_builder=_batch_builder)  # must not raise
        # corrupt one committed row's status in the LEDGER (last-wins append)
        ledger = A7CorpusLedger(cc.ledger_path)
        victim = next(v for v in rows.values() if v["status"] == "gated_scored")
        forged = dict(victim)
        forged["status"] = "duplicate"
        forged["score_s_bits"] = None
        forged["leg_d_bits"] = None
        forged["distance_nats"] = None
        forged["fed_token"] = "DUPE"
        ledger.append(forged)
        with pytest.raises(InstrumentRefusal):
            verify_a7_round_fidelity(0, _GEOM, cc, batch_builder=_batch_builder)


class TestSeal:
    def test_marker_gated_seal_round_trip(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_collector import (
            InstrumentRefusal,
            a7_round_digest,
            seal_a7_corpus,
        )

        rows, cc = _collect(tmp_path)
        seal_path = tmp_path / "sealed.jsonl"
        with pytest.raises(InstrumentRefusal, match="not fidelity-verified"):
            seal_a7_corpus(cc, seal_path, verified={})
        n, sha = seal_a7_corpus(cc, seal_path, verified={0: a7_round_digest(rows, 0, cc)})
        assert n == 1 and len(sha) == 64
        # the sealed snapshot loads through the STRICT A7 loader
        from sibyl.research.rsi_experiment.a7_corpus import A7Corpus

        corpus = A7Corpus.load(
            str(seal_path), k_pairs=1, h_blocks=2, slots_per_block=2, expected_rounds=1
        )
        assert corpus.n_rounds == 1

    def test_stale_marker_refuses(self, tmp_path):
        from sibyl.research.rsi_experiment.a7_collector import (
            InstrumentRefusal,
            seal_a7_corpus,
        )

        _rows, cc = _collect(tmp_path)
        with pytest.raises(InstrumentRefusal, match="content changed"):
            seal_a7_corpus(cc, tmp_path / "s.jsonl", verified={0: "f" * 32})
