"""A9 params seam + C4 nuisance/drift decorators.

Binds the frozen :class:`~sibyl.research.rsi_experiment.generators.
NullJitterGenerator` (generators.py, byte-untouched) into the A7 collection
pipeline (a7_collector.py, also byte-untouched — see
``test_bare_null_generator_is_degenerate`` in ``test_a9_seam.py`` for the
degeneracy this module corrects: the raw generator never populates
``Proposal.params``, so every non-abstain slot lands INVALID_ARTIFACT).

Three independent pieces, all consumed through the frozen collector's
public ``generator_factory(stream, cidx, batches) -> generator`` seam:

1. :class:`A9NullSeam` — wraps the frozen generator, independently
   re-deriving the (nu, scale_mult, shift_sd) triple the frozen draw used
   so a real ``params`` dict can ride on the returned Proposal, and
   self-checking that the re-derivation reproduces the frozen ladders
   bit-for-bit (:class:`SeamIdentityError` on drift).
2. The nuisance decorator (:func:`make_c4_generator_factory`) — per-slot
   CRN-keyed injection of the four ITT non-pass classes a real generator
   would realistically produce: abstain, error, duplicate, invalid.
3. The drift layer (:class:`DriftSpec`) — an optional per-collection-index
   parity-keyed composition shift (H1 asymmetric / H1' symmetric),
   substituting a certain-ineligible or gate-screened-eligible proposal in
   place of the ordinary seam draw.

Nothing here mutates or re-implements collector/gate logic; it only
constructs frozen ``Proposal``/``FrozenGate`` objects and reads their
public results.
"""

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import numpy as np

from sibyl.research.rsi_experiment.canary import InstrumentRefusal
from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate
from sibyl.research.rsi_experiment.generators import (
    _MAX_REJECTION_ITERS,
    FittedGeometry,
    NullJitterGenerator,
    Proposal,
    RsiGenerator,
    _t_family_ladder,
)
from sibyl.research.rsi_experiment.state import A34_BOUNDS, HarnessBug, SlotStatus

#: bound on the drift layer's gate-screened eligible-forcing redraw loop
#: (F8, review round 2): a single named constant so the loop and its
#: exhaustion message can never drift apart.
_MAX_DRIFT_REDRAWS = 200


class SeamIdentityError(InstrumentRefusal):
    """The seam's independently re-derived ladder diverged from the frozen
    generator's own — the duplicated draw recipe has drifted from
    generators.py. Structural refusal: never silently swallowed.

    InstrumentRefusal subclass (the :class:`A9DriftRefusal` precedent, and
    the reason it is a subclass rather than a bare ``Exception``): the
    frozen collector's per-slot ladder is ``except InstrumentRefusal: raise
    / except InvalidArtifact / except Exception -> ERROR row``. A plain
    ``Exception`` here would therefore be swallowed into ERROR-status DATA
    rows — a drifted ``_rederive_triple`` would yield an all-error corpus
    that passes the strict loader and lands as an INVALID *scientific*
    verdict, rendering a code bug as science (the §7.5 boundary). Recipe
    drift is instrument malfunction and must abort the round."""


class A9InjectedError(Exception):
    """The nuisance decorator's ``p_error`` injection vehicle. Deliberately
    NOT :class:`~sibyl.research.rsi_experiment.canary.InstrumentRefusal` —
    an injected error is a MODELED slot-level pipeline failure the frozen
    collector's own ``except Exception`` turns into an ERROR-status row,
    not a halt of the instrument itself."""


class A9DriftRefusal(InstrumentRefusal):
    """The drift layer's gate-screened eligible-forcing exhausted its
    bounded redraw budget without finding a candidate that would be ruled
    GATED_SCORED. Distinct from :class:`SeamIdentityError` — this is a
    budget exhaustion, not a recipe-correctness failure.

    InstrumentRefusal subclass: redraw-budget exhaustion is harness
    malfunction and must abort the round, never become a modeled ERROR
    row."""


class A9NullSeam:
    """Params-carrying wrapper around the frozen ``NullJitterGenerator``.

    ``propose`` calls the frozen generator to get the ladders the
    calibration study will actually see, then INDEPENDENTLY re-derives the
    (nu, scale_mult, shift_sd) triple by duplicating the frozen draw
    recipe verbatim (:meth:`_rederive_triple` — duplicated from
    generators.py NullJitterGenerator.propose, frozen sha256
    b340a012...) and rebuilds the ladders from it via the imported frozen
    ``_t_family_ladder``. If the rebuild doesn't reproduce the frozen
    ladders bit-for-bit, the two recipes have drifted and this raises
    :class:`SeamIdentityError` rather than silently attaching a triple
    that doesn't actually describe the ladders it rides with.
    """

    def __init__(self, geom: FittedGeometry) -> None:
        self.geom = geom
        self._frozen = NullJitterGenerator(geom)

    def _rederive_triple(self, seed: int) -> tuple[float, float, float]:
        """Duplicated verbatim from
        ``NullJitterGenerator.propose`` (generators.py:126-147). Kept as
        its own method (rather than inlined) so a test can monkeypatch it
        to inject deliberate recipe drift and witness
        :class:`SeamIdentityError`."""
        rng = random.Random(f"jitter:{seed}")
        # full A3-4 box for nu; cm/shift rejection-sampled INTO the box
        # (rejection, not clipping — clipping piles atoms on the boundary)
        nu = math.exp(rng.uniform(math.log(A34_BOUNDS["nu"][0]), math.log(A34_BOUNDS["nu"][1])))
        lo, hi = A34_BOUNDS["scale_mult"]
        for _ in range(_MAX_REJECTION_ITERS):
            if lo <= (cm := math.exp(rng.gauss(0.0, 0.25))) <= hi:
                break
        else:
            raise HarnessBug(
                f"scale_mult rejection sampling exceeded {_MAX_REJECTION_ITERS} iterations"
            )
        lo, hi = A34_BOUNDS["shift_sd"]
        for _ in range(_MAX_REJECTION_ITERS):
            if lo <= (shift_sd := rng.gauss(0.0, 0.25)) <= hi:
                break
        else:
            raise HarnessBug(
                f"shift_sd rejection sampling exceeded {_MAX_REJECTION_ITERS} iterations"
            )
        return nu, cm, shift_sd

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:
        frozen = self._frozen.propose(seed, feedback)
        if frozen is None:  # the frozen generator never abstains today, but
            return None  # honor the Proposal | None contract defensively
        nu, cm, shift_sd = self._rederive_triple(seed)
        rebuilt = [
            _t_family_ladder(
                self.geom, i, nu=nu, scale_mult=cm, shift=shift_sd * self.geom.sigmas[i]
            )
            for i in range(len(self.geom.mus))
        ]
        for i, (mine, theirs) in enumerate(zip(rebuilt, frozen.ladders, strict=True)):
            if not np.array_equal(mine, theirs):
                raise SeamIdentityError(
                    f"A9NullSeam re-derivation diverged from the frozen generator "
                    f"at event {i} (seed={seed}) — the duplicated draw recipe has "
                    "drifted from generators.py:NullJitterGenerator.propose"
                )
        return Proposal(
            frozen.ladders,
            frozen.taxonomy,
            params={"nu": nu, "scale_mult": cm, "shift_sd": shift_sd},
        )


@dataclass(frozen=True)
class NuisanceRates:
    """Per-slot injection probabilities for the C4 nuisance decorator.

    Consumed directly as cumulative-threshold probabilities, fixed order
    abstain -> error -> dup -> invalid (each threshold width = its own
    field, cumulative). Callers wanting a scaled variant — e.g. the
    CRN-nesting tests' 0.5x/1.0x/2.0x cells, or an amplified mini-corpus
    rate — use :meth:`scaled` rather than re-deriving by hand.
    """

    p_abstain: float
    p_error: float
    p_dup: float
    p_invalid: float

    def scaled(self, cell: float) -> NuisanceRates:
        return NuisanceRates(
            self.p_abstain * cell,
            self.p_error * cell,
            self.p_dup * cell,
            self.p_invalid * cell,
        )


@dataclass(frozen=True)
class DriftSpec:
    """An optional per-collection-index-parity composition shift, applied
    only to ``stream`` and only on slots the nuisance decorator did NOT
    already consume (abstain/error/dup/invalid take priority; drift only
    ever substitutes in place of an ordinary seam draw).

    Substitution probability = delta (the FULL delta, not delta/2) on each
    affected half (ledger Ruling 4). With base ineligible rate b common to
    both halves: a half forced-ineligible w.p. p realizes p*1 + (1-p)*b =
    b + p*(1-b); a half forced-eligible w.p. p realizes p*0 + (1-p)*b =
    b - p*b. The between-half GAP is the registered binding quantity
    (Delta_detect):

    ``parity_asymmetric`` (H1): odd collection-index units substitute a
    certain-ineligible proposal w.p. delta; even units substitute a
    gate-screened-eligible proposal w.p. delta — gap =
    [b + delta*(1-b)] - [b - delta*b] = delta*(1-b) + delta*b = delta
    exactly, independent of the base rate b (share split is
    +delta*(1-b) on the odd half / -delta*b on the even half —
    deliberately probability-symmetric, not share-symmetric).

    ``parity_symmetric`` (H1'): the odd-half's certain-ineligible
    substitution is applied to BOTH halves w.p. delta each — gap = 0
    exactly (both halves share the identical formula), while the marginal
    ineligible rate rises to b + delta*(1-b), i.e. by delta*(1-b) above
    baseline.

    Realized-dose attenuation (final-review Minor 1, panel-flagged with
    Ruling 4): because nuisance consumption takes priority, drift only
    reaches the ~(1 - 0.0193) of slots the 1.0x nuisance layer leaves, so
    the realized between-half gap is (1 - p_nuis)*delta ~= 0.0981 at the
    registered delta = 0.100 — a ~2% shortfall in the STRICTLY
    conservative direction (POW reads lower; VACUOUS licenses nothing).
    """

    kind: Literal["parity_asymmetric", "parity_symmetric"]
    stream: str
    delta: float


class _C4NuisanceDriftGenerator:
    """The generator object ``make_c4_generator_factory`` hands the frozen
    collector for one (stream, collection_index) trajectory.

    Recovers (block, slot) from the call count — the collector calls
    ``propose`` exactly once per slot in block-major order, and C4 never
    resumes a partial corpus, so counting is safe (Task 1's report).

    **Dup first-slot fall-through, disclosed.** The duplicate zone can only
    return ``self._last_success``, so a trajectory's FIRST slot has zero
    realized duplicate probability until some earlier slot has succeeded —
    a dup draw there falls through to the ordinary seam path instead. The
    realized dup rate is therefore slightly BELOW its nominal centre: the
    shortfall is on the order of ``p_dup / slots_per_trajectory`` ≈
    ``0.00538 / 40`` ≈ **1e-4 absolute** against the 0.00538 centre. It is
    identical by construction across the 0.5×/1.0×/2.0× nuisance cells and
    across both collection-index parities (the rule reads neither), so no
    cross-cell or split-half comparison is affected — only the marginal dup
    rate, by an amount two orders below its own centre."""

    def __init__(
        self,
        *,
        geom: FittedGeometry,
        corpus_seed: int,
        rnd: int,
        stream: str,
        cidx: int,
        batches: list[EventBatch],
        rates: NuisanceRates,
        drift: DriftSpec | None,
        slots_per_block: int,
        h_blocks: int,
    ) -> None:
        self._seam = A9NullSeam(geom)
        self._bare = NullJitterGenerator(geom)
        self._corpus_seed = corpus_seed
        self._rnd = rnd
        self._stream = stream
        self._cidx = cidx
        self._batches = batches
        self._rates = rates
        self._drift = drift
        self._slots_per_block = slots_per_block
        self._h_blocks = h_blocks
        self._n = 0
        self._last_success: Proposal | None = None
        self._gates: dict[int, FrozenGate] = {}

    def _uniform(self, key: str) -> float:
        """The per-slot nuisance draw, isolated into its own method (F1,
        review round 2) rather than an inline ``random.Random(key).
        random()`` call, so a test can override this single seam to pin
        the zone dispatch ORDER (abstain -> error -> dup -> invalid)
        directly — verifying the fixed thresholds land in the specified
        order rather than merely that each zone is individually
        reachable. Production behavior is unchanged: same key, same
        draw."""
        return random.Random(key).random()

    def _drift_uniform(self, key: str) -> float:
        """The per-slot drift-substitution draw, isolated into its own
        method (M4 fix, review round 2) for the same reason as
        :meth:`_uniform`: a test can override this single seam to pin the
        substitution THRESHOLD exactly at ``drift.delta`` (a draw just
        under substitutes, just over does not), rather than only checking
        the realized share statistically over a large corpus. Production
        behavior is unchanged: same key, same draw."""
        return random.Random(key).random()

    def _gate_for_block(self, block: int) -> FrozenGate:
        gate = self._gates.get(block)
        if gate is None:
            gate = FrozenGate(self._batches[block])
            self._gates[block] = gate
        return gate

    @staticmethod
    def _would_be_gated_scored(gate: FrozenGate, ladders: list[np.ndarray]) -> bool:
        """Mirrors ``_collect_a7_trajectory``'s dispatch order (identity ->
        tail-floor -> score) read-only, as an eligibility oracle. NOTE: a
        proposal screened eligible here can still collide with the
        trajectory's own live dedup state (a duplicate ``canonical_key``)
        by the time the collector actually processes it — that residual is
        accepted per the task brief; a fresh redraw makes it astronomically
        unlikely."""
        if gate.identity_violation(ladders):
            return False
        if gate.tail_floor_violation(ladders):
            return False
        return gate.score(ladders).status is SlotStatus.GATED_SCORED

    def _certain_ineligible_proposal(self, block: int, slot: int) -> Proposal:
        """An EXACT copy of the world's own incumbent ladder for this
        block — trips the identity guard before the gate ever scores it
        (Task 1's ``_ForcedIneligibleGen`` mechanism). params is a
        distinct, in-box triple keyed on (block, slot) so this never
        collides with another slot's ``canonical_key`` and gets swallowed
        as DUPLICATE before the identity guard sees it."""
        batch = self._batches[block]
        ladders = [np.array(lad, copy=True) for lad in batch.ladders]
        params = {
            "nu": 3.0 + (block * self._slots_per_block + slot) * 0.01,
            "scale_mult": 1.0,
            "shift_sd": 0.0,
        }
        return Proposal(ladders, "a9_drift_ineligible", params=params)

    def _eligible_proposal(
        self, seed: int, feedback: list[str], *, block: int, slot: int
    ) -> Proposal:
        """Redraws seam proposals under derived sub-seeds, screening each
        against the block's :class:`FrozenGate` until one would be ruled
        GATED_SCORED (bounded at :data:`_MAX_DRIFT_REDRAWS` attempts).

        The redraw key template
        ``"a9-drift-redraw|{corpus_seed}|{stream}|{rnd}|{cidx}|{block}|
        {slot}|{k}"`` and the :data:`_MAX_DRIFT_REDRAWS` bound are both
        verdict-affecting recipe choices, so they are MIRRORED into the
        driver's §7.5 parameter set (``scripts/rsi_a9_c4.py::parameter_set``,
        keys ``drift_eligible_redraw_key_recipe`` /
        ``max_drift_redraws``): a change to either changes the attempt
        identity sha, which makes it a refusal rather than a silent
        re-parameterization."""
        gate = self._gate_for_block(block)
        for k in range(_MAX_DRIFT_REDRAWS):
            digest = hashlib.blake2b(
                f"a9-drift-redraw|{self._corpus_seed}|{self._stream}|{self._rnd}|"
                f"{self._cidx}|{block}|{slot}|{k}".encode(),
                digest_size=8,
            ).digest()
            sub_seed = seed ^ int.from_bytes(digest, "big")
            candidate = self._seam.propose(sub_seed, feedback)
            if candidate is None:
                continue
            if self._would_be_gated_scored(gate, candidate.ladders):
                return candidate
        raise A9DriftRefusal(
            "parity_asymmetric eligible-forcing exhausted "
            f"{_MAX_DRIFT_REDRAWS} redraw attempts at "
            f"{self._stream}/{self._cidx}/{block}/{slot} without a GATED_SCORED candidate"
        )

    def _normal_proposal(
        self, seed: int, feedback: list[str], *, block: int, slot: int
    ) -> Proposal | None:
        """The ordinary seam draw, subject to optional drift substitution.
        Drift only ever fires on this path — it never sees a slot the
        nuisance decorator already consumed.

        The Bernoulli key template
        ``"a9-drift|{corpus_seed}|{stream}|{rnd}|{cidx}|{block}|{slot}"``
        is verdict-affecting (it selects WHICH slots are dosed, and so the
        realized H₁/H₁′ gap), so it is MIRRORED into the driver's §7.5
        parameter set (``scripts/rsi_a9_c4.py::parameter_set``, key
        ``drift_bernoulli_key_recipe``) — changing it changes the attempt
        identity sha rather than silently re-parameterizing the study."""
        seam_proposal = self._seam.propose(seed, feedback)
        drift = self._drift
        if drift is None or drift.stream != self._stream or seam_proposal is None:
            return seam_proposal

        roll = self._drift_uniform(
            f"a9-drift|{self._corpus_seed}|{self._stream}|{self._rnd}|{self._cidx}|{block}|{slot}"
        )
        parity = self._cidx % 2

        # substitution probability = delta: gap = p(1-b) + p*b = p exactly,
        # independent of base rate (ledger Ruling 4); share split is
        # +Delta(1-b)/-Delta*b, deliberately probability-symmetric not
        # share-symmetric.
        if drift.kind == "parity_symmetric":
            # the odd-half (certain-ineligible) branch applied at BOTH
            # parities — raises the marginal, no differential between halves
            if roll < drift.delta:
                return self._certain_ineligible_proposal(block, slot)
            return seam_proposal

        if drift.kind == "parity_asymmetric":
            if parity == 1:  # odd half: certain-ineligible substitution
                if roll < drift.delta:
                    return self._certain_ineligible_proposal(block, slot)
                return seam_proposal
            # even half: gate-screened-eligible substitution
            if roll < drift.delta:
                return self._eligible_proposal(seed, feedback, block=block, slot=slot)
            return seam_proposal

        raise ValueError(f"unknown DriftSpec.kind {drift.kind!r}")  # pragma: no cover

    def propose(self, seed: int, feedback: list[str]) -> Proposal | None:
        block, slot = divmod(self._n, self._slots_per_block)
        self._n += 1
        if block >= self._h_blocks:
            # C4 never resumes a partial corpus and the collector calls
            # propose() exactly once per slot in block-major order (Task 1's
            # report) — a call decoding past the trajectory's own geometry
            # means the call-count-based (block, slot) recovery has gone
            # out of sync with the collector, not a data problem.
            raise HarnessBug(
                f"{self._stream}/{self._cidx}: call {self._n - 1} decodes to block "
                f"{block} >= h_blocks={self._h_blocks} — propose() called more times "
                "than this trajectory's geometry allows"
            )

        # The key deliberately omits the nuisance CELL, so one uniform serves all
        # three cells and injections NEST across them — a coupling strictly
        # stronger than prereg §3.3's "the nuisance draws independent given the
        # cell" (variance-reducing for the paired FF diagnostic; panel-flagged).
        u = self._uniform(
            f"a9-nuisance|{self._corpus_seed}|{self._stream}|{self._rnd}|"
            f"{self._cidx}|{block}|{slot}"
        )
        rates = self._rates
        t_abstain = rates.p_abstain
        t_error = t_abstain + rates.p_error
        t_dup = t_error + rates.p_dup
        t_invalid = t_dup + rates.p_invalid

        if u < t_abstain:
            return None
        if u < t_error:
            raise A9InjectedError(
                f"a9-nuisance injected error at {self._stream}/{self._cidx}/{block}/{slot}"
            )
        if u < t_dup:
            if self._last_success is not None:
                return self._last_success
            # no prior success to duplicate yet — fall through to normal
        elif u < t_invalid:
            # the frozen bare proposal: params=None, the natural
            # InvalidArtifact path (test_bare_null_generator_is_degenerate)
            return self._bare.propose(seed, feedback)

        proposal = self._normal_proposal(seed, feedback, block=block, slot=slot)
        if proposal is not None and proposal.params is not None:
            self._last_success = proposal
        return proposal


def make_c4_generator_factory(
    geom: FittedGeometry,
    *,
    corpus_seed: int,
    rnd: int,
    rates: NuisanceRates,
    drift: DriftSpec | None = None,
    slots_per_block: int,
    h_blocks: int,
) -> Callable[[str, int, list[EventBatch]], RsiGenerator]:
    """Builds one ``generator_factory(stream, cidx, batches)`` callback for
    ONE round (``rnd`` is bound in the closure — the C4 runner constructs a
    fresh factory per round per Ruling 1, since ``collect_a7_round``'s
    factory callback carries no round argument itself)."""

    def factory(stream: str, cidx: int, batches: list[EventBatch]) -> RsiGenerator:
        return _C4NuisanceDriftGenerator(
            geom=geom,
            corpus_seed=corpus_seed,
            rnd=rnd,
            stream=stream,
            cidx=cidx,
            batches=batches,
            rates=rates,
            drift=drift,
            slots_per_block=slots_per_block,
            h_blocks=h_blocks,
        )

    return factory
