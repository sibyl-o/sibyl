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
    def load(cls, path: str, *, k_pairs: int, h_blocks: int, slots_per_block: int) -> A7Corpus:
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
        return cls(rows, k_pairs=k_pairs, h_blocks=h_blocks, slots_per_block=slots_per_block)

    # ---------------- structure -------------------------------------------

    def _validate(self) -> None:
        n_units = self.k_pairs * 2
        slots = self.h_blocks * self.slots_per_block
        rounds = sorted({r["round"] for r in self.rows})
        if rounds != list(range(len(rounds))):
            raise A7CorpusError(f"rounds not contiguous from 0: {rounds}")
        seen: set[tuple] = set()
        for r in self.rows:
            key = (r["stream"], r["round"], r["collection_index"], r["block"], r["slot"])
            if key in seen:
                raise A7CorpusError(f"duplicate slot {key}")
            seen.add(key)
        expected = len(rounds) * len(A7_STREAMS) * n_units * slots
        if len(self.rows) != expected:
            raise A7CorpusError(
                f"cardinality {len(self.rows)} != expected {expected} "
                f"({len(rounds)} rounds × {len(A7_STREAMS)} streams × "
                f"{n_units} units × {slots} slots)"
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
        seen = set()
        for r in self.rows:
            p = r.get("params")
            if p:
                seen.add(
                    tuple(round(float(p[k]), decimals) for k in ("nu", "scale_mult", "shift_sd"))
                )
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
