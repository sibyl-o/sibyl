"""Binding the A7 fed_history auditor, and the record check it does not do.

``a8_gate.structural_audits`` takes a ``chain_audit`` callable and reports
UNVERIFIABLE without one. This module is what supplies it: it rebuilds the
``A7CollectionConfig`` the auditor needs from REGISTERED A7 constants plus the
run's provenance record, so the geometry comes from the signed table rather than
from the data under test.

It also adds the one check the fed_history audit does not perform, discovered by
null-testing rather than by reading: see :func:`permutation_record_audit`.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from sibyl.research.rsi_experiment.a7_collector import (
    A7CollectionConfig,
    A7CorpusLedger,
    audit_a7_fed_history,
)
from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
from sibyl.research.rsi_experiment.a8_gate import GateResult, Row
from sibyl.research.rsi_experiment.collector import collection_seed


class ChainBindingError(RuntimeError):
    """The auditor could not be BOUND — distinct from the chain being bad.

    Kept separate so a caller can report UNVERIFIABLE (we could not look) rather
    than DEFECT (we looked and it is wrong). Collapsing them is the inversion
    the integrity runner exists to avoid.
    """


def collection_config(corpus: Path, provenance: Mapping[str, Any]) -> A7CollectionConfig:
    """Rebuild the collection config from the REGISTERED table + provenance.

    Every geometry field comes from ``A7_CONSTANTS`` — the signed A7 table the
    collection driver itself asserts against before making a single call
    (``rsi_a7_collect.py``: ``CANARY_K != A7_CONSTANTS["canary_k"] → FATAL``).
    None is derived from the corpus, which would be circular: using the data to
    configure the audit of that data.

    ``k_pairs``/``h_blocks`` are registered as ``canary_k``/``canary_h``. An
    earlier note in #2041 claimed they were unregistered; that was a search for
    the wrong key names, and the claim is withdrawn.
    """
    try:
        return A7CollectionConfig(
            master_seed=int(A7_CONSTANTS["master_seed"]),
            k_pairs=int(A7_CONSTANTS["canary_k"]),
            h_blocks=int(A7_CONSTANTS["canary_h"]),
            slots_per_block=int(A7_CONSTANTS["block_slots"]),
            model_id=str(provenance["model"]),
            instrument_sha=str(provenance["instrument_git_sha"])[:16],
            ledger_path=corpus,
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ChainBindingError(f"cannot rebuild the collection config: {exc}") from exc


def load_provenance(corpus: Path) -> Mapping[str, Any]:
    """The run's identity record, from the sibling ``collection_provenance.json``."""
    p = corpus.parent / "collection_provenance.json"
    if not p.is_file():
        raise ChainBindingError(f"no collection_provenance.json beside {corpus.name}")
    try:
        identity = json.loads(p.read_text())[0]["identity"]
    except (OSError, json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise ChainBindingError(f"provenance unreadable: {exc}") from exc
    if not isinstance(identity, dict):
        raise ChainBindingError(f"provenance identity is {type(identity).__name__}, not a mapping")
    return identity


def chain_auditor(corpus: Path) -> Callable[[Sequence[Row]], None]:
    """A callable for ``structural_audits(chain_audit=...)``.

    Raises :class:`ChainBindingError` if it cannot be built. The returned
    callable re-runs the seal-time audit over every round and raises on the
    first refusal, which is what the caller renders as a DEFECT.

    Note the auditor wants the ledger's KEYED dict, not the row list the rest of
    ``structural_audits`` uses, and it wants the A7 loader specifically: the A7
    corpus is ``schema_version 2`` and the A6-era ``CorpusLedger`` drops every
    such row SILENTLY, returning an empty mapping. That failure is invisible —
    an empty corpus audits clean — so the loader choice is load-bearing.
    """
    prov = load_provenance(corpus)
    cc = collection_config(corpus, prov)
    keyed = A7CorpusLedger(corpus).load()
    if not keyed:
        raise ChainBindingError(
            f"the A7 ledger loaded 0 rows from {corpus.name}; refusing to report a "
            "clean chain about an empty corpus"
        )

    def _audit(_rows: Sequence[Row]) -> None:
        for rnd in sorted({int(r["round"]) for r in keyed.values()}):
            audit_a7_fed_history(keyed, cc, rnd)

    return _audit


def permutation_record_audit(rows: Sequence[Row], corpus: Path) -> GateResult:
    """Does the RECORDED ``cell_permutation`` match the seed-derived one?

    Nothing else checks this, and the gap is not obvious. ``audit_a7_fed_history``
    RECOMPUTES the permutations from the seed and compares the resulting
    rendering to ``fed_history_hash``; it never reads the recorded
    ``cell_permutation`` field. ``structural_audits``'
    ``permutation_completeness`` reads the field but only asks whether it is *a*
    complete permutation, not whether it is *the* one used.

    So the recorded permutation could be replaced wholesale and both checks
    stay green. Measured, not argued: reversing every a_null ``cell_permutation``
    in round 0 of the sealed corpus leaves the fed_history audit VERIFIED, and a
    reversed permutation is still complete. The same held for a shifted
    ``donor_index``.

    That is a RECORD integrity gap rather than a conduct one — the hash still
    proves the right history was fed — but a record nothing verifies is exactly
    the class this whole issue is about.
    """
    prov = load_provenance(corpus)
    cc = collection_config(corpus, prov)

    derived: dict[tuple[int, int, int], list[int]] = {}
    n_units = cc.k_pairs * 2
    for rnd in sorted({int(r["round"]) for r in rows}):
        for cidx in range(n_units):
            for b in range(cc.h_blocks):
                prng = random.Random(collection_seed(cc.master_seed, "a7-perm", rnd, cidx, b))
                perm = list(range(cc.slots_per_block))
                prng.shuffle(perm)
                derived[(rnd, cidx, b)] = perm

    mismatched: list[str] = []
    checked = 0
    for r in rows:
        if r["stream"] != "a_null" or not r.get("cell_permutation"):
            continue
        key = (int(r["round"]), int(r["collection_index"]), int(r["block"]))
        want = derived.get(key)
        if want is None:
            continue
        checked += 1
        if list(r["cell_permutation"]) != want:
            mismatched.append(f"{r['world_block_id']}:b{r['block']}")

    if not checked:
        return GateResult(
            "permutation_record",
            False,
            "no a_null permutation records to check",
            {"unverifiable": 1.0, "checked": 0.0},
        )
    uniq = sorted(set(mismatched))
    return GateResult(
        "permutation_record",
        not uniq,
        f"recorded permutation differs from the seed-derived one: {uniq[:5]}"
        if uniq
        else f"all {checked} recorded a_null permutations match the seed",
        {"checked": float(checked), "mismatched": float(len(uniq))},
    )
