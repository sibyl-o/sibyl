"""Binding the A7 fed_history auditor, and the record gap it does not cover.

The sealed corpus is not in the repo, so these tests pin the BINDING logic and
the record audit's discriminating power on synthetic fixtures. The end-to-end
control — that the bound auditor reproduces VERIFIED on the real sealed corpus,
which passed this same audit at collection time — is run against gmk and
recorded in the PR.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
from sibyl.research.rsi_experiment.a8_chain import (
    ChainBindingError,
    chain_auditor,
    collection_config,
    load_provenance,
    permutation_record_audit,
)
from sibyl.research.rsi_experiment.collector import collection_seed

_PROV = {
    "model": "claude-sonnet-5",
    "instrument_git_sha": "bd64ff2564b5d0a121edbe0d783ec8c4c2be49f3",
}


def _write_provenance(d: Path, identity: dict | None = None) -> None:
    (d / "collection_provenance.json").write_text(
        json.dumps([{"at": "2026-08-23T22:09:43Z", "identity": identity or _PROV}])
    )


def _seeded_perm(rnd: int, cidx: int, block: int) -> list[int]:
    prng = random.Random(
        collection_seed(int(A7_CONSTANTS["master_seed"]), "a7-perm", rnd, cidx, block)
    )
    perm = list(range(int(A7_CONSTANTS["block_slots"])))
    prng.shuffle(perm)
    return perm


def _rows(*, tamper: bool = False) -> list[dict]:
    """a_null rows carrying the permutations the seed actually derives."""
    out = []
    for cidx in range(2):
        for block in range(int(A7_CONSTANTS["canary_h"])):
            perm = _seeded_perm(0, cidx, block)
            if tamper:
                perm = list(reversed(perm))
            for slot in range(int(A7_CONSTANTS["block_slots"])):
                out.append(
                    {
                        "world_block_id": f"r0-u{cidx}-b{block}",
                        "stream": "a_null",
                        "round": 0,
                        "collection_index": cidx,
                        "block": block,
                        "slot": slot,
                        "cell_permutation": perm,
                        "status": "gated_scored",
                    }
                )
    return out


# ───────────────────── the config comes from the REGISTRATION ─────────────────


def test_the_geometry_comes_from_the_registered_table_not_the_corpus(tmp_path):
    """Deriving k_pairs/h_blocks from the data would be circular: using the
    corpus to configure the audit of that corpus. They are registered as
    `canary_k`/`canary_h` — an earlier claim in #2041 that they were
    unregistered was a search for the wrong key names."""
    cc = collection_config(tmp_path / "c.jsonl", _PROV)
    assert cc.k_pairs == A7_CONSTANTS["canary_k"]
    assert cc.h_blocks == A7_CONSTANTS["canary_h"]
    assert cc.slots_per_block == A7_CONSTANTS["block_slots"]
    assert cc.master_seed == A7_CONSTANTS["master_seed"]


def test_missing_provenance_is_a_BINDING_error_not_a_clean_chain(tmp_path):
    """ "We could not look" must never be reachable as "we looked and it is
    clean" — the inversion the integrity runner exists to avoid."""
    with pytest.raises(ChainBindingError, match="no collection_provenance"):
        load_provenance(tmp_path / "c.jsonl")


def test_an_empty_ledger_REFUSES_rather_than_auditing_nothing(tmp_path):
    """The A7 corpus is `schema_version 2` and the A6-era `CorpusLedger` drops
    every such row SILENTLY, returning {}. An empty corpus audits clean, so that
    failure is invisible — which is why the binding refuses on zero rows rather
    than reporting a verified chain about nothing."""
    corpus = tmp_path / "c.jsonl"
    corpus.write_text("")
    _write_provenance(tmp_path)
    with pytest.raises(ChainBindingError, match="0 rows"):
        chain_auditor(corpus)


# ───────────── the record gap the fed_history audit does not cover ────────────


def test_a_correct_permutation_record_passes(tmp_path):
    """The control. A checker that can only ever fail is not a checker."""
    _write_provenance(tmp_path)
    r = permutation_record_audit(_rows(), tmp_path / "c.jsonl")
    assert r.ok, r.detail
    assert r.measured["checked"] > 0


def test_a_TAMPERED_permutation_record_is_caught(tmp_path):
    """The gap this audit exists for.

    `audit_a7_fed_history` RECOMPUTES the permutations from the seed and never
    reads the recorded `cell_permutation`; `permutation_completeness` reads it
    but only asks whether it is *a* complete permutation. So a reversed
    permutation is still complete, and still hashes correctly — both existing
    checks stay green. Measured on the real sealed corpus: reversing every
    a_null permutation in round 0 left the fed_history audit VERIFIED.
    """
    _write_provenance(tmp_path)
    r = permutation_record_audit(_rows(tamper=True), tmp_path / "c.jsonl")
    assert not r.ok
    assert "differs from the seed-derived one" in r.detail
    assert r.measured["mismatched"] > 0


def test_no_records_to_check_is_UNVERIFIABLE_not_sound(tmp_path):
    """Nothing to check is not the same as everything checked out."""
    _write_provenance(tmp_path)
    r = permutation_record_audit([], tmp_path / "c.jsonl")
    assert not r.ok
    assert r.measured.get("unverifiable")
