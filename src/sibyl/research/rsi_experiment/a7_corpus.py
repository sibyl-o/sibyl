"""A7 sealed-corpus loader — strict, three-stream, sufficiency-facing.

The A7 analog of the A6 :class:`corpus.Corpus` (byte-untouched for its
lineage): loads a SEALED A7 snapshot, refuses structural defects
(cardinality, contiguity, schema, PASS-as-status), and exposes the same
duck-typed statistics surface the sufficiency forms consume —
``composition_rates`` / ``per_round_rates`` / ``model_ids`` /
``instrument_shas`` — plus the A7-specific measurement-pass and
saturation queries.
"""

from __future__ import annotations

import json

from sibyl.research.rsi_experiment.a7_collector import (
    A7_STREAMS,
    A7_TERMINAL_STATUSES,
    a7_row_valid,
)
from sibyl.research.rsi_experiment.state import SlotStatus

#: the A7 ITT composition classes — the three INELIGIBLE_* statuses group
#: as one class; PASS does not exist (§2.2: a measurement-layer predicate)
A7_COMPOSITION_CLASSES = (
    "gated_scored",
    "abstained",
    "duplicate",
    "invalid_artifact",
    "ineligible",
    "error",
)

_INELIGIBLE = {
    SlotStatus.INELIGIBLE_IDENTITY.value,
    SlotStatus.INELIGIBLE_TAIL_FLOOR.value,
    SlotStatus.INELIGIBLE_PROXIMITY.value,
}


class A7CorpusError(RuntimeError):
    """The sealed snapshot violates the frozen A7 corpus contract."""


def _cls(status: str) -> str:
    return "ineligible" if status in _INELIGIBLE else status


class A7Corpus:
    """Strict in-memory view over a sealed A7 snapshot."""

    def __init__(self, rows: list[dict], *, k_pairs: int, h_blocks: int, slots_per_block: int):
        self.rows = rows
        self.k_pairs = k_pairs
        self.h_blocks = h_blocks
        self.slots_per_block = slots_per_block
        self._validate()

    @classmethod
    def load(
        cls,
        path: str,
        *,
        k_pairs: int,
        h_blocks: int,
        slots_per_block: int,
        expected_rounds: int | None = None,
    ) -> A7Corpus:
        """``expected_rounds`` (round 17, Kimi): the caller's own round
        accounting — a sealed file truncated to fewer (still-contiguous)
        rounds must refuse, not silently load a friendlier corpus."""
        rows: list[dict] = []
        for ln, line in enumerate(open(path, encoding="utf-8").read().splitlines(), 1):
            line = line.strip()
            if not line:
                raise A7CorpusError(f"line {ln}: blank line in a sealed snapshot")
            try:
                d = json.loads(line)
            except ValueError as exc:
                raise A7CorpusError(f"line {ln}: unparseable — {exc}") from None
            if d.get("status") not in A7_TERMINAL_STATUSES:
                raise A7CorpusError(f"line {ln}: status {d.get('status')!r} not A7-terminal")
            if not a7_row_valid(d):
                raise A7CorpusError(f"line {ln}: row fails A7 conformance")
            rows.append(d)
        corpus = cls(rows, k_pairs=k_pairs, h_blocks=h_blocks, slots_per_block=slots_per_block)
        if expected_rounds is not None and corpus.n_rounds != expected_rounds:
            raise A7CorpusError(
                f"snapshot holds {corpus.n_rounds} rounds, caller expected {expected_rounds}"
            )
        return corpus

    # ---------------- structure -------------------------------------------

    def _validate(self) -> None:
        """Round 17 (six legs convergent): the observed key set must equal
        the FULL Cartesian grid — one set-equality check subsumes
        cardinality, duplicates, coordinate domains, stream multiplicity,
        and cross-round drift (a subset of a finite set with equal
        cardinality is the set). The redundant identities each row carries
        (pair/arm, world_block_id) are re-derived and must match."""
        from sibyl.research.rsi_experiment.a7_collector import world_block_id
        from sibyl.research.rsi_experiment.collector import unit_map

        if not self.rows:
            raise A7CorpusError("empty snapshot")
        n_units = self.k_pairs * 2
        rounds = sorted({r["round"] for r in self.rows})
        if rounds != list(range(len(rounds))):
            raise A7CorpusError(f"rounds not contiguous from 0: {rounds}")
        observed = {
            (r["stream"], r["round"], r["collection_index"], r["block"], r["slot"])
            for r in self.rows
        }
        expected = {
            (stream, rnd, cidx, block, slot)
            for stream in A7_STREAMS
            for rnd in rounds
            for cidx in range(n_units)
            for block in range(self.h_blocks)
            for slot in range(self.slots_per_block)
        }
        if observed != expected or len(self.rows) != len(expected):
            missing = sorted(expected - observed)[:3]
            extra = sorted(observed - expected)[:3]
            raise A7CorpusError(
                f"snapshot is not the exact collection grid — "
                f"missing e.g. {missing}, foreign e.g. {extra}, "
                f"rows {len(self.rows)} vs grid {len(expected)}"
            )
        for r in self.rows:
            want_pair, want_arm = unit_map(r["collection_index"], k_pairs=self.k_pairs)
            if (r["pair"], r["arm"]) != (want_pair, want_arm):
                raise A7CorpusError(
                    f"unit identity drift: cidx {r['collection_index']} claims "
                    f"({r['pair']}, {r['arm']}), unit_map says ({want_pair}, {want_arm})"
                )
            want_wid = world_block_id(rnd=r["round"], cidx=r["collection_index"], block=r["block"])
            if r["world_block_id"] != want_wid:
                raise A7CorpusError(
                    f"world identity drift: row claims {r['world_block_id']!r}, "
                    f"canonical is {want_wid!r}"
                )

    @property
    def n_rounds(self) -> int:
        return len({r["round"] for r in self.rows})

    # ---------------- statistics (duck-typing the A6 surface) --------------

    def _stream_rows(self, stream: str) -> list[dict]:
        return [r for r in self.rows if r["stream"] == stream]

    def gated_count(self, stream: str) -> int:
        return sum(
            1 for r in self._stream_rows(stream) if r["status"] == SlotStatus.GATED_SCORED.value
        )

    def trajectory_count(self, stream: str) -> int:
        return len({(r["round"], r["collection_index"]) for r in self._stream_rows(stream)})

    def unique_triples(self, *, decimals: int = 6) -> int:
        """Round 18 (Kimi): the identity DELEGATES to canonical_key — the
        round-13 single-source contract; a locally re-implemented rounding
        would be the same second-source defect class as a copied
        _strictly_monotone. ``decimals`` other than 6 refuses (the A7
        identity is the 6-decimal canonical key, not a parameter)."""
        from sibyl.research.rsi_experiment.a7_channel import canonical_key

        if decimals != 6:
            raise ValueError("A7 proposal identity is the 6-decimal canonical key")
        seen = set()
        for r in self.rows:
            p = r.get("params")
            if p:
                seen.add(canonical_key(p))
        return len(seen)

    def composition_rates(self, stream: str, *, collection_parity: int) -> dict[str, float]:
        rows = [
            r for r in self._stream_rows(stream) if r["collection_index"] % 2 == collection_parity
        ]
        n = len(rows) or 1
        return {
            c: sum(1 for r in rows if _cls(r["status"]) == c) / n for c in A7_COMPOSITION_CLASSES
        }

    def per_round_rates(self, stream: str) -> dict[str, list[float]]:
        out: dict[str, list[float]] = {c: [] for c in A7_COMPOSITION_CLASSES}
        for rnd in range(self.n_rounds):
            rows = [r for r in self._stream_rows(stream) if r["round"] == rnd]
            n = len(rows) or 1
            for c in A7_COMPOSITION_CLASSES:
                out[c].append(sum(1 for r in rows if _cls(r["status"]) == c) / n)
        return out

    def model_ids(self) -> set[str]:
        return {r["model_id"] for r in self.rows}

    def instrument_shas(self) -> set[str]:
        return {r["instrument_sha"] for r in self.rows}

    # ---------------- A7-specific queries ----------------------------------

    def measurement_passes(self, stream: str, *, bar_m_bits: float) -> int:
        """PASS is a measurement-layer predicate: gated rows with S > bar."""
        return sum(
            1
            for r in self._stream_rows(stream)
            if r["status"] == SlotStatus.GATED_SCORED.value
            and float(r["score_s_bits"]) > bar_m_bits
        )

    def share(self, stream: str, cls_name: str) -> float:
        rows = self._stream_rows(stream)
        n = len(rows) or 1
        return sum(1 for r in rows if _cls(r["status"]) == cls_name) / n
