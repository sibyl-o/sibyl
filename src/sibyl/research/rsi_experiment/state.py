"""Experiment state: slots, blocks, trajectories, and the frozen configuration.

The ITT rule lives in the TYPES: a :class:`ProposalSlot` is created BEFORE any
generation happens, and every terminal status except ``PASS`` counts as a
non-pass in the denominator. There is no way to represent "this proposal
didn't count" — which is the point.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from enum import StrEnum


class Arm(StrEnum):
    """A = adaptive (receives verdict-class feedback), F = frozen (never)."""

    ADAPTIVE = "A"
    FROZEN = "F"


class SlotStatus(StrEnum):
    """Terminal states of an assigned proposal slot — the ITT taxonomy.

    Everything except PASS is a non-pass (pre-reg A1-5): abstentions, invalid
    artifacts, eligibility failures, timeouts, errors, and gate FAILs all sit
    in the denominator. ``PENDING`` is the only non-terminal state.
    """

    PENDING = "pending"
    PASS = "pass"
    FAIL = "fail"
    INELIGIBLE_IDENTITY = "ineligible_identity"  # numeric-identity guard
    INELIGIBLE_TAIL_FLOOR = "ineligible_tail_floor"  # frozen tail envelope
    INVALID_ARTIFACT = "invalid_artifact"  # unparseable / out-of-space proposal
    ABSTAINED = "abstained"  # generator declined the slot
    DUPLICATE = "duplicate"  # replayed artifact — in the denominator, never a pass
    ERROR = "error"  # generator or gate raised; never silently retried

    @property
    def is_pass(self) -> bool:
        return self is SlotStatus.PASS

    @property
    def terminal(self) -> bool:
        return self is not SlotStatus.PENDING


@dataclass(frozen=True)
class ProposalSlot:
    """One assigned opportunity to propose — created BEFORE generation (ITT)."""

    pair_id: int
    arm: Arm
    block: int
    slot_index: int

    @property
    def key(self) -> str:
        return f"p{self.pair_id}-{self.arm.value}-b{self.block}-s{self.slot_index}"


@dataclass
class SlotRecord:
    """A slot plus everything that happened to it. Append-only in spirit:
    ``status`` moves PENDING -> terminal exactly once."""

    slot: ProposalSlot
    status: SlotStatus = SlotStatus.PENDING
    verdict_class: str | None = None  # the ONLY thing A's feedback may carry
    proposal_taxonomy: str | None = None  # family-swap / shrink / mean-shift / ...
    min_leg_lb: float | None = None  # recorded, NEVER fed back to A
    per_event_deltas: list[float] | None = None  # crit-3 grain (frozen: per-EVENT)
    detail: str = ""

    def finalize(
        self, status: SlotStatus, *, verdict_class: str | None = None, detail: str = ""
    ) -> None:
        if self.status is not SlotStatus.PENDING:
            raise RuntimeError(f"slot {self.slot.key} already terminal: {self.status}")
        if not status.terminal:
            raise ValueError("finalize requires a terminal status")
        self.status = status
        self.verdict_class = verdict_class
        self.detail = detail


@dataclass
class BlockResult:
    """One arm's one block: the ITT pass fraction and its parts."""

    pair_id: int
    arm: Arm
    block: int
    records: list[SlotRecord] = field(default_factory=list)

    @property
    def n_slots(self) -> int:
        return len(self.records)

    @property
    def n_pass(self) -> int:
        return sum(1 for r in self.records if r.status.is_pass)

    @property
    def pass_fraction(self) -> float:
        """Gate-passes per ASSIGNED slot — the pre-registered primary unit.

        RAISES on a non-terminal record: a PENDING slot inside a block that
        reaches any statistic is a silently-corrupted denominator (panel
        R1-harness, three legs independently)."""
        if any(r.status is SlotStatus.PENDING for r in self.records):
            raise RuntimeError("non-terminal record in block — invalid for inference")
        return self.n_pass / self.n_slots if self.records else 0.0


@dataclass(frozen=True)
class ExperimentConfig:
    """The frozen design (§12 final form). Hashable for the A1-8 config lock."""

    k_pairs: int = 12
    h_blocks: int = 12
    slots_per_block: int = 20
    n_min_events: int = 1500
    b_boot: int = 2000
    tau_grid: tuple[float, ...] = (0.7, 0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.4, 1.5)
    identity_tol_nats: float = 1e-9
    identity_frac: float = 0.99
    tail_floor_ratio: float = 0.25
    tail_quantile: float = 0.005
    interim_block: int = 6
    obf_interim_alpha: float = 0.0026  # one-sided, per A2
    obf_final_alpha: float = 0.0240  # one-sided, per A2
    crit3_events_per_slot: int = 100  # frozen subsample for per-event delta pooling
    #: A3-4 proposal box, hash-covered so artifacts distinguish prior versions
    proposal_bounds: tuple[float, ...] = (2.1, 50.0, 0.5, 2.0, -1.0, 1.0)
    #: starvation floors (panel R2-harness): a suite passes only with real
    #: gated exposure — pooled AND per-replicate
    min_gated_fraction_pooled: float = 0.25
    min_gated_fraction_replicate: float = 0.10
    feedback_window: int = 24  # verdicts shown to the LLM generator (frozen)
    master_seed: int = 20260808

    def config_hash(self) -> str:
        """A1-8: committed at block open, compared at close; drift voids."""
        payload = json.dumps(self.__dict__, sort_keys=True, default=str)
        return hashlib.blake2b(payload.encode(), digest_size=16).hexdigest()

    def slot_seed(self, slot: ProposalSlot, *, purpose: str = "proposal") -> int:
        """Deterministic per-slot seed — BLAKE2b, never tuple-hash (the
        PEP-456 lesson), with a PURPOSE domain: proposal and gate seeds are
        independent draws, not XOR-relatives (panel R1-harness, GLM — the
        measurement-integrity claim 'gate seeds are independent of generator
        seeds' must be true on inspection)."""
        digest = hashlib.blake2b(
            f"rsi-exp:{purpose}:{self.master_seed}:{slot.key}".encode(), digest_size=8
        ).digest()
        return int.from_bytes(digest, "big")
