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
    """BLAKE2b domain-separated 64-bit seed (§2.8 seed rule). Parts are
    ints and colon-free short tokens, so the join is unambiguous."""
    payload = "a6-corpus:" + ":".join(str(p) for p in (master, *parts))
    return int.from_bytes(hashlib.blake2b(payload.encode(), digest_size=8).digest(), "big")


def _canonical_json(obj: object) -> str:
    """One canonical serialization for EVERY hash site (commit, resume
    verification, donor audit) — separators pinned so an environment change
    can never flip a hash (PR #1929 panel, Gemini/Grok)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _payload_hash(obj: object) -> str:
    return hashlib.blake2b(_canonical_json(obj).encode(), digest_size=16).hexdigest()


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
    every other terminal status fed `ineligible`. FAIL CLOSED on a gated
    row without its class — a schema-valid corruption must never silently
    substitute `ineligible` into a donor feedback stream (PR #1929 panel,
    Kimi/Grok)."""
    if status in (SlotStatus.PASS.value, SlotStatus.FAIL.value):
        if not verdict_class:
            raise InstrumentRefusal(
                f"gated donor row (status={status!r}) carries no verdict_class — "
                "refusing to fabricate feedback"
            )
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
    # #1895 discipline includes the RESUME entry: a floor already tripped by
    # committed rows refuses BEFORE the first live call of this trajectory
    if refusal_check is not None and (starved := refusal_check()):
        raise InstrumentRefusal(starved)
    slot_no = -1
    for block in range(cc.h_blocks):
        for slot in range(cc.slots_per_block):
            slot_no += 1
            key = _row_key(stream, rnd, pair, arm, block, slot)
            feedback = list(feedback_lists[slot_no]) if feedback_lists else []
            prior = committed.get(key)
            if prior is not None:
                if feedback_lists is not None:
                    want = _payload_hash(feedback)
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
                "fed_history_hash": _payload_hash(feedback),
                # payload_hash commits to the PROPOSAL content (the params
                # triple replay rebuilds from) — a distinct quantity from the
                # feedback-history hash; None when no proposal was recorded.
                # envelope stays None: the generator does not expose the CLI
                # envelope; single-turn/truncation enforcement lives
                # fail-closed inside claude_cli bare mode (violations become
                # ERROR slots), so this is an audit-copy gap only.
                "payload_hash": _payload_hash(params) if params else None,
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
    try:
        return {k: float(proposal.params[k]) for k in ("nu", "scale_mult", "shift_sd")}
    except (KeyError, TypeError, ValueError) as exc:
        # a malformed triple is a GENERATOR regression, never an ERROR-budget
        # burn (PR #1929 panel, GLM/Grok)
        raise InstrumentRefusal(f"generator returned a malformed parameter triple: {exc}") from exc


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
            donor_keys = [
                _row_key("f", rnd, dpair, darm, b, s)
                for b in range(cc.h_blocks)
                for s in range(cc.slots_per_block)
            ]
            missing = [k for k in donor_keys if k not in committed]
            if missing:
                # schedule causality guarantees donor completeness for a
                # healthy ledger; a hole here means corruption — refuse,
                # never crash (PR #1929 panel, 4 legs)
                raise InstrumentRefusal(
                    f"donor F{donor_idx} for A-null {cidx} incomplete: "
                    f"{len(missing)} slot(s) missing from the committed ledger"
                )
            donor_rows = [committed[k] for k in donor_keys]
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
    except Exception as exc:  # noqa: BLE001 — ANY divergence is a refusal, never a crash class
        raise InstrumentRefusal(f"round {rnd} fidelity refused: {exc}") from exc


# --------------------------------------------------------------- sealing


def _round_keys(rnd: int, cc: CollectionConfig) -> set[str]:
    return {
        _row_key(stream, rnd, pair, arm, block, slot)
        for stream in ("f", "a_null")
        for pair in range(cc.k_pairs)
        for arm in ("A", "F")
        for block in range(cc.h_blocks)
        for slot in range(cc.slots_per_block)
    }


def complete_round_count(rows: dict[str, dict], cc: CollectionConfig) -> int:
    """Consecutive complete rounds from 0. GRID-based, not cardinality:
    a round is complete iff its committed key set EQUALS the expected grid
    (a phantom-plus-missing pair can never masquerade as complete; an
    over-count refuses — PR #1929 panel, OpenAI/DeepSeek/GLM)."""
    by_round: dict[int, set[str]] = {}
    for key, d in rows.items():
        by_round.setdefault(d["round"], set()).add(key)
    n = 0
    while True:
        got = by_round.get(n, set())
        want = _round_keys(n, cc)
        if got == want:
            n += 1
            continue
        if got - want:
            raise InstrumentRefusal(
                f"round {n}: {len(got - want)} row(s) outside the expected grid — "
                "corrupted ledger; refusing"
            )
        return n


def has_partial_round(rows: dict[str, dict], rnd: int) -> bool:
    """Any committed rows for ``rnd`` beyond the complete prefix?"""
    return any(d["round"] == rnd for d in rows.values())


def round_digest(rows: dict[str, dict], rnd: int, cc: CollectionConfig) -> str:
    """Canonical content digest of one round's committed rows (grid order)
    — what a fidelity marker CERTIFIES, so a later last-wins replacement
    or restored marker file cannot bypass the gate (PR #1929, OpenAI)."""
    h = hashlib.blake2b(digest_size=16)
    for stream in ("f", "a_null"):
        for pair in range(cc.k_pairs):
            for arm in ("A", "F"):
                for block in range(cc.h_blocks):
                    for slot in range(cc.slots_per_block):
                        d = dict(rows[_row_key(stream, rnd, pair, arm, block, slot)])
                        d.pop("ts", None)  # timestamps are not content
                        h.update(_canonical_json(d).encode())
    return h.hexdigest()


def audit_donor_feedback(rows: dict[str, dict], cc: CollectionConfig, rnd: int) -> None:
    """Seal-time donor audit (PR #1929, OpenAI): recompute every A-null
    row's expected reveal from the committed donor rows + the seed-derived
    permutations, and require the recorded fed_history_hash to match.
    Wrong donor material, a corrupted class, or permutation drift refuses."""
    import random as _random

    n_units = cc.k_pairs * 2
    for cidx in range(n_units):
        pair, arm = unit_map(cidx, k_pairs=cc.k_pairs)
        donor_idx = DONOR_SHIFT(cidx, n_units)
        dpair, darm = unit_map(donor_idx, k_pairs=cc.k_pairs)
        donor_rows = [
            rows[_row_key("f", rnd, dpair, darm, b, s)]
            for b in range(cc.h_blocks)
            for s in range(cc.slots_per_block)
        ]
        classes = donor_fed_classes(donor_rows)
        perms = []
        for b in range(cc.h_blocks):
            rng = _random.Random(collection_seed(cc.master_seed, "perm", rnd, cidx, b))
            perm = list(range(cc.slots_per_block))
            rng.shuffle(perm)
            perms.append(perm)
        lists = anull_feedback_lists(
            classes, perms, h_blocks=cc.h_blocks, slots_per_block=cc.slots_per_block
        )
        slot_no = -1
        for block in range(cc.h_blocks):
            for slot in range(cc.slots_per_block):
                slot_no += 1
                d = rows[_row_key("a_null", rnd, pair, arm, block, slot)]
                if d["fed_history_hash"] != _payload_hash(lists[slot_no]):
                    raise InstrumentRefusal(
                        f"donor audit: a_null r{rnd} unit {cidx} block {block} "
                        f"slot {slot} fed_history_hash does not match the "
                        "recomputed reveal — refusing to seal"
                    )


def seal_corpus(
    cc: CollectionConfig,
    seal_path: Path,
    *,
    verified: dict[int, str] | None = None,
) -> tuple[int, str]:
    """Write the POST-HEAL sealed snapshot the frozen strict loader
    consumes. The seal is the healed last-wins view filtered to COMPLETE
    rounds only, in grid order. When ``verified`` (round → content digest
    from the fidelity markers) is given — the driver always passes it —
    every sealed round must be marker-verified AND its current content
    digest must equal the certified one; the donor audit runs per round.
    Returns ``(complete_rounds, snapshot_sha256)``."""
    ledger = CorpusLedger(cc.ledger_path)
    rows = ledger.load()
    n = complete_round_count(rows, cc)
    if verified is not None:
        for rnd in range(n):
            if rnd not in verified:
                raise InstrumentRefusal(
                    f"round {rnd} is row-complete but not fidelity-verified — refusing to seal"
                )
            if verified[rnd] != round_digest(rows, rnd, cc):
                raise InstrumentRefusal(
                    f"round {rnd}: content changed since fidelity verification — refusing to seal"
                )
            audit_donor_feedback(rows, cc, rnd)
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


def load_fidelity_markers(path: Path) -> dict[int, str]:
    """round → certified content digest. A corrupt sidecar reads as empty
    (re-verification is cheap and safe); legacy list-form markers are
    ignored for the same reason."""
    p = Path(path)
    if not p.exists():
        return {}
    try:
        doc = json.loads(p.read_text())
        if isinstance(doc, dict):
            return {int(k): str(v) for k, v in doc.items()}
        return {}
    except (ValueError, TypeError):
        return {}


def mark_fidelity_verified(path: Path, rnd: int, digest: str) -> None:
    p = Path(path)
    marks = load_fidelity_markers(p)
    marks[rnd] = digest
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({str(k): v for k, v in sorted(marks.items())}) + "\n")
    tmp.replace(p)
