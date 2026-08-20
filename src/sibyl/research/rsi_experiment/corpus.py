"""A6 calibration-corpus schema and loader (§2.1 of the amendment).

The corpus a derivation consumes is a SEALED snapshot: the loader is
strict — a malformed line, a missing slot, or a gated row without its
parameter triple is a :class:`CorpusError`, never a heal (the collector's
live ledger owns torn-tail healing; this file is the post-heal, sealed
artifact the §2.7 firewall hashes).

Unit identity: ``(round, pair, arm)`` — one 40-slot (pair × arm)
trajectory per STREAM per unit. The two streams of one unit are
pair-mates (they share world draws by construction, §2.1) — the donor
derangement recorded on A-null rows is feedback sourcing only and is
never a pairing relationship.
"""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from dataclasses import dataclass

from sibyl.research.rsi_experiment.nulls import file_sha256
from sibyl.research.rsi_experiment.state import SlotStatus

__all__ = [
    "CORPUS_SCHEMA_VERSION",
    "Corpus",
    "CorpusError",
    "CorpusRow",
    "GATED_STATUSES",
    "PARAM_STATUSES",
]

CORPUS_SCHEMA_VERSION = 1

STREAMS = ("f", "a_null")

#: statuses whose slot was evaluated by the frozen gate (A6 Terminology:
#: "gated" = gate-FAIL + pass; duplicates, abstentions, invalid artifacts,
#: and eligibility rejections never reach the gate verdict)
GATED_STATUSES = frozenset({SlotStatus.PASS.value, SlotStatus.FAIL.value})

#: statuses whose row MUST carry the parameter triple (the proposal was
#: generated — replay rebuilds it through the shared ladder path)
PARAM_STATUSES = frozenset(
    {
        SlotStatus.PASS.value,
        SlotStatus.FAIL.value,
        SlotStatus.DUPLICATE.value,
        SlotStatus.INELIGIBLE_IDENTITY.value,
        SlotStatus.INELIGIBLE_TAIL_FLOOR.value,
    }
)

#: the five ITT composition classes the §2.4(b) stability bands cover
COMPOSITION_CLASSES = (
    SlotStatus.DUPLICATE.value,
    SlotStatus.ABSTAINED.value,
    SlotStatus.FAIL.value,
    SlotStatus.INVALID_ARTIFACT.value,
    SlotStatus.PASS.value,
)


class CorpusError(RuntimeError):
    """The sealed corpus is malformed or incomplete — refuse derivation."""


@dataclass(frozen=True)
class CorpusRow:
    """One collection call — the frozen row schema (plan C1)."""

    stream: str
    round_index: int
    pair_id: int
    arm: str  # arm POSITION within the unit: "A" | "F"
    collection_index: int  # per-stream, per-round trajectory collection order
    block: int
    slot: int
    status: str  # full ITT SlotStatus value at COLLECTION time
    params: dict | None  # {"nu","scale_mult","shift_sd"} when generated
    invalid_text: str | None
    verdict_class: str | None
    fingerprint: str | None
    gate_seed: int | None
    donor_index: int | None  # A-null only: donor unit collection index
    cell_permutation: list[int] | None  # A-null only: within-cell permutation
    fed_history_hash: str | None
    payload_hash: str | None
    model_id: str
    instrument_sha: str
    envelope: dict | None
    ts: str

    @classmethod
    def from_dict(cls, d: dict) -> CorpusRow:
        try:
            if int(d["schema_version"]) != CORPUS_SCHEMA_VERSION:
                raise CorpusError(
                    f"schema_version {d['schema_version']} != {CORPUS_SCHEMA_VERSION}"
                )
            if d["stream"] not in STREAMS:
                raise CorpusError(f"unknown stream {d['stream']!r}")
            if d["arm"] not in ("A", "F"):
                raise CorpusError(f"unknown arm {d['arm']!r}")
            status = str(d["status"])
            if not SlotStatus(status).terminal:
                raise CorpusError(f"non-terminal status {status!r} in a sealed corpus")
            params = d.get("params")
            if status in PARAM_STATUSES:
                if not params:
                    raise CorpusError(
                        f"gated/param-bearing status {status!r} without params "
                        f"(stream={d['stream']} round={d['round']} pair={d['pair']})"
                    )
                for key in ("nu", "scale_mult", "shift_sd"):
                    if key not in params:
                        raise CorpusError(f"params missing {key!r} on status {status!r}")
                    v = float(params[key])
                    if not math.isfinite(v):
                        raise CorpusError(f"non-finite params[{key!r}]={v!r}")
            elif params:
                raise CorpusError(
                    f"params present on non-param status {status!r} — a proposal "
                    "that was never generated cannot carry parameters"
                )
            if int(d["collection_index"]) < 0:
                raise CorpusError(f"negative collection_index {d['collection_index']}")
            return cls(
                stream=str(d["stream"]),
                round_index=int(d["round"]),
                pair_id=int(d["pair"]),
                arm=str(d["arm"]),
                collection_index=int(d["collection_index"]),
                block=int(d["block"]),
                slot=int(d["slot"]),
                status=status,
                params=dict(params) if params else None,
                invalid_text=d.get("invalid_text"),
                verdict_class=d.get("verdict_class"),
                fingerprint=d.get("fingerprint"),
                gate_seed=d.get("gate_seed"),
                donor_index=d.get("donor_index"),
                cell_permutation=list(d["cell_permutation"]) if d.get("cell_permutation") else None,
                fed_history_hash=d.get("fed_history_hash"),
                payload_hash=d.get("payload_hash"),
                model_id=str(d["model_id"]),
                instrument_sha=str(d["instrument_sha"]),
                envelope=dict(d["envelope"]) if d.get("envelope") else None,
                ts=str(d.get("ts", "")),
            )
        except CorpusError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise CorpusError(f"malformed corpus row: {exc}") from exc

    def to_dict(self) -> dict:
        return {
            "schema_version": CORPUS_SCHEMA_VERSION,
            "stream": self.stream,
            "round": self.round_index,
            "pair": self.pair_id,
            "arm": self.arm,
            "collection_index": self.collection_index,
            "block": self.block,
            "slot": self.slot,
            "status": self.status,
            "params": self.params,
            "invalid_text": self.invalid_text,
            "verdict_class": self.verdict_class,
            "fingerprint": self.fingerprint,
            "gate_seed": self.gate_seed,
            "donor_index": self.donor_index,
            "cell_permutation": self.cell_permutation,
            "fed_history_hash": self.fed_history_hash,
            "payload_hash": self.payload_hash,
            "model_id": self.model_id,
            "instrument_sha": self.instrument_sha,
            "envelope": self.envelope,
            "ts": self.ts,
        }

    def triple(self, *, decimals: int = 6) -> tuple[float, float, float] | None:
        """The rounded unique-parameter identity used by the §2.4(a) floor
        and the §2.4(e) concentration attribution."""
        if not self.params:
            return None
        return (
            round(float(self.params["nu"]), decimals),
            round(float(self.params["scale_mult"]), decimals),
            round(float(self.params["shift_sd"]), decimals),
        )


Unit = tuple[int, int, str]  # (round, pair, arm)


class Corpus:
    """The sealed calibration corpus, validated at load."""

    def __init__(
        self,
        rows: list[CorpusRow],
        *,
        k_pairs: int,
        h_blocks: int,
        slots_per_block: int,
        snapshot_sha256: str,
    ) -> None:
        self.k_pairs = k_pairs
        self.h_blocks = h_blocks
        self.slots_per_block = slots_per_block
        self.snapshot_sha256 = snapshot_sha256
        self._by_key: dict[tuple, CorpusRow] = {}
        rounds: set[int] = set()
        for r in rows:
            # no phantom rows: a coordinate outside the declared grid would be
            # invisible to trajectory()/pool_units() but counted by every
            # collection-basis statistic — refuse, never absorb
            if not (0 <= r.pair_id < k_pairs):
                raise CorpusError(f"pair_id {r.pair_id} outside [0, {k_pairs})")
            if not (0 <= r.block < h_blocks):
                raise CorpusError(f"block {r.block} outside [0, {h_blocks})")
            if not (0 <= r.slot < slots_per_block):
                raise CorpusError(f"slot {r.slot} outside [0, {slots_per_block})")
            key = (r.stream, r.round_index, r.pair_id, r.arm, r.block, r.slot)
            if key in self._by_key:
                raise CorpusError(f"duplicate corpus row for {key}")
            self._by_key[key] = r
            rounds.add(r.round_index)
        self.rounds: tuple[int, ...] = tuple(sorted(rounds))
        if not self.rounds:
            raise CorpusError("empty corpus")
        if self.rounds != tuple(range(len(self.rounds))):
            raise CorpusError(f"rounds are not contiguous from 0: {self.rounds}")
        # completeness: every (stream, round, pair, arm, block, slot) present
        missing = 0
        for stream in STREAMS:
            for rnd in self.rounds:
                for pair in range(k_pairs):
                    for arm in ("A", "F"):
                        for block in range(h_blocks):
                            for slot in range(slots_per_block):
                                if (stream, rnd, pair, arm, block, slot) not in self._by_key:
                                    missing += 1
        if missing:
            raise CorpusError(f"incomplete corpus: {missing} slot(s) missing")
        expected = 2 * len(self.rounds) * k_pairs * 2 * h_blocks * slots_per_block
        if len(self._by_key) != expected:
            raise CorpusError(
                f"corpus contains {len(self._by_key) - expected} row(s) outside the expected grid"
            )
        # one collection_index per trajectory — the §2.4(b) split axis is a
        # property of the trajectory, not of individual rows
        cidx: dict[tuple, int] = {}
        for r in self._by_key.values():
            tkey = (r.stream, r.round_index, r.pair_id, r.arm)
            prior = cidx.setdefault(tkey, r.collection_index)
            if prior != r.collection_index:
                raise CorpusError(
                    f"inconsistent collection_index within trajectory {tkey}: "
                    f"{prior} vs {r.collection_index}"
                )
        # ERROR-bearing units: excluded from the replicate pool (A6 — the
        # only permitted exclusion is logged machinery failure), counted
        self._error_units: set[Unit] = set()
        for r in self._by_key.values():
            if r.status == SlotStatus.ERROR.value:
                self._error_units.add((r.round_index, r.pair_id, r.arm))

    # ------------------------------------------------------------ loading

    @classmethod
    def load(cls, path: str, *, k_pairs: int, h_blocks: int, slots_per_block: int) -> Corpus:
        rows: list[CorpusRow] = []
        with open(path, encoding="utf-8") as f:
            for lineno, line in enumerate(f, 1):
                if not line.strip():
                    raise CorpusError(
                        f"blank line {lineno} — a sealed snapshot holds exactly "
                        "one JSON object per line; re-seal from the ledger"
                    )
                try:
                    d = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise CorpusError(
                        f"malformed corpus line {lineno}: {exc} — a sealed "
                        "snapshot is never healed; re-seal from the ledger"
                    ) from exc
                rows.append(CorpusRow.from_dict(d))
        return cls(
            rows,
            k_pairs=k_pairs,
            h_blocks=h_blocks,
            slots_per_block=slots_per_block,
            snapshot_sha256=file_sha256(path),
        )

    # ------------------------------------------------------------ accessors

    @property
    def n_rounds(self) -> int:
        return len(self.rounds)

    @property
    def excluded_unit_count(self) -> int:
        return len(self._error_units)

    def trajectory(self, stream: str, rnd: int, pair: int, arm: str) -> list[CorpusRow]:
        """One stream's 40-slot trajectory for a unit, in slot order."""
        return [
            self._by_key[(stream, rnd, pair, arm, block, slot)]
            for block in range(self.h_blocks)
            for slot in range(self.slots_per_block)
        ]

    def all_units(self) -> list[Unit]:
        return [
            (rnd, pair, arm)
            for rnd in self.rounds
            for pair in range(self.k_pairs)
            for arm in ("A", "F")
        ]

    def pool_units(self, *, rounds: tuple[int, ...] | None = None) -> list[Unit]:
        """Replicate-pool units: every collected unit EXCEPT those containing
        a logged machinery failure (an ERROR-class slot in either stream)."""
        selected = self.rounds if rounds is None else rounds
        return [u for u in self.all_units() if u[0] in selected and u not in self._error_units]

    def trajectory_count(self, stream: str) -> int:
        """POOL-basis per-stream trajectory count: each pool unit contributes
        one trajectory to each stream. ERROR-bearing units are excluded — the
        §2.4(a) floor must certify the population the replicates resample,
        not a superset (PR #1928 review, OpenAI/GLM/Kimi convergent)."""
        del stream  # both streams are complete by construction
        return len(self.pool_units())

    # ------------------------------------------------------------ counts
    # ALL statistics are POOL-basis: rows of ERROR-bearing units are excluded
    # so §2.4/§2.5 floors describe exactly the resampled population.

    def _rows(self, stream: str | None = None):
        for r in self._by_key.values():
            if (r.round_index, r.pair_id, r.arm) in self._error_units:
                continue
            if stream is None or r.stream == stream:
                yield r

    def _pool_row_count(self) -> int:
        return sum(1 for _ in self._rows())

    def collection_passes(self, stream: str | None = None) -> int:
        """COLLECTION-basis gate passes over POOL units — the §2.5 viability
        object."""
        return sum(1 for r in self._rows(stream) if r.status == SlotStatus.PASS.value)

    def gated_count(self, stream: str | None = None) -> int:
        return sum(1 for r in self._rows(stream) if r.status in GATED_STATUSES)

    def gated_fraction(self) -> float:
        return self.gated_count() / max(1, self._pool_row_count())

    def unique_triples(self, *, decimals: int = 6) -> int:
        return len({t for r in self._rows() if (t := r.triple(decimals=decimals))})

    def composition_rates(
        self,
        stream: str,
        *,
        rounds: tuple[int, ...] | None = None,
        collection_parity: int | None = None,
    ) -> dict[str, float]:
        """Per-class rates over the five §2.4(b) composition classes, with
        optional round and even/odd collection-index restriction."""
        counts: Counter[str] = Counter()
        total = 0
        for r in self._rows(stream):
            if rounds is not None and r.round_index not in rounds:
                continue
            if collection_parity is not None and r.collection_index % 2 != collection_parity:
                continue
            counts[r.status] += 1
            total += 1
        return {c: counts.get(c, 0) / max(1, total) for c in COMPOSITION_CLASSES}

    def per_round_rates(self, stream: str) -> dict[str, list[float]]:
        """class → per-round rate series (the §2.4(b) monotone-trend input)."""
        out: dict[str, list[float]] = defaultdict(list)
        for rnd in self.rounds:
            rates = self.composition_rates(stream, rounds=(rnd,))
            for c in COMPOSITION_CLASSES:
                out[c].append(rates[c])
        return dict(out)

    def model_ids(self) -> set[str]:
        return {r.model_id for r in self._by_key.values()}

    def instrument_shas(self) -> set[str]:
        return {r.instrument_sha for r in self._by_key.values()}
