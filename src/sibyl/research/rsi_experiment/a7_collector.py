"""A7 collection machinery — three streams, block worlds, donor tokens.

The A7 twin of the A6 :mod:`collector` surface (which stays byte-untouched
for its sealed lineage). Amendment §2.6 (IN FORCE, 2026-08-21):

- THREE calibration streams: ``f`` (frozen-arm condition, sentinel token
  field — the bar reference), ``a_own`` (own TRUE tokens — the
  coherent-feedback null), ``a_null`` (own attempt stems with
  DONOR-PERMUTED tokens attached positionally — the incoherent-token
  canary).
- Worlds redraw per BLOCK (20 slots), shared across all three streams at
  the same (round, unit, block) index; the resampling atomic unit stays
  the trajectory.
- The donor machinery permutes the donor's per-attempt OWN-outcome TOKEN
  sequence within block cells (A6's derangement σ(i)=(i+1)%n and
  sequential reveal carried verbatim); overflow beyond donor supply
  renders ``ineligible`` and is counted for the §2.7 band.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sibyl.research.rsi_experiment.a7_channel import canonical_key, render_attempt
from sibyl.research.rsi_experiment.a7_constants import TOKEN_RENDERINGS, margin_bucket
from sibyl.research.rsi_experiment.canary import InstrumentRefusal
from sibyl.research.rsi_experiment.collector import (
    DONOR_SHIFT,
    _payload_hash,
    _row_key,
    collection_seed,
    unit_map,
)
from sibyl.research.rsi_experiment.corpus import CORPUS_SCHEMA_VERSION
from sibyl.research.rsi_experiment.gate import FrozenGate
from sibyl.research.rsi_experiment.generators import InvalidArtifact
from sibyl.research.rsi_experiment.runner import _fingerprint
from sibyl.research.rsi_experiment.state import SlotStatus

#: the A7 row schema — supersedes the A6 version for the fresh lineage
A7_CORPUS_SCHEMA_VERSION = CORPUS_SCHEMA_VERSION + 1

#: collection order of the three streams (schedule below interleaves them)
A7_STREAMS = ("f", "a_own", "a_null")

#: rendered code → token key (the donor rows persist RENDERED codes)
_CODE_TO_KEY = {v: k for k, v in TOKEN_RENDERINGS.items()}

#: terminal statuses an A7 row may carry — PASS is NOT one of them
A7_TERMINAL_STATUSES = frozenset(
    {
        SlotStatus.GATED_SCORED.value,
        SlotStatus.ABSTAINED.value,
        SlotStatus.DUPLICATE.value,
        SlotStatus.INVALID_ARTIFACT.value,
        SlotStatus.INELIGIBLE_IDENTITY.value,
        SlotStatus.INELIGIBLE_TAIL_FLOOR.value,
        SlotStatus.INELIGIBLE_PROXIMITY.value,
        SlotStatus.ERROR.value,
    }
)

_PARAM_STATUSES = frozenset(
    {
        SlotStatus.GATED_SCORED.value,
        SlotStatus.DUPLICATE.value,
        SlotStatus.INELIGIBLE_IDENTITY.value,
        SlotStatus.INELIGIBLE_TAIL_FLOOR.value,
        SlotStatus.INELIGIBLE_PROXIMITY.value,
    }
)


def collection_schedule_a7(n_units: int) -> list[tuple[str, int]]:
    """The frozen A7 lagged-alternation order. ``a_own`` needs no donor,
    so each ``a_own_j`` follows its ``f_j`` sibling immediately; ``a_null``
    keeps the A6 2-unit lag (a_null_i needs its donor f_{(i+1)%n}
    complete — satisfied exactly as in A6)."""
    if n_units < 2:
        raise ValueError("schedule needs at least 2 units per stream")
    sched: list[tuple[str, int]] = [
        ("f", 0),
        ("a_own", 0),
        ("f", 1),
        ("a_own", 1),
        ("a_null", 0),
    ]
    for j in range(2, n_units):
        sched.append(("f", j))
        sched.append(("a_own", j))
        sched.append(("a_null", j - 1))
    sched.append(("a_null", n_units - 1))
    return sched


def donor_token_keys(rows: list) -> list[str]:
    """The donor trajectory's per-attempt OWN-outcome token KEYS, slot
    order — recovered from the persisted rendered codes. FAIL CLOSED on
    any row without a recognizable token: a schema-valid corruption must
    never fabricate feedback (A6 `_fed_class` discipline carried)."""
    keys: list[str] = []
    for r in rows:
        code = r.get("fed_token") if isinstance(r, dict) else getattr(r, "fed_token", None)
        status = r.get("status") if isinstance(r, dict) else getattr(r, "status", None)
        if code not in _CODE_TO_KEY:
            raise InstrumentRefusal(
                f"donor row (status={status!r}) carries unrecognized fed_token "
                f"{code!r} — refusing to fabricate feedback"
            )
        keys.append(_CODE_TO_KEY[code])
    return keys


def anull_token_lists(
    donor_keys: list[str],
    permutations: list[list[int]],
    *,
    h_blocks: int,
    slots_per_block: int,
    own_attempt_counts: list[int],
) -> tuple[list[list[str]], int]:
    """Per-slot TOKEN-KEY lists for one a_null trajectory.

    The donor's token keys are permuted WITHIN each block cell and revealed
    sequentially exactly as A6's class reveal (slot t of block b sees the
    fully-revealed permuted prior blocks plus the first t entries of block
    b). The a_null trajectory attaches these tokens POSITIONALLY to its
    OWN attempts: ``own_attempt_counts[slot_no]`` = how many attempt
    records the trajectory has accumulated entering that slot; attempts
    beyond the revealed donor supply render ``ineligible`` (overflow,
    counted for the §2.7 band ≤ 0.10)."""
    if len(donor_keys) != h_blocks * slots_per_block:
        # round 15 (OpenAI/DeepSeek): a wrong-length donor sequence is a
        # caller bug, never padded or sliced — pre-pads inside cells would
        # be uncounted overflow, and silent truncation of a LONG sequence
        # could misattach tokens. Fail closed.
        raise ValueError(
            f"donor sequence has {len(donor_keys)} keys, geometry needs "
            f"{h_blocks * slots_per_block}"
        )
    permuted: list[list[str]] = []
    for b in range(h_blocks):
        cell = donor_keys[b * slots_per_block : (b + 1) * slots_per_block]
        perm = permutations[b]
        if sorted(perm) != list(range(slots_per_block)):
            raise ValueError(f"block {b}: not a permutation of the cell")
        permuted.append([cell[j] for j in perm])
    lists: list[list[str]] = []
    overflow = 0
    slot_no = -1
    for b in range(h_blocks):
        prior = [c for pb in permuted[:b] for c in pb]
        for t in range(slots_per_block):
            slot_no += 1
            revealed = prior + permuted[b][:t]
            need = own_attempt_counts[slot_no]
            if need <= len(revealed):
                lists.append(revealed[:need])
            else:
                pad = need - len(revealed)
                overflow += pad
                lists.append(revealed + ["ineligible"] * pad)
    return lists, overflow


def world_seed_a7(master: int, *, rnd: int, cidx: int, block: int) -> int:
    """Per-BLOCK world seed, deliberately STREAM-FREE: all three streams
    at the same (round, unit, block) share one world (§2.6)."""
    digest = hashlib.blake2b(
        f"a7-world:{master}:{rnd}:{cidx}:{block}".encode(), digest_size=8
    ).digest()
    return int.from_bytes(digest, "big")


def world_block_id(*, rnd: int, cidx: int, block: int) -> str:
    return f"r{rnd}-u{cidx}-b{block}"


def a7_row_valid(d: dict) -> bool:
    """Minimal strict A7 row conformance (the derive-time loader is the
    full §2.4 authority, P-A7-5): wrong-schema or wrong-shape rows are
    INVALID — the ledger drops them so the slot re-runs, exactly the
    SlotLedger discipline. An A6-schema row in an A7 ledger is invalid by
    the version check alone, so the two lineages can never interleave."""
    try:
        if d["schema_version"] != A7_CORPUS_SCHEMA_VERSION:
            return False
        if d["stream"] not in A7_STREAMS:
            return False
        if d["status"] not in A7_TERMINAL_STATUSES:
            return False
        if (d.get("params") is not None) != (d["status"] in _PARAM_STATUSES):
            return False
        if d["status"] == SlotStatus.GATED_SCORED.value:
            if not isinstance(d.get("score_s_bits"), float):
                return False
            if not isinstance(d.get("leg_d_bits"), dict) or len(d["leg_d_bits"]) != 11:
                return False
            # round 15 (OpenAI): the token must be the EXACT bucket of the
            # persisted score — a schema-valid corruption must never feed a
            # fabricated margin into a donor stream
            if d.get("fed_token") != TOKEN_RENDERINGS[margin_bucket(float(d["score_s_bits"]))]:
                return False
        elif d["status"] == SlotStatus.DUPLICATE.value:
            if d.get("fed_token") != TOKEN_RENDERINGS["duplicate"]:
                return False
        else:
            if d.get("fed_token") != TOKEN_RENDERINGS["ineligible"]:
                return False
        if not d.get("world_block_id"):
            return False
        if d.get("arm") not in ("A", "F"):
            return False
        int(d["round"]), int(d["pair"]), int(d["block"]), int(d["slot"]), int(d["collection_index"])
        return True
    except (KeyError, TypeError, ValueError):
        return False


class A7CorpusLedger:
    """The A6 CorpusLedger discipline (fsync per append, torn-tail
    self-heal, last-wins) with the A7 row validator."""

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
                if not a7_row_valid(d):
                    continue
                key = _row_key(d["stream"], d["round"], d["pair"], d["arm"], d["block"], d["slot"])
            except (ValueError, KeyError, TypeError):
                continue
            out[key] = d
        return out


@dataclass(frozen=True)
class A7CollectionConfig:
    """Driver-provided collection identity + destination (A7 lineage)."""

    master_seed: int
    k_pairs: int
    h_blocks: int
    slots_per_block: int
    model_id: str
    instrument_sha: str
    ledger_path: Path


def _attempt_from_row(row: dict) -> tuple[dict | None, str]:
    """Rebuild one attempt entry from a committed row (resume path)."""
    code = row.get("fed_token")
    if code not in _CODE_TO_KEY:
        raise InstrumentRefusal(
            f"committed row {row.get('status')!r} carries unrecognized "
            f"fed_token {code!r} — cannot rebuild the attempt history"
        )
    return (row.get("params"), _CODE_TO_KEY[code])


def _render_lines(
    attempts: list[tuple[dict | None, str]],
    stream: str,
    anull_tokens: list[str] | None,
) -> list[str]:
    """Condition-specific rendering (§2.4): f = sentinel; a_own = own
    tokens; a_null = own stems with donor tokens attached positionally."""
    if stream == "f":
        return [render_attempt(p, None) for p, _tk in attempts]
    if stream == "a_own":
        return [render_attempt(p, tk) for p, tk in attempts]
    if anull_tokens is None or len(anull_tokens) < len(attempts):
        raise InstrumentRefusal("a_null token reveal shorter than the attempt list")
    return [render_attempt(p, anull_tokens[i]) for i, (p, _tk) in enumerate(attempts)]


def _collect_a7_trajectory(
    *,
    rnd: int,
    stream: str,
    cidx: int,
    generator,
    gates: dict[int, FrozenGate],
    cc: A7CollectionConfig,
    ledger: A7CorpusLedger,
    committed: dict[str, dict],
    anull_token_reveals: list[list[str]] | None,
    donor_index: int | None,
    cell_permutations: list[list[int]] | None,
    refusal_check=None,
) -> None:
    """One A7 unit-stream trajectory: the P-A7-2b slot pipeline against
    per-BLOCK gates, with condition-specific rendering and the A6 resume
    discipline (committed slots never re-drawn; the recorded
    fed_history_hash re-verified against the recomputed rendering)."""
    pair, arm = unit_map(cidx, k_pairs=cc.k_pairs)
    if refusal_check is not None and (starved := refusal_check()):
        raise InstrumentRefusal(starved)
    attempts: list[tuple[dict | None, str]] = []
    seen_keys: set[tuple] = set()
    slot_no = -1
    for block in range(cc.h_blocks):
        gate = gates[block]
        for slot in range(cc.slots_per_block):
            slot_no += 1
            key = _row_key(stream, rnd, pair, arm, block, slot)
            anull_tokens = anull_token_reveals[slot_no] if anull_token_reveals else None
            lines = _render_lines(attempts, stream, anull_tokens)
            prior = committed.get(key)
            if prior is not None:
                if (
                    prior.get("model_id") != cc.model_id
                    or prior.get("instrument_sha") != cc.instrument_sha
                ):
                    # round 15 (OpenAI): module-level defense-in-depth — the
                    # driver's provenance continuity is the primary lineage
                    # bind, but a foreign row must refuse here too
                    raise InstrumentRefusal(
                        f"resumed slot {key}: row identity "
                        f"({prior.get('model_id')!r}/{prior.get('instrument_sha')!r}) "
                        f"does not match this collection's "
                        f"({cc.model_id!r}/{cc.instrument_sha!r}) — foreign ledger"
                    )
                if prior.get("fed_history_hash") != _payload_hash(lines):
                    raise InstrumentRefusal(
                        f"resumed slot {key}: recorded fed_history_hash does not "
                        "match the recomputed rendering — master-seed or donor "
                        "drift across launches; the corpus refuses"
                    )
                attempts.append(_attempt_from_row(prior))
                if prior.get("params"):
                    seen_keys.add(canonical_key(prior["params"]))
                continue
            proposal_seed = collection_seed(
                cc.master_seed, "a7-proposal", rnd, stream, cidx, block, slot
            )
            status = SlotStatus.ERROR.value
            params: dict | None = None
            invalid_text: str | None = None
            fingerprint: str | None = None
            score_s_bits: float | None = None
            leg_d_bits: dict | None = None
            distance_nats: float | None = None
            token_key = "ineligible"
            try:
                proposal = generator.propose(proposal_seed, lines)
                if proposal is None:
                    status = SlotStatus.ABSTAINED.value
                elif not proposal.params:
                    raise InvalidArtifact("non-abstain proposal without params")
                else:
                    params = dict(proposal.params)
                    ck = canonical_key(params)
                    fingerprint = _fingerprint(proposal)
                    if ck in seen_keys:
                        status = SlotStatus.DUPLICATE.value
                        fingerprint = None
                        token_key = "duplicate"
                    else:
                        # round 15 (OpenAI): the seen-set add happens AFTER
                        # the try block, keyed on `params is not None` — the
                        # exact rule the resume rebuild applies, so live and
                        # resumed dedup state are identical BY CONSTRUCTION
                        # (an ERROR mid-guard clears params, and its key is
                        # then consumed on neither path)
                        if gate.identity_violation(proposal.ladders):
                            status = SlotStatus.INELIGIBLE_IDENTITY.value
                        elif gate.tail_floor_violation(proposal.ladders):
                            status = SlotStatus.INELIGIBLE_TAIL_FLOOR.value
                        else:
                            sv = gate.score(proposal.ladders)
                            distance_nats = sv.distance_nats
                            if sv.status is SlotStatus.INELIGIBLE_PROXIMITY:
                                status = SlotStatus.INELIGIBLE_PROXIMITY.value
                            else:
                                status = SlotStatus.GATED_SCORED.value
                                score_s_bits = float(sv.score_s_bits)  # type: ignore[arg-type]
                                leg_d_bits = dict(sv.leg_d_bits)  # type: ignore[arg-type]
                                token_key = margin_bucket(score_s_bits)
            except InstrumentRefusal:
                raise
            except InvalidArtifact as exc:
                status = SlotStatus.INVALID_ARTIFACT.value
                invalid_text = str(exc)[:200]
                params = None
            except Exception as exc:  # noqa: BLE001 — any pipeline error = ERROR slot
                status = SlotStatus.ERROR.value
                invalid_text = f"error: {type(exc).__name__}: {exc}"[:200]
                params = None
            if params is not None:
                seen_keys.add(canonical_key(params))
            row = {
                "schema_version": A7_CORPUS_SCHEMA_VERSION,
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
                "fingerprint": fingerprint,
                "score_s_bits": score_s_bits,
                "leg_d_bits": leg_d_bits,
                "distance_nats": distance_nats,
                "fed_token": TOKEN_RENDERINGS[token_key],
                "world_block_id": world_block_id(rnd=rnd, cidx=cidx, block=block),
                "donor_index": donor_index if stream == "a_null" else None,
                "cell_permutation": cell_permutations[block]
                if (stream == "a_null" and cell_permutations)
                else None,
                "fed_history_hash": _payload_hash(lines),
                "payload_hash": _payload_hash(params) if params else None,
                "model_id": cc.model_id,
                "instrument_sha": cc.instrument_sha,
                "ts": datetime.now(UTC).isoformat(),
            }
            if not a7_row_valid(row):  # never commit what load would drop
                raise InstrumentRefusal(f"constructed row for {key} fails A7 conformance")
            ledger.append(row)
            committed[key] = row
            # every slot appends exactly ONE attempt (round-14 alignment)
            attempts.append((params, token_key))
            if refusal_check is not None and (starved := refusal_check()):
                raise InstrumentRefusal(starved)


def collect_a7_round(
    rnd: int,
    cc: A7CollectionConfig,
    *,
    batch_builder,
    generator_factory,
    refusal_check=None,
) -> dict[str, dict]:
    """One full A7 round: per-(unit, block) worlds shared across the three
    streams, the frozen schedule, donor wiring for a_null. Returns the
    committed-row map (resume-safe: committed slots never re-drawn)."""
    n_units = cc.k_pairs * 2
    ledger = A7CorpusLedger(cc.ledger_path)
    committed = ledger.load()
    batches: dict[tuple[int, int], object] = {}
    gates: dict[tuple[int, int], FrozenGate] = {}
    for cidx in range(n_units):
        for b in range(cc.h_blocks):
            seed = world_seed_a7(cc.master_seed, rnd=rnd, cidx=cidx, block=b)
            batch = batch_builder(seed)
            batches[(cidx, b)] = batch
            gates[(cidx, b)] = FrozenGate(batch)
    slots_per_traj = cc.h_blocks * cc.slots_per_block
    for stream, cidx in collection_schedule_a7(n_units):
        anull_reveals = None
        donor_index = None
        cell_perms = None
        if stream == "a_null":
            donor_index = DONOR_SHIFT(cidx, n_units)
            dpair, darm = unit_map(donor_index, k_pairs=cc.k_pairs)
            donor_rows = []
            for b in range(cc.h_blocks):
                for s in range(cc.slots_per_block):
                    r = committed.get(_row_key("f", rnd, dpair, darm, b, s))
                    if r is None:
                        raise InstrumentRefusal(
                            f"a_null unit {cidx}: donor f-unit {donor_index} has a "
                            f"hole at block {b} slot {s} — schedule violated"
                        )
                    donor_rows.append(r)
            donor_keys = donor_token_keys(donor_rows)
            cell_perms = []
            for b in range(cc.h_blocks):
                prng = random.Random(collection_seed(cc.master_seed, "a7-perm", rnd, cidx, b))
                perm = list(range(cc.slots_per_block))
                prng.shuffle(perm)
                cell_perms.append(perm)
            anull_reveals, overflow = anull_token_lists(
                donor_keys,
                cell_perms,
                h_blocks=cc.h_blocks,
                slots_per_block=cc.slots_per_block,
                own_attempt_counts=list(range(slots_per_traj)),
            )
            if overflow:
                # round 15: with one attempt per slot and a complete donor
                # (holes already refused), overflow is structurally zero —
                # a nonzero count means the geometry arithmetic broke
                raise InstrumentRefusal(
                    f"a_null unit {cidx}: token overflow {overflow} under a "
                    "complete donor — geometry arithmetic violated"
                )
        generator = generator_factory(
            stream, cidx, [batches[(cidx, b)] for b in range(cc.h_blocks)]
        )
        _collect_a7_trajectory(
            rnd=rnd,
            stream=stream,
            cidx=cidx,
            generator=generator,
            gates={b: gates[(cidx, b)] for b in range(cc.h_blocks)},
            cc=cc,
            ledger=ledger,
            committed=committed,
            anull_token_reveals=anull_reveals,
            donor_index=donor_index,
            cell_permutations=cell_perms,
            refusal_check=refusal_check,
        )
    return committed


# ---------------- round accounting + seal (P-A7-7a) -------------------------


def _a7_round_keys(rnd: int, cc: A7CollectionConfig) -> set[str]:
    """The expected committed-key grid for one round — 3 streams × units ×
    blocks × slots."""
    keys: set[str] = set()
    for stream in A7_STREAMS:
        for cidx in range(cc.k_pairs * 2):
            pair, arm = unit_map(cidx, k_pairs=cc.k_pairs)
            for block in range(cc.h_blocks):
                for slot in range(cc.slots_per_block):
                    keys.add(_row_key(stream, rnd, pair, arm, block, slot))
    return keys


def complete_a7_round_count(rows: dict[str, dict], cc: A7CollectionConfig) -> int:
    """Consecutive complete rounds from 0 — GRID-based, the A6 form: a
    round is complete iff its committed key set EQUALS the expected grid.
    A phantom row outside its round's grid refuses IMMEDIATELY in ANY
    round, not just at the first incomplete one (round 23, DeepSeek/Grok:
    the A6 form let a phantom beyond the prefix lurk until its round
    completed — fail-closed eventually, but late)."""
    by_round: dict[int, set[str]] = {}
    for key, d in rows.items():
        by_round.setdefault(d["round"], set()).add(key)
    for rnd, got in by_round.items():
        extra = got - _a7_round_keys(rnd, cc)
        if extra:
            raise InstrumentRefusal(
                f"round {rnd}: {len(extra)} row(s) outside the expected grid — "
                "corrupted ledger; refusing"
            )
    n = 0
    while by_round.get(n, set()) == _a7_round_keys(n, cc):
        n += 1
    return n


def has_partial_a7_round(rows: dict[str, dict], rnd: int) -> bool:
    """Any committed rows carrying round ``rnd``? (The driver calls this
    with rnd = the complete-round count, where it means 'partial'; for a
    complete round it is trivially True.)"""
    return any(d["round"] == rnd for d in rows.values())


def _canonical_row_json(d: dict) -> str:
    return json.dumps(d, sort_keys=True, separators=(",", ":"))


def a7_round_digest(rows: dict[str, dict], rnd: int, cc: A7CollectionConfig) -> str:
    """Canonical content digest of one round's committed rows in grid
    order — what a fidelity marker CERTIFIES (timestamps stripped: they
    are not content)."""
    h = hashlib.blake2b(digest_size=16)
    for stream in A7_STREAMS:
        for cidx in range(cc.k_pairs * 2):
            pair, arm = unit_map(cidx, k_pairs=cc.k_pairs)
            for block in range(cc.h_blocks):
                for slot in range(cc.slots_per_block):
                    d = dict(rows[_row_key(stream, rnd, pair, arm, block, slot)])
                    d.pop("ts", None)
                    h.update(_canonical_row_json(d).encode())
    return h.hexdigest()


def audit_a7_fed_history(rows: dict[str, dict], cc: A7CollectionConfig, rnd: int) -> None:
    """Seal-time channel audit, ALL three streams (subsumes A6's donor
    audit): rebuild every trajectory's attempt list from the committed
    rows in slot order, recompute the condition-specific rendering — for
    a_null re-deriving the donor reveal from the committed donor rows plus
    the seed-derived permutations — and require every recorded
    fed_history_hash to match. Wrong donor material, permutation drift, or
    a spliced/edited history refuses."""
    n_units = cc.k_pairs * 2
    slots_per_traj = cc.h_blocks * cc.slots_per_block
    for stream in A7_STREAMS:
        for cidx in range(n_units):
            pair, arm = unit_map(cidx, k_pairs=cc.k_pairs)
            anull_reveals = None
            try:
                if stream == "a_null":
                    donor_index = DONOR_SHIFT(cidx, n_units)
                    dpair, darm = unit_map(donor_index, k_pairs=cc.k_pairs)
                    donor_rows = [
                        rows[_row_key("f", rnd, dpair, darm, b, s)]
                        for b in range(cc.h_blocks)
                        for s in range(cc.slots_per_block)
                    ]
                    donor_keys = donor_token_keys(donor_rows)
                    cell_perms = []
                    for b in range(cc.h_blocks):
                        prng = random.Random(
                            collection_seed(cc.master_seed, "a7-perm", rnd, cidx, b)
                        )
                        perm = list(range(cc.slots_per_block))
                        prng.shuffle(perm)
                        cell_perms.append(perm)
                    anull_reveals, overflow = anull_token_lists(
                        donor_keys,
                        cell_perms,
                        h_blocks=cc.h_blocks,
                        slots_per_block=cc.slots_per_block,
                        own_attempt_counts=list(range(slots_per_traj)),
                    )
                    if overflow:
                        # collection refused any overflow, so a nonzero
                        # recompute means donor corruption (round 23)
                        raise InstrumentRefusal(
                            f"a_null unit {cidx}: audit recomputed token overflow "
                            f"{overflow} — donor material corrupted; refusing"
                        )
                attempts: list[tuple[dict | None, str]] = []
                slot_no = -1
                for block in range(cc.h_blocks):
                    for slot in range(cc.slots_per_block):
                        slot_no += 1
                        row = rows[_row_key(stream, rnd, pair, arm, block, slot)]
                        reveal = anull_reveals[slot_no] if anull_reveals is not None else None
                        lines = _render_lines(attempts, stream, reveal)
                        if row.get("fed_history_hash") != _payload_hash(lines):
                            raise InstrumentRefusal(
                                f"{stream} unit {cidx} slot {block}/{slot}: recorded "
                                "fed_history_hash does not match the recomputed "
                                "rendering — channel drift or edited history; refusing"
                            )
                        attempts.append(_attempt_from_row(row))
            except KeyError as exc:
                raise InstrumentRefusal(
                    f"{stream} unit {cidx}: round {rnd} is missing committed "
                    f"row {exc} — audit requires a complete round"
                ) from None


def verify_a7_round_fidelity(
    rnd: int,
    geom,
    cc: A7CollectionConfig,
    *,
    batch_builder,
) -> str:
    """The frozen pipeline as fidelity oracle: replay every trajectory's
    persisted params through the t-family ladder rebuild against the
    round's OWN per-(unit, block) worlds and require EXACT status, score,
    params, fed_token, and slot-identity equality (same worlds ⇒
    bitwise-identical scores — unlike the replicate engine's fresh-world
    class-based contract). For an ERROR-bearing trajectory the complete
    blocks BEFORE the first error are still replayed (round 23: a wholly
    skipped trajectory left its rows un-oracled); the error block itself
    is unreplayable — those rows are covered by the fed-history audit and
    the digest, and the driver refuses marker-mismatch rounds outright.

    Returns the digest of the EXACT ledger snapshot verified (round 23,
    OpenAI: verification and its marker must be inseparable — the caller
    marks THIS value, never a separately loaded snapshot). Any divergence
    raises :class:`InstrumentRefusal`."""
    from sibyl.research.rsi_experiment.a7_replicates import A7ReplayGenerator
    from sibyl.research.rsi_experiment.runner import PairState, run_a7_block
    from sibyl.research.rsi_experiment.state import Arm, ExperimentConfig

    ledger = A7CorpusLedger(cc.ledger_path)
    rows = ledger.load()
    config = ExperimentConfig(
        k_pairs=cc.k_pairs,
        h_blocks=cc.h_blocks,
        slots_per_block=cc.slots_per_block,
        master_seed=cc.master_seed,
    )
    n_units = cc.k_pairs * 2
    for stream in A7_STREAMS:
        for cidx in range(n_units):
            pair_id, arm_pos = unit_map(cidx, k_pairs=cc.k_pairs)
            try:
                traj = [
                    rows[_row_key(stream, rnd, pair_id, arm_pos, b, s)]
                    for b in range(cc.h_blocks)
                    for s in range(cc.slots_per_block)
                ]
            except KeyError as exc:
                raise InstrumentRefusal(
                    f"{stream} unit {cidx}: round {rnd} is missing committed "
                    f"row {exc} — fidelity requires a complete round"
                ) from None
            n_blocks = cc.h_blocks
            if any(r["status"] == SlotStatus.ERROR.value for r in traj):
                first_err = min(r["block"] for r in traj if r["status"] == SlotStatus.ERROR.value)
                n_blocks = first_err  # replay only the pre-error blocks
                traj = traj[: n_blocks * cc.slots_per_block]
                if n_blocks == 0:
                    continue
            pair = PairState.create(
                0, A7ReplayGenerator(geom, traj), A7ReplayGenerator(geom, traj), config
            )
            for block in range(n_blocks):
                seed = world_seed_a7(cc.master_seed, rnd=rnd, cidx=cidx, block=block)
                gate = FrozenGate(batch_builder(seed))
                run_a7_block(pair, block, gate, config)
            for arm in (Arm.ADAPTIVE, Arm.FROZEN):
                replayed = [
                    r
                    for b in sorted((b for b in pair.blocks if b.arm is arm), key=lambda b: b.block)
                    for r in b.records
                ]
                if len(replayed) != len(traj):
                    raise InstrumentRefusal(
                        f"{stream} unit {cidx}: replayed {len(replayed)} slots vs "
                        f"{len(traj)} recorded — fidelity violated; refusing"
                    )
                for rec, row in zip(replayed, traj, strict=True):
                    same = (
                        (rec.slot.block, rec.slot.slot_index) == (row["block"], row["slot"])
                        and rec.status.value == row["status"]
                        and rec.score_s_bits == row.get("score_s_bits")
                        and rec.params == row.get("params")
                        and rec.fed_token == row.get("fed_token")
                    )
                    if not same:
                        raise InstrumentRefusal(
                            f"{stream} unit {cidx} slot {row['block']}/{row['slot']}: "
                            f"replay under the round's OWN world produced "
                            f"({rec.status.value!r}, {rec.score_s_bits!r}, "
                            f"{rec.fed_token!r}) vs recorded ({row['status']!r}, "
                            f"{row.get('score_s_bits')!r}, {row.get('fed_token')!r}) "
                            "— fidelity violated; refusing"
                        )
    return a7_round_digest(rows, rnd, cc)


def seal_a7_corpus(
    cc: A7CollectionConfig,
    seal_path: Path,
    *,
    verified: dict[int, str],
) -> tuple[int, str]:
    """Write the POST-HEAL sealed snapshot the strict A7 loader consumes:
    the healed last-wins view filtered to COMPLETE rounds only, in grid
    order. Every sealed round must be fidelity-verified AND its current
    content digest must equal the certified one; the fed-history audit
    runs per round. Returns ``(complete_rounds, snapshot_sha256)``."""
    ledger = A7CorpusLedger(cc.ledger_path)
    rows = ledger.load()
    n = complete_a7_round_count(rows, cc)
    if n == 0:
        raise InstrumentRefusal("no complete round to seal")
    for rnd in range(n):
        if rnd not in verified:
            raise InstrumentRefusal(
                f"round {rnd} is row-complete but not fidelity-verified — refusing to seal"
            )
        if verified[rnd] != a7_round_digest(rows, rnd, cc):
            raise InstrumentRefusal(
                f"round {rnd}: content changed since fidelity verification — refusing to seal"
            )
        audit_a7_fed_history(rows, cc, rnd)
    seal_path = Path(seal_path)
    seal_path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for rnd in range(n):
        for stream in A7_STREAMS:
            for cidx in range(cc.k_pairs * 2):
                pair, arm = unit_map(cidx, k_pairs=cc.k_pairs)
                for block in range(cc.h_blocks):
                    for slot in range(cc.slots_per_block):
                        # canonical encoding: the snapshot sha must be
                        # reproducible from content alone, never from dict
                        # insertion order (round 23, GLM)
                        lines.append(
                            _canonical_row_json(rows[_row_key(stream, rnd, pair, arm, block, slot)])
                        )
    payload = "\n".join(lines) + "\n"
    # atomic + durable: a torn seal must never exist under the final name
    # (round 23, Grok) — the strict loader would refuse it, but a freeze
    # artifact should not rely on downstream refusal for its own integrity
    tmp = seal_path.with_suffix(seal_path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, seal_path)
    return n, hashlib.sha256(payload.encode()).hexdigest()
