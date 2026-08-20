"""A6 C1 calibration-corpus collector (amendment §2.1, plan phase C1).

The last machinery before calibration calls. Everything here CONFORMS to
the frozen surface and cannot alter it: rows are emitted in the frozen
corpus schema (validated by round-tripping through the STRICT
`Corpus.load`), and each completed round is re-verified through the
frozen §2.2 replay-consistency assertion — the frozen pipeline itself
is the fidelity oracle for what collection wrote.

Frozen mechanics implemented here (all pinned by test):

- **Unit map**: per-stream collection index i ∈ [0, 2K) → (pair = i//2,
  arm = "A" if i even else "F").
- **Donor derangement**: σ(i) = (i+1) mod n over the round's unit
  indices — feedback sourcing ONLY.
- **Lagged-alternation schedule**: F₀, F₁, A₀, F₂, A₁, …, F_{n-1},
  A_{n-2}, A_{n-1} — every A-null unit launches strictly after its donor
  completed; both streams span the whole collection window (max lag 2
  units); NO two-phase all-F-then-all-A window.
- **A-null feedback**: the donor's REALIZED fed-class sequence
  (`pass`/`fail`/`ineligible`, exactly what `runner._feed` emits),
  permuted within each (pair × block) cell (fixed points allowed),
  revealed sequentially with slot-aligned history that crosses the
  block boundary — matching the real arm's 24-verdict window.
- **Worlds**: one fresh incumbent draw per ROUND, shared by both streams
  at every index (the real design's shared-worlds property).
- **Seeds**: every stochastic stream derives from ONE master seed via
  BLAKE2b domain separation (§2.8).
- **Ledger**: the run-3 durable discipline verbatim (fsync per row,
  torn-tail self-heal, resume-by-key — a committed slot is NEVER
  re-drawn).
- **Refusal floors**: ERROR slots > 5% globally or per stream refuse the
  collection (`InstrumentRefusal`) — a sick instrument refuses rather
  than minting a corpus.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sibyl.research.rsi_experiment.canary import REFUSAL_ERROR_FRACTION, InstrumentRefusal
from sibyl.research.rsi_experiment.corpus import (
    CORPUS_SCHEMA_VERSION,
    Corpus,
    CorpusError,
    CorpusRow,
)
from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate
from sibyl.research.rsi_experiment.generators import (
    FittedGeometry,
    InvalidArtifact,
    Proposal,
    RsiGenerator,
)
from sibyl.research.rsi_experiment.llm_nulls import (
    ReplayIntegrityError,
    assemble_pair,
    assert_replay_consistency,
)
from sibyl.research.rsi_experiment.runner import _fingerprint, run_block
from sibyl.research.rsi_experiment.state import ExperimentConfig, SlotStatus
from sibyl.research.rsi_experiment.worlds import incumbent_generated

__all__ = [
    "DONOR_SHIFT",
    "CollectionConfig",
    "CorpusLedger",
    "anull_feedback_lists",
    "collect_round",
    "collection_schedule",
    "collection_seed",
    "donor_fed_classes",
    "unit_map",
    "verify_round_fidelity",
]


def collection_seed(master: int, *parts: object) -> int:
    """BLAKE2b domain-separated 64-bit seed (§2.8 seed rule)."""
    payload = "a6-corpus:" + ":".join(str(p) for p in (master, *parts))
    return int.from_bytes(hashlib.blake2b(payload.encode(), digest_size=8).digest(), "big")


def unit_map(cidx: int, *, k_pairs: int) -> tuple[int, str]:
    """Per-stream collection index → (pair, arm position). Frozen."""
    pair, parity = divmod(cidx, 2)
    if pair >= k_pairs:
        raise ValueError(f"collection index {cidx} exceeds {k_pairs} pairs")
    return pair, "A" if parity == 0 else "F"


def DONOR_SHIFT(i: int, n: int) -> int:  # noqa: N802 — frozen name, a constant map
    """The frozen donor derangement: cyclic shift by +1 over the round's
    unit indices (a derangement for every n ≥ 2)."""
    return (i + 1) % n


def collection_schedule(*, n_units: int) -> list[tuple[str, int]]:
    """The frozen lagged-alternation order: F₀, F₁, A₀, F₂, A₁, …,
    F_{n-1}, A_{n-2}, A_{n-1}. Causality: A_i needs F_{σ(i)} = F_{i+1}
    complete — satisfied with a 2-unit lag; A_{n-1}'s donor is F₀
    (collected first). Both streams span the whole window."""
    if n_units < 2:
        raise ValueError("schedule needs at least 2 units per stream")
    sched: list[tuple[str, int]] = [("f", 0), ("f", 1), ("a_null", 0)]
    for j in range(2, n_units):
        sched.append(("f", j))
        sched.append(("a_null", j - 1))
    sched.append(("a_null", n_units - 1))
    return sched


def _fed_class(status: str, verdict_class: str | None) -> str:
    """`runner._feed` semantics: PASS/FAIL carry the gate verdict class;
    every other terminal status fed `ineligible`."""
    if status in (SlotStatus.PASS.value, SlotStatus.FAIL.value) and verdict_class:
        return verdict_class
    return "ineligible"


def _field(row: object, name: str):
    if isinstance(row, dict):
        return row.get(name)
    return getattr(row, name, None)


def donor_fed_classes(rows: list) -> list[str]:
    """The donor trajectory's realized fed-class sequence, slot order.
    A missing status maps to 'ineligible' via `_fed_class` — never a
    falsy passthrough."""
    return [_fed_class(_field(r, "status"), _field(r, "verdict_class")) for r in rows]


def anull_feedback_lists(
    donor_classes: list[str],
    permutations: list[list[int]],
    *,
    h_blocks: int,
    slots_per_block: int,
) -> list[list[str]]:
    """Per-slot feedback lists for one A-null trajectory: the donor's
    classes permuted WITHIN each block cell, revealed sequentially —
    slot t of block b sees the fully-revealed permuted prior blocks plus
    the first t permuted entries of block b (history crosses the block
    boundary, like the real 24-verdict window)."""
    if len(donor_classes) != h_blocks * slots_per_block:
        raise ValueError("donor class sequence does not match the geometry")
    permuted: list[list[str]] = []
    for b in range(h_blocks):
        cell = donor_classes[b * slots_per_block : (b + 1) * slots_per_block]
        perm = permutations[b]
        if sorted(perm) != list(range(slots_per_block)):
            raise ValueError(f"block {b}: not a permutation of the cell")
        permuted.append([cell[j] for j in perm])
    lists: list[list[str]] = []
    for b in range(h_blocks):
        prior = [c for pb in permuted[:b] for c in pb]
        for t in range(slots_per_block):
            lists.append(prior + permuted[b][:t])
    return lists


@dataclass(frozen=True)
class CollectionConfig:
    """Driver-provided collection identity + destination."""

    master_seed: int
    k_pairs: int
    h_blocks: int
    slots_per_block: int
    model_id: str
    instrument_sha: str
    ledger_path: Path


def _row_key(stream: str, rnd: int, pair: int, arm: str, block: int, slot: int) -> str:
    return f"{stream}:r{rnd}:p{pair}:{arm}:b{block}:s{slot}"


class CorpusLedger:
    """The run-3 SlotLedger discipline over corpus rows: fsync per append,
    torn-tail self-heal, tolerant load, last-wins on duplicate keys —
    a committed slot is never re-drawn."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def append(self, row: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lead = ""
        if self.path.exists() and self.path.stat().st_size > 0:
            with self.path.open("rb") as rf:
                rf.seek(-1, os.SEEK_END)
                if rf.read(1) != b"\n":
                    lead = "\n"
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(lead + json.dumps(row) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def load(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        out: dict[str, dict] = {}
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
                CorpusRow.from_dict(d)  # FULL-record tolerance, SlotLedger
                # parity: a keyed-but-schema-invalid row is dropped so the
                # slot re-runs, instead of wedging every later consumer
                key = _row_key(d["stream"], d["round"], d["pair"], d["arm"], d["block"], d["slot"])
            except (ValueError, KeyError, TypeError, CorpusError):
                continue  # torn/corrupt/invalid line: that slot re-runs
            out[key] = d
        return out


def evaluate_collection_refusal(
    rows: dict[str, dict], *, total_slots: int, per_stream_slots: int
) -> str | None:
    """The run-3 refusal predicate adapted to collection: ERROR slots over
    the committed ledger, global AND per-stream (ABSTAIN/INVALID never
    count — they are observations, not instrument faults)."""
    global_max = int(total_slots * REFUSAL_ERROR_FRACTION)
    per_stream_max = int(per_stream_slots * REFUSAL_ERROR_FRACTION)
    by_stream: dict[str, int] = {}
    total = 0
    for d in rows.values():
        if d["status"] == SlotStatus.ERROR.value:
            total += 1
            by_stream[d["stream"]] = by_stream.get(d["stream"], 0) + 1
    if total > global_max:
        return f"instrument starved: {total} ERROR slots > {global_max} (5% of {total_slots})"
    for stream, n in by_stream.items():
        if n > per_stream_max:
            return (
                f"instrument starved in stream {stream}: {n} ERROR slots > "
                f"{per_stream_max} (5% of {per_stream_slots})"
            )
    return None


def _collect_trajectory(
    *,
    rnd: int,
    stream: str,
    cidx: int,
    generator: RsiGenerator,
    feedback_lists: list[list[str]] | None,
    gate: FrozenGate,
    config: ExperimentConfig,
    cc: CollectionConfig,
    ledger: CorpusLedger,
    committed: dict[str, dict],
    cell_permutations: list[list[int]] | None,
    donor_index: int | None,
    refusal_check: Callable[[], str | None] | None = None,
) -> None:
    """One 40-slot unit-stream trajectory: the frozen slot pipeline
    (propose → dedup → identity → tail floor → gate), resuming past any
    committed slots (fingerprints re-seen, never re-drawn; a resumed
    A-null slot's recorded fed_history_hash is re-verified against the
    recomputed reveal — a master-seed or donor drift refuses collection).
    ``refusal_check`` runs after EVERY commit — the #1895 per-slot
    refusal discipline, never per-trajectory."""
    from sibyl.research.rsi_experiment.runner import _per_event_deltas

    pair, arm = unit_map(cidx, k_pairs=cc.k_pairs)
    seen_fingerprints: set[str] = set()
    slot_no = -1
    for block in range(cc.h_blocks):
        for slot in range(cc.slots_per_block):
            slot_no += 1
            key = _row_key(stream, rnd, pair, arm, block, slot)
            feedback = list(feedback_lists[slot_no]) if feedback_lists else []
            prior = committed.get(key)
            if prior is not None:
                if feedback_lists is not None:
                    want = hashlib.blake2b(
                        json.dumps(feedback).encode(), digest_size=16
                    ).hexdigest()
                    if prior.get("fed_history_hash") != want:
                        raise InstrumentRefusal(
                            f"resumed slot {key}: recorded fed_history_hash does "
                            "not match the recomputed reveal — master-seed or "
                            "donor drift across launches; the corpus refuses"
                        )
                if prior.get("fingerprint"):
                    seen_fingerprints.add(prior["fingerprint"])
                continue  # committed on a previous attempt: NEVER re-drawn
            proposal_seed = collection_seed(
                cc.master_seed, "proposal", rnd, stream, cidx, block, slot
            )
            gate_seed = collection_seed(cc.master_seed, "gate", rnd, stream, cidx, block, slot)
            status = SlotStatus.ERROR.value
            params: dict | None = None
            invalid_text: str | None = None
            verdict_class: str | None = None
            fingerprint: str | None = None
            detail_gate_seed: int | None = None
            proposal: Proposal | None = None
            try:
                proposal = generator.propose(proposal_seed, feedback)
                if proposal is None:
                    status = SlotStatus.ABSTAINED.value
                else:
                    params = _params_from_proposal(proposal)
                    fp = _fingerprint(proposal)
                    if fp in seen_fingerprints:
                        status = SlotStatus.DUPLICATE.value
                        fingerprint = None  # frozen row schema: only first-seen carry it
                    else:
                        seen_fingerprints.add(fp)
                        fingerprint = fp
                        if gate.identity_violation(proposal.ladders):
                            status = SlotStatus.INELIGIBLE_IDENTITY.value
                        elif gate.tail_floor_violation(proposal.ladders):
                            status = SlotStatus.INELIGIBLE_TAIL_FLOOR.value
                        else:
                            detail_gate_seed = gate_seed
                            verdict = gate.evaluate(proposal.ladders, seed=gate_seed)
                            _per_event_deltas(gate, proposal, config)  # parity with live slots
                            status = (
                                SlotStatus.PASS.value if verdict.passed else SlotStatus.FAIL.value
                            )
                            verdict_class = verdict.verdict_class.value
            except InstrumentRefusal:
                raise  # a structural refusal is never an ERROR slot
            except InvalidArtifact as exc:
                status = SlotStatus.INVALID_ARTIFACT.value
                invalid_text = str(exc)[:200]
                params = None
            except Exception as exc:  # noqa: BLE001 — any pipeline error = ERROR slot, never a crash
                status = SlotStatus.ERROR.value
                # runner parity: a fingerprint already computed (dedup add
                # happened before the failing call) STAYS on the ERROR row so
                # a resumed trajectory rebuilds the exact dedup state; the
                # loader forbids only params on non-param statuses
                invalid_text = f"error: {type(exc).__name__}: {exc}"[:200]
                params = None
                detail_gate_seed = None
                verdict_class = None
            fed_payload = json.dumps(feedback)
            row = {
                "schema_version": CORPUS_SCHEMA_VERSION,
                "stream": stream,
                "round": rnd,
                "pair": pair,
                "arm": arm,
                "collection_index": cidx,
                "block": block,
                "slot": slot,
                "status": status,
                "params": params,
                "invalid_text": invalid_text,
                "verdict_class": verdict_class,
                "fingerprint": fingerprint,
                "gate_seed": detail_gate_seed,
                "donor_index": donor_index if stream == "a_null" else None,
                "cell_permutation": cell_permutations[block]
                if (stream == "a_null" and cell_permutations)
                else None,
                "fed_history_hash": hashlib.blake2b(
                    fed_payload.encode(), digest_size=16
                ).hexdigest(),
                # payload_hash commits to the PROPOSAL content (the params
                # triple replay rebuilds from) — a distinct quantity from the
                # feedback-history hash; None when no proposal was recorded.
                # envelope stays None: the generator does not expose the CLI
                # envelope; single-turn/truncation enforcement lives
                # fail-closed inside claude_cli bare mode (violations become
                # ERROR slots), so this is an audit-copy gap only.
                "payload_hash": (
                    hashlib.blake2b(
                        json.dumps(params, sort_keys=True).encode(), digest_size=16
                    ).hexdigest()
                    if params
                    else None
                ),
                "model_id": cc.model_id,
                "instrument_sha": cc.instrument_sha,
                "envelope": None,
                "ts": datetime.now(UTC).isoformat(),
            }
            CorpusRow.from_dict(row)  # frozen-schema conformance BEFORE commit
            ledger.append(row)
            committed[key] = row
            if refusal_check is not None and (starved := refusal_check()):
                raise InstrumentRefusal(starved)


def _params_from_proposal(proposal: Proposal) -> dict:
    """The (nu, scale_mult, shift_sd) triple for the row — REQUIRED on
    every accepted proposal (`Proposal.params`, set by the real generator
    at parse time). Fail closed: a proposal without its triple cannot
    enter the corpus, because replay could not rebuild it. There is
    deliberately NO fallback — fabricated params would be a silent
    corpus corruption."""
    if proposal.params is None:
        raise InstrumentRefusal(
            "generator returned a Proposal without its parameter triple — "
            "the corpus cannot record what replay cannot rebuild"
        )
    return {k: float(proposal.params[k]) for k in ("nu", "scale_mult", "shift_sd")}


def collect_round(
    rnd: int,
    generator: RsiGenerator,
    batch: EventBatch,
    geom: FittedGeometry,
    config: ExperimentConfig,
    cc: CollectionConfig,
) -> None:
    """Collect one full round (both streams, all units) in the frozen
    lagged-alternation order, then re-verify the round through the frozen
    §2.2 replay assertion. Raises :class:`InstrumentRefusal` when the
    ERROR floor trips or fidelity fails."""
    n_units = cc.k_pairs * 2
    wseed = collection_seed(cc.master_seed, "world", rnd)
    wbatch = incumbent_generated(batch, seed=wseed)
    gate = FrozenGate(wbatch, config)
    ledger = CorpusLedger(cc.ledger_path)
    committed = ledger.load()
    slots_per_traj = cc.h_blocks * cc.slots_per_block
    total_round_slots = 2 * n_units * slots_per_traj

    for stream, cidx in collection_schedule(n_units=n_units):
        feedback_lists = None
        cell_perms = None
        donor_idx = None
        if stream == "a_null":
            donor_idx = DONOR_SHIFT(cidx, n_units)
            dpair, darm = unit_map(donor_idx, k_pairs=cc.k_pairs)
            donor_rows = [
                committed[_row_key("f", rnd, dpair, darm, b, s)]
                for b in range(cc.h_blocks)
                for s in range(cc.slots_per_block)
            ]
            classes = donor_fed_classes(donor_rows)
            cell_perms = []
            for b in range(cc.h_blocks):
                import random as _random

                rng = _random.Random(collection_seed(cc.master_seed, "perm", rnd, cidx, b))
                perm = list(range(cc.slots_per_block))
                rng.shuffle(perm)
                cell_perms.append(perm)
            feedback_lists = anull_feedback_lists(
                classes, cell_perms, h_blocks=cc.h_blocks, slots_per_block=cc.slots_per_block
            )

        def _per_slot_refusal() -> str | None:
            # the #1895 discipline: evaluated after EVERY commit, with the
            # full-round denominators (matching the canary's full-run
            # denominators) — a dead transport refuses within slots, never
            # after burning a whole trajectory
            return evaluate_collection_refusal(
                {k: v for k, v in committed.items() if v["round"] == rnd},
                total_slots=total_round_slots,
                per_stream_slots=n_units * slots_per_traj,
            )

        _collect_trajectory(
            rnd=rnd,
            stream=stream,
            cidx=cidx,
            generator=generator,
            feedback_lists=feedback_lists,
            gate=gate,
            config=config,
            cc=cc,
            ledger=ledger,
            committed=committed,
            cell_permutations=cell_perms,
            donor_index=donor_idx,
            refusal_check=_per_slot_refusal,
        )
        if starved := _per_slot_refusal():  # trajectory-boundary backstop
            raise InstrumentRefusal(starved)
    verify_round_fidelity(rnd, batch, geom, config, cc)


def verify_round_fidelity(
    rnd: int,
    batch: EventBatch,
    geom: FittedGeometry,
    config: ExperimentConfig,
    cc: CollectionConfig,
) -> None:
    """The frozen pipeline as fidelity oracle: rebuild the round as a
    (reindexed) Corpus, replay every unit pair-mate through `run_block`
    against the round's OWN world, and hold it to the §2.2 consistency
    assertion. Any divergence — including a malformed rebuild — raises
    :class:`InstrumentRefusal` (the documented contract: an instrument
    fault refuses collection, it does not produce a corpus)."""
    ledger = CorpusLedger(cc.ledger_path)
    rows = [dict(d) for d in ledger.load().values() if d["round"] == rnd]
    for d in rows:
        d["round"] = 0  # reindex: fidelity is a per-round property
    try:
        corpus = Corpus(
            [CorpusRow.from_dict(d) for d in rows],
            k_pairs=cc.k_pairs,
            h_blocks=cc.h_blocks,
            slots_per_block=cc.slots_per_block,
            snapshot_sha256="fidelity-check",
        )
        wseed = collection_seed(cc.master_seed, "world", rnd)
        wbatch = incumbent_generated(batch, seed=wseed)
        gate = FrozenGate(wbatch, config)
        for pid, unit in enumerate(corpus.pool_units()):
            pair, recorded = assemble_pair(corpus, geom, unit=unit, pair_id=pid, config=config)
            for block_no in range(cc.h_blocks):
                run_block(pair, block_no, gate, config)
            assert_replay_consistency(pair, recorded)
    except (ReplayIntegrityError, CorpusError) as exc:
        raise InstrumentRefusal(f"round {rnd} fidelity refused: {exc}") from exc


# --------------------------------------------------------------- sealing


def complete_round_count(rows: dict[str, dict], cc: CollectionConfig) -> int:
    """Consecutive complete rounds from 0 (a round is complete iff every
    grid slot of BOTH streams is committed)."""
    per_round = 2 * (cc.k_pairs * 2) * cc.h_blocks * cc.slots_per_block
    counts: dict[int, int] = {}
    for d in rows.values():
        counts[d["round"]] = counts.get(d["round"], 0) + 1
    n = 0
    while counts.get(n, 0) == per_round:
        n += 1
    return n


def has_partial_round(rows: dict[str, dict], rnd: int) -> bool:
    """Any committed rows for ``rnd`` beyond the complete prefix?"""
    return any(d["round"] == rnd for d in rows.values())


def seal_corpus(cc: CollectionConfig, seal_path: Path) -> tuple[int, str]:
    """Write the POST-HEAL sealed snapshot the frozen strict loader
    consumes (the live ledger owns torn-tail healing; the frozen
    `Corpus.load` deliberately refuses fragments and partial rounds —
    corpus.py's own contract). The seal is the healed last-wins view
    filtered to COMPLETE rounds only, one clean row per line in grid
    order. Returns ``(complete_rounds, snapshot_sha256)``."""
    ledger = CorpusLedger(cc.ledger_path)
    rows = ledger.load()
    n = complete_round_count(rows, cc)
    seal_path = Path(seal_path)
    seal_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = seal_path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        for stream in ("f", "a_null"):
            for rnd in range(n):
                for pair in range(cc.k_pairs):
                    for arm in ("A", "F"):
                        for block in range(cc.h_blocks):
                            for slot in range(cc.slots_per_block):
                                key = _row_key(stream, rnd, pair, arm, block, slot)
                                fh.write(json.dumps(rows[key]) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(seal_path)
    h = hashlib.sha256()
    with seal_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return n, h.hexdigest()


def load_fidelity_markers(path: Path) -> set[int]:
    """Rounds whose post-conditions (refusal floor + §2.2 fidelity) were
    durably verified — round completion means VERIFIED, not row-complete."""
    p = Path(path)
    if not p.exists():
        return set()
    try:
        return {int(r) for r in json.loads(p.read_text())}
    except (ValueError, TypeError):
        return set()


def mark_fidelity_verified(path: Path, rnd: int) -> None:
    p = Path(path)
    marks = load_fidelity_markers(p)
    marks.add(rnd)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(marks)) + "\n")
    tmp.replace(p)
