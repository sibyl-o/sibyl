"""A9 seam spike-as-tests (pre-registration 2026-09-02-a9-composition-
tolerance-calibration, §2.2-§2.4): witnesses de-risking the binding of a
NULL generator into the FROZEN A7 collection pipeline before the
calibration study is built on top of it.

The A7 collector (``a7_collector.py``) is sha-pinned and never edited —
this module only ever consumes its public seam (``collect_a7_round`` /
``A7CollectionConfig`` / the ``generator_factory`` callback), exactly as
``test_a7_collector.py::TestCollectA7Round`` does.

Two risks:

1. §2.2 — the raw ``NullJitterGenerator`` (generators.py), bound through
   the factory seam with no adaptation, never populates ``Proposal.params``
   (it always returns a Proposal, never abstains). The A7 collector treats
   a non-abstain proposal without params as an INVALID_ARTIFACT. That is
   the real, structural degeneracy the calibration study's params-carrying
   adapter is built to correct — ``test_bare_null_generator_is_degenerate``
   witnesses it directly and must PASS.
2. §2.3 — H1's mechanism needs an a_null trajectory that lands on
   INELIGIBLE_* statuses to be *collectible at all*: the donor/overflow
   machinery must not refuse a fully-ineligible a_null unit.
   ``test_forced_ineligible_in_a_null_does_not_refuse`` forces this by
   having a_null propose an EXACT copy of the world's own incumbent
   ladder each slot (distance 0 nats trips the identity guard before the
   gate ever scores it) and asserts the round completes with no
   InstrumentRefusal.
"""

from __future__ import annotations

import random

import numpy as np
import pytest

from sibyl.research.rsi_experiment.a7_collector import A7CollectionConfig, collect_a7_round
from sibyl.research.rsi_experiment.a9_seam import (
    A9NullSeam,
    DriftSpec,
    NuisanceRates,
    SeamIdentityError,
    make_c4_generator_factory,
)
from sibyl.research.rsi_experiment.canary import InstrumentRefusal
from sibyl.research.rsi_experiment.gate import EventBatch
from sibyl.research.rsi_experiment.generators import FittedGeometry, NullJitterGenerator, Proposal

#: mini-round shape, mirrored from test_a7_collector.py::TestCollectA7Round
#: ._round: k_pairs=1, h_blocks=2, slots_per_block=2 -> 3 streams x 2 units
#: x 4 slots = 24 rows.
_K_PAIRS = 1
_H_BLOCKS = 2
_SLOTS_PER_BLOCK = 2


def _mini_batch(seed: int) -> EventBatch:
    """8 events, 4 brackets — byte-identical shape to
    test_a7_collector.py's ``_geom_batch`` (a tiny deterministic stand-in
    for the world machinery; ladders are plain renormalized noise, not a
    fitted density)."""
    rng = random.Random(seed % (2**31))
    ladders, realized, days = [], [], []
    for i in range(8):
        raw = np.array([rng.random() + 0.1 for _ in range(4)])
        ladders.append(raw / raw.sum())
        realized.append(rng.randrange(4))
        days.append(i % 2)
    return EventBatch(ladders, realized, days)


def _tiny_geometry(n: int = 8) -> FittedGeometry:
    """A minimal valid FittedGeometry, built straight from the dataclass
    (generators.py) rather than through the real fit machinery
    (``scripts/rsi_build_geometry.py::load_geometry``): NullJitterGenerator
    always drops ``params`` on its Proposal (see the §2.2 witness below),
    so the collector rejects it as INVALID_ARTIFACT before its ladders are
    ever read — a hand-built geometry is sufficient to exercise the real
    code path without a heavy fitted-inversion fixture."""
    lo = np.array([-np.inf, -0.5, 0.0, 0.5])
    hi = np.array([-0.5, 0.0, 0.5, np.inf])
    return FittedGeometry([0.0] * n, [1.0] * n, [lo] * n, [hi] * n)


def _mini_round(
    generator_factory,
    tmp_path,
    *,
    rnd: int = 0,
    k_pairs: int = _K_PAIRS,
    h_blocks: int = _H_BLOCKS,
    slots_per_block: int = _SLOTS_PER_BLOCK,
):
    """Bind ``generator_factory`` into ``collect_a7_round`` at the
    test_a7_collector.py mini-round shape. Returns (committed-row map,
    config) — never touches the frozen collector's internals, only its
    public seam.

    ``k_pairs``/``h_blocks``/``slots_per_block`` default to the Task 1
    mini-round shape (unchanged behavior for its two witnesses); the A9
    decorator tests below override them to get enough slots for the
    injection-realization and drift-gap statistics — larger geometry in
    ONE round is cheaper than looping many small rounds against the same
    growing ledger (``A7CorpusLedger.load()`` re-reads the whole file every
    round)."""
    cc = A7CollectionConfig(
        master_seed=20260828,
        k_pairs=k_pairs,
        h_blocks=h_blocks,
        slots_per_block=slots_per_block,
        model_id="a9-seam-test",
        instrument_sha="deadbeef",
        ledger_path=tmp_path / "a9seam_corpus.jsonl",
    )
    rows = collect_a7_round(rnd, cc, batch_builder=_mini_batch, generator_factory=generator_factory)
    return rows, cc


def test_bare_null_generator_is_degenerate(tmp_path):
    """§2.2 seam-correction witness. Binds the raw, unadapted
    NullJitterGenerator through the factory for every stream/unit — no
    params-carrying wrapper. Must PASS: the degeneracy is real, and this
    stands as the regression proof the calibration study's correction is
    built against."""
    geom = _tiny_geometry()

    def factory(stream, cidx, batches):
        return NullJitterGenerator(geom)

    rows, _cc = _mini_round(factory, tmp_path)

    assert rows  # there ARE rows — the round actually ran
    non_abstain = [r for r in rows.values() if r["status"] != "abstained"]
    # NullJitterGenerator.propose() always returns a Proposal (it never
    # abstains), so this is also, incidentally, "== rows.values()".
    assert non_abstain
    assert all(r["status"] == "invalid_artifact" for r in non_abstain)


class _ForcedIneligibleGen:
    """a_null: proposes an EXACT copy of the world's own incumbent ladder
    every slot, with a distinct in-box params triple (so dedup never
    swallows a slot as DUPLICATE before the gate sees it). Copying the
    incumbent verbatim makes the per-event realized-cell distance exactly
    0 nats, well under both the identity guard's tolerance
    (``identity_tol_nats=1e-9`` on ``identity_frac=0.99`` of events) and
    the proximity ring (``proximity_min_nats=1e-3``) — the identity guard
    runs first, so every slot lands on INELIGIBLE_IDENTITY."""

    taxonomy = "forced_ineligible"

    def __init__(self, batch_for):
        self._batch_for = batch_for
        self._n = 0

    def propose(self, seed, feedback):
        slot_no = self._n
        self._n += 1
        batch = self._batch_for(slot_no)
        ladders = [np.array(lad, copy=True) for lad in batch.ladders]
        params = {"nu": 3.0 + slot_no * 0.5, "scale_mult": 1.0, "shift_sd": 0.0}
        return Proposal(ladders, self.taxonomy, params=params)


class _PlausibleGen:
    """f / a_own: an ordinary, distinct-per-slot in-box proposal (rolled
    off the incumbent, exactly as test_a7_collector.py's scripted _Gen
    does) — never forced ineligible. Only exists so the f stream commits
    real rows for a_null's donor wiring to draw tokens from; its own
    resulting status is irrelevant to this witness."""

    taxonomy = "plausible"

    def __init__(self, batch_for):
        self._batch_for = batch_for
        self._n = 0

    def propose(self, seed, feedback):
        slot_no = self._n
        self._n += 1
        batch = self._batch_for(slot_no)
        ladders = [np.roll(lad, 1) for lad in batch.ladders]
        params = {"nu": 3.0 + slot_no * 0.5, "scale_mult": 1.0, "shift_sd": 0.0}
        return Proposal(ladders, self.taxonomy, params=params)


def test_forced_ineligible_in_a_null_does_not_refuse(tmp_path):
    """§2.3 H1-viability witness. a_null is forced ineligible (identity
    guard) on every slot; f/a_own propose ordinary in-box triples. Asserts
    collect_a7_round completes WITHOUT InstrumentRefusal and every a_null
    row carries a raw "ineligible_*" status.

    If this cannot pass because the collector's a_null overflow / donor
    machinery structurally refuses an all-ineligible trajectory, that is
    NOT to be worked around here — it means the pre-registered H1
    mechanism needs a spec amendment, above this task's pay grade."""

    def factory(stream, cidx, batches):
        def batch_for(slot_no):
            return batches[slot_no // _SLOTS_PER_BLOCK]

        if stream == "a_null":
            return _ForcedIneligibleGen(batch_for)
        return _PlausibleGen(batch_for)

    try:
        rows, _cc = _mini_round(factory, tmp_path)
    except InstrumentRefusal as exc:  # pragma: no cover - witness, not the happy path
        pytest.fail(
            "collect_a7_round refused an all-ineligible a_null trajectory "
            f"(H1 mechanism needs a spec amendment, not a workaround): {exc}"
        )

    a_null_rows = [r for r in rows.values() if r["stream"] == "a_null"]
    assert a_null_rows
    assert all(r["status"].startswith("ineligible") for r in a_null_rows)
    # the specific mechanism actually exercised: an exact ladder copy
    # trips the identity guard, not the proximity ring or tail floor
    assert all(r["status"] == "ineligible_identity" for r in a_null_rows)


# -----------------------------------------------------------------------
# A9: params seam + C4 nuisance/drift decorators (a9_seam.py)
# -----------------------------------------------------------------------


def test_seam_attaches_params_and_ladders_match():
    """§Step 1(a) / Step 2 witness. A9NullSeam's returned Proposal carries
    the exact {"nu","scale_mult","shift_sd"} params keys and its ladders
    are bit-identical to the raw frozen NullJitterGenerator's, over 50
    seeds — the independent re-derivation reproduces the frozen draw."""
    geom = _tiny_geometry()
    seam = A9NullSeam(geom)
    raw = NullJitterGenerator(geom)
    for seed in range(50):
        wrapped = seam.propose(seed, [])
        bare = raw.propose(seed, [])
        assert wrapped is not None
        assert bare is not None
        assert set(wrapped.params) == {"nu", "scale_mult", "shift_sd"}
        assert len(wrapped.ladders) == len(bare.ladders)
        for a, b in zip(wrapped.ladders, bare.ladders, strict=True):
            assert np.array_equal(a, b)


def test_seam_identity_error_on_recipe_drift(monkeypatch):
    """§Step 1(b) witness. Monkeypatching the seam's private re-derivation
    to perturb ``nu`` must trip SeamIdentityError — the ladder-identity
    check is load-bearing, not decorative."""
    geom = _tiny_geometry()
    seam = A9NullSeam(geom)
    original = seam._rederive_triple

    def drifted(seed):
        nu, cm, shift_sd = original(seed)
        return nu + 1.0, cm, shift_sd

    monkeypatch.setattr(seam, "_rederive_triple", drifted)
    with pytest.raises(SeamIdentityError):
        seam.propose(0, [])


#: geometry shared by the nuisance/drift decorator tests below — bigger
#: than the Task 1 mini-round shape (which they extend, not replace, via
#: _mini_round's new k_pairs/h_blocks/slots_per_block kwargs) because
#: these tests need enough realized slots for the class-realization and
#: drift-gap statistics to be meaningful.
_WIDE_K_PAIRS = 4
_WIDE_H_BLOCKS = 4
_WIDE_SLOTS_PER_BLOCK = 6

#: the drift-gap tests need much larger per-parity sample counts than the
#: injection-realization tests: at delta=0.6 the target gap is delta/2=0.3
#: and the ±0.04 tolerance is an ABSOLUTE width, so the per-half Bernoulli
#: noise (SE ~ sqrt(2*p*(1-p)/n)) must be driven down via n, not effect
#: size. ~640 realized slots per parity keeps SE comfortably under half
#: the tolerance width.
_DRIFT_K_PAIRS = 8
_DRIFT_H_BLOCKS = 8
_DRIFT_SLOTS_PER_BLOCK = 10


def test_injection_realizes_all_four_classes_when_amplified(tmp_path):
    """§Step 3 witness (part 1). Amplified nuisance rates realize all four
    injected classes (abstain/error/duplicate/invalid) in one mini corpus."""
    geom = _tiny_geometry()
    rates = NuisanceRates(p_abstain=0.22, p_error=0.22, p_dup=0.22, p_invalid=0.16)
    factory = make_c4_generator_factory(
        geom,
        corpus_seed=90210,
        rnd=0,
        rates=rates,
        slots_per_block=_WIDE_SLOTS_PER_BLOCK,
        h_blocks=_WIDE_H_BLOCKS,
    )
    rows, _cc = _mini_round(
        factory,
        tmp_path,
        k_pairs=_WIDE_K_PAIRS,
        h_blocks=_WIDE_H_BLOCKS,
        slots_per_block=_WIDE_SLOTS_PER_BLOCK,
    )
    statuses = {r["status"] for r in rows.values()}
    assert "abstained" in statuses
    assert "error" in statuses
    assert "duplicate" in statuses
    assert "invalid_artifact" in statuses


def test_injection_absent_at_zero_rates(tmp_path):
    """§Step 3 witness (part 2). All-zero rates realize NONE of the four
    injected classes — only the ordinary seam pipeline runs."""
    geom = _tiny_geometry()
    rates = NuisanceRates(0.0, 0.0, 0.0, 0.0)
    factory = make_c4_generator_factory(
        geom,
        corpus_seed=90210,
        rnd=0,
        rates=rates,
        slots_per_block=_WIDE_SLOTS_PER_BLOCK,
        h_blocks=_WIDE_H_BLOCKS,
    )
    rows, _cc = _mini_round(
        factory,
        tmp_path,
        k_pairs=_WIDE_K_PAIRS,
        h_blocks=_WIDE_H_BLOCKS,
        slots_per_block=_WIDE_SLOTS_PER_BLOCK,
    )
    statuses = {r["status"] for r in rows.values()}
    assert statuses.isdisjoint({"abstained", "error", "duplicate", "invalid_artifact"})


def test_injection_is_crn_nested(tmp_path):
    """§Step 3 witness (part 3). Same corpus seed at 0.5x/1.0x/2.0x
    nuisance-rate cells: each slot's injection draw is keyed ONLY on
    (corpus_seed, stream, rnd, cidx, block, slot) — never on the rates —
    so scaling the rates up can only widen the injected region for a
    fixed draw. The abstain/error/invalid classes are each an
    UNCONDITIONAL function of that one draw (unlike duplicate, whose
    realized status also depends on whether a PRIOR slot in the same
    trajectory already produced a real success — itself cell-dependent,
    see the task-2 report), so p_dup is held at 0 here to test the part of
    the mechanism that is provably CRN-nested by construction."""
    geom = _tiny_geometry()
    base = NuisanceRates(p_abstain=0.05, p_error=0.05, p_dup=0.0, p_invalid=0.05)
    injected_by_cell = {}
    for cell in (0.5, 1.0, 2.0):
        rates = base.scaled(cell)
        factory = make_c4_generator_factory(
            geom,
            corpus_seed=13131,
            rnd=0,
            rates=rates,
            slots_per_block=_WIDE_SLOTS_PER_BLOCK,
            h_blocks=_WIDE_H_BLOCKS,
        )
        rows, _cc = _mini_round(
            factory,
            tmp_path / f"cell-{cell}",
            k_pairs=2,
            h_blocks=_WIDE_H_BLOCKS,
            slots_per_block=_WIDE_SLOTS_PER_BLOCK,
        )
        injected_by_cell[cell] = {
            key
            for key, r in rows.items()
            if r["status"] in {"abstained", "error", "invalid_artifact"}
        }
    assert injected_by_cell[0.5]  # the corpus must actually realize SOME injection
    assert injected_by_cell[0.5] <= injected_by_cell[1.0]
    assert injected_by_cell[1.0] <= injected_by_cell[2.0]


def _ineligible_share(rows: dict, stream: str, parity: int) -> float:
    matching = [
        r for r in rows.values() if r["stream"] == stream and r["collection_index"] % 2 == parity
    ]
    assert matching  # the corpus must actually realize this half
    ineligible = [r for r in matching if r["status"].startswith("ineligible")]
    return len(ineligible) / len(matching)


def test_drift_parity_asymmetric_gap(tmp_path):
    """§Step 5 witness (H1). parity_asymmetric substitutes a certain-
    ineligible proposal on odd collection-index units and a gate-screened-
    eligible proposal on even units, EACH at probability delta/2 (per the
    brief's Step 5 mechanism, stated verbatim). Nuisance rates are held at
    zero here to isolate the drift effect (drift only ever substitutes on
    the nuisance decorator's "normal path" in the first place).

    NOTE on the target value: with an undrifted baseline ineligible rate B
    common to both halves (by symmetry), the realized shares are
    odd = (1-delta/2)*B + (delta/2)*1 and even = (1-delta/2)*B + (delta/2)*0,
    so gap = odd - even = delta/2 exactly (the B terms cancel) — NOT delta.
    This is a discrepancy between the brief's Step 5 mechanism spec
    (delta/2 per half, stated twice, verbatim) and its test-expectation
    prose ("gap ~= delta ±0.04") — flagged in the task-2 report. This test
    asserts against the mathematically-correct realized quantity for the
    mechanism AS SPECIFIED (delta/2), at the brief's stated ±0.04
    tolerance."""
    geom = _tiny_geometry()
    delta = 0.6
    drift = DriftSpec(kind="parity_asymmetric", stream="a_own", delta=delta)
    rates = NuisanceRates(0.0, 0.0, 0.0, 0.0)
    factory = make_c4_generator_factory(
        geom,
        corpus_seed=55555,
        rnd=0,
        rates=rates,
        drift=drift,
        slots_per_block=_DRIFT_SLOTS_PER_BLOCK,
        h_blocks=_DRIFT_H_BLOCKS,
    )
    rows, _cc = _mini_round(
        factory,
        tmp_path,
        k_pairs=_DRIFT_K_PAIRS,
        h_blocks=_DRIFT_H_BLOCKS,
        slots_per_block=_DRIFT_SLOTS_PER_BLOCK,
    )

    odd_share = _ineligible_share(rows, "a_own", 1)
    even_share = _ineligible_share(rows, "a_own", 0)
    gap = odd_share - even_share
    assert gap == pytest.approx(delta / 2, abs=0.04)


def test_drift_parity_symmetric_gap_near_zero_marginal_rises(tmp_path):
    """§Step 5 witness (H1'). parity_symmetric applies the certain-
    ineligible substitution to BOTH parities (delta/2 each) — the
    between-half gap should be ~0 while the marginal ineligible rate rises
    above the undrifted baseline."""
    geom = _tiny_geometry()
    delta = 0.6
    drift = DriftSpec(kind="parity_symmetric", stream="a_own", delta=delta)
    rates = NuisanceRates(0.0, 0.0, 0.0, 0.0)
    factory = make_c4_generator_factory(
        geom,
        corpus_seed=55556,
        rnd=0,
        rates=rates,
        drift=drift,
        slots_per_block=_DRIFT_SLOTS_PER_BLOCK,
        h_blocks=_DRIFT_H_BLOCKS,
    )
    rows, _cc = _mini_round(
        factory,
        tmp_path,
        k_pairs=_DRIFT_K_PAIRS,
        h_blocks=_DRIFT_H_BLOCKS,
        slots_per_block=_DRIFT_SLOTS_PER_BLOCK,
    )

    odd_share = _ineligible_share(rows, "a_own", 1)
    even_share = _ineligible_share(rows, "a_own", 0)
    gap = odd_share - even_share
    assert gap == pytest.approx(0.0, abs=0.04)

    factory_baseline = make_c4_generator_factory(
        geom,
        corpus_seed=55556,
        rnd=0,
        rates=rates,
        drift=None,
        slots_per_block=_DRIFT_SLOTS_PER_BLOCK,
        h_blocks=_DRIFT_H_BLOCKS,
    )
    baseline_rows, _cc2 = _mini_round(
        factory_baseline,
        tmp_path / "baseline",
        k_pairs=_DRIFT_K_PAIRS,
        h_blocks=_DRIFT_H_BLOCKS,
        slots_per_block=_DRIFT_SLOTS_PER_BLOCK,
    )
    baseline_a_own = [r for r in baseline_rows.values() if r["stream"] == "a_own"]
    drifted_a_own = [r for r in rows.values() if r["stream"] == "a_own"]
    baseline_marginal = sum(
        1 for r in baseline_a_own if r["status"].startswith("ineligible")
    ) / len(baseline_a_own)
    drifted_marginal = sum(1 for r in drifted_a_own if r["status"].startswith("ineligible")) / len(
        drifted_a_own
    )
    assert drifted_marginal > baseline_marginal
