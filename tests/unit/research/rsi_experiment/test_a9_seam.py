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

import json
import random

import numpy as np
import pytest

from sibyl.research.rsi_experiment.a7_collector import A7CollectionConfig, collect_a7_round
from sibyl.research.rsi_experiment.a9_seam import (
    A9InjectedError,
    A9NullSeam,
    DriftSpec,
    NuisanceRates,
    SeamIdentityError,
    _C4NuisanceDriftGenerator,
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


class _DriftedSeamGen:
    """An :class:`A9NullSeam` whose private re-derivation has drifted, bound
    as a whole generator so the drift meets the FROZEN collector rather than
    a bare ``propose`` call."""

    def __init__(self, geom):
        self._seam = A9NullSeam(geom)
        original = self._seam._rederive_triple
        # instance attribute shadows the bound method — same mechanism as
        # the monkeypatch above, but it survives into the collector's call
        self._seam._rederive_triple = lambda seed: (
            original(seed)[0] + 1.0,
            original(seed)[1],
            original(seed)[2],
        )

    def propose(self, seed, feedback):
        return self._seam.propose(seed, feedback)


def test_seam_identity_error_is_not_swallowed_into_error_rows(tmp_path):
    """C-1, the mirror of ``test_bare_null_generator_is_degenerate``.

    The frozen collector's per-slot ladder is ``except InstrumentRefusal:
    raise`` / ``except InvalidArtifact`` / ``except Exception -> ERROR row``.
    A recipe-drift failure is a CODE BUG, so it must take the first arm and
    abort the round: were :class:`SeamIdentityError` a bare ``Exception``, a
    drifted ``_rederive_triple`` would instead produce an all-``error``
    corpus that passes the strict loader and is scored as a scientific
    verdict (§7.5's boundary — a code bug rendered as science).
    """
    geom = _tiny_geometry()

    def factory(stream, cidx, batches):
        return _DriftedSeamGen(geom)

    # the BEHAVIORAL half first, so a mutation back to a bare Exception
    # reddens on what actually goes wrong (ERROR rows) rather than only on
    # the class-hierarchy assertion below
    with pytest.raises(SeamIdentityError):
        _mini_round(factory, tmp_path)

    ledger = tmp_path / "a9seam_corpus.jsonl"
    committed = (
        [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        if ledger.exists()
        else []
    )
    assert not [r for r in committed if r.get("status") == "error"], committed
    assert issubclass(SeamIdentityError, InstrumentRefusal)


#: geometry shared by the nuisance/drift decorator tests below — bigger
#: than the Task 1 mini-round shape (which they extend, not replace, via
#: _mini_round's new k_pairs/h_blocks/slots_per_block kwargs) because
#: these tests need enough realized slots for the class-realization and
#: drift-gap statistics to be meaningful.
_WIDE_K_PAIRS = 4
_WIDE_H_BLOCKS = 4
_WIDE_SLOTS_PER_BLOCK = 6

#: the drift-gap tests need much larger per-parity sample counts than the
#: injection-realization tests: at delta=0.6 the target gap is delta=0.6
#: (ledger Ruling 4 — substitution probability = delta, not delta/2) and
#: the ±0.04 tolerance is an ABSOLUTE width, so the per-half Bernoulli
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


class _FixedUniformGenerator(_C4NuisanceDriftGenerator):
    """Test-only override of ``_uniform`` (F1, review round 2): replays a
    fixed, caller-supplied sequence of uniform draws instead of the real
    CRN-keyed ``random.Random(key).random()``, so the injection zone
    dispatch ORDER can be pinned directly rather than merely witnessing
    that each zone is individually reachable somewhere in a large corpus."""

    def __init__(self, *, uniforms: list[float], **kwargs):
        super().__init__(**kwargs)
        self._fixed_uniforms = list(uniforms)
        self._uniform_calls = 0

    def _uniform(self, key: str) -> float:
        value = self._fixed_uniforms[self._uniform_calls]
        self._uniform_calls += 1
        return value


def test_injection_zone_order_is_pinned():
    """(F1, review round 2) Pins the injection zone dispatch order
    abstain -> error -> dup -> invalid -> normal against
    NuisanceRates(0.1, 0.1, 0.1, 0.1)'s cumulative thresholds
    (0.1, 0.2, 0.3, 0.4) — swapping the dup and invalid zones in the
    implementation passed all 9 tests before this witness existed, since
    every prior test only checked that SOME slot in each class was
    realized somewhere in a large corpus, never that a specific draw
    value maps to a specific zone in the specified order."""
    geom = _tiny_geometry()
    rates = NuisanceRates(0.1, 0.1, 0.1, 0.1)
    gen = _FixedUniformGenerator(
        geom=geom,
        corpus_seed=1,
        rnd=0,
        stream="a_own",
        cidx=0,
        batches=[_mini_batch(1), _mini_batch(2)],
        rates=rates,
        drift=None,
        slots_per_block=4,
        h_blocks=2,
        uniforms=[0.95, 0.05, 0.15, 0.25, 0.35, 0.45],
    )

    # u=0.95 (>= t_invalid=0.4): normal seam path — primes last_success
    primed = gen.propose(100, [])
    assert primed is not None
    assert primed.params is not None

    # u=0.05 (< t_abstain=0.1): abstain
    assert gen.propose(101, []) is None

    # u=0.15 (< t_error=0.2): injected error, not silently swallowed
    with pytest.raises(A9InjectedError):
        gen.propose(102, [])

    # u=0.25 (< t_dup=0.3): re-emits the LAST successful proposal verbatim
    dup = gen.propose(103, [])
    assert dup is primed
    assert dup.params == primed.params

    # u=0.35 (< t_invalid=0.4): the frozen bare proposal — params is None
    invalid = gen.propose(104, [])
    assert invalid is not None
    assert invalid.params is None

    # u=0.45 (>= t_invalid=0.4): normal seam path again
    normal = gen.propose(105, [])
    assert normal is not None
    assert normal.params is not None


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
    eligible proposal on even units, EACH at probability delta (ledger
    Ruling 4 — the FULL delta, not delta/2). Nuisance rates are held at
    zero here to isolate the drift effect (drift only ever substitutes on
    the nuisance decorator's "normal path" in the first place).

    Target value: with an undrifted baseline ineligible rate B common to
    both halves (by symmetry), the realized shares are
    odd = (1-delta)*B + delta*1 = B + delta*(1-B) and
    even = (1-delta)*B + delta*0 = B - delta*B, so
    gap = odd - even = delta*(1-B) + delta*B = delta exactly (the B terms
    cancel) — independent of the base rate. This IS the registered
    binding quantity Delta_detect (ledger Ruling 4, correcting an earlier
    delta/2-per-half draft that produced gap=delta/2)."""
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
    assert gap == pytest.approx(delta, abs=0.04)


def test_drift_parity_symmetric_gap_near_zero_marginal_rises(tmp_path):
    """§Step 5 witness (H1'). parity_symmetric applies the certain-
    ineligible substitution to BOTH parities (probability delta each,
    ledger Ruling 4) — the between-half gap should be ~0 while the
    marginal ineligible rate rises by ~delta*(1-B) above the undrifted
    baseline."""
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
    # (F2, review round 2) magnitude, not just direction: halving the
    # substitution probability (a mutation that still leaves gap ~= 0,
    # since BOTH halves get the same probability either way) passed the
    # direction-only check above. drifted = (1-delta)*b + delta*1, so
    # drifted - baseline = delta*(1 - baseline), independent of which
    # empirical baseline estimate b is plugged in.
    assert drifted_marginal - baseline_marginal == pytest.approx(
        delta * (1 - baseline_marginal), abs=0.04
    )


class _FixedDriftUniformGenerator(_C4NuisanceDriftGenerator):
    """Test-only override of ``_drift_uniform`` (M4 fix, review round 2):
    replays a fixed, caller-supplied sequence of drift-substitution draws
    instead of the real CRN-keyed ``random.Random(key).random()``, so the
    parity_symmetric branch's substitution THRESHOLD can be pinned exactly
    at ``drift.delta`` — mirrors ``_FixedUniformGenerator``'s approach to
    pinning the nuisance zone dispatch order (M1)."""

    def __init__(self, *, drift_uniforms: list[float], **kwargs):
        super().__init__(**kwargs)
        self._fixed_drift_uniforms = list(drift_uniforms)
        self._drift_calls = 0

    def _drift_uniform(self, key: str) -> float:
        value = self._fixed_drift_uniforms[self._drift_calls]
        self._drift_calls += 1
        return value


def test_drift_parity_symmetric_threshold_is_pinned():
    """(M4, review round 2) Pins the parity_symmetric substitution
    THRESHOLD exactly at ``drift.delta``, on BOTH parity halves — a draw
    just under delta must substitute the certain-ineligible proposal
    (taxonomy "a9_drift_ineligible"); a draw just over must fall through
    to the ordinary seam proposal (taxonomy "null_jitter", per
    NullJitterGenerator.taxonomy in generators.py). Complements
    ``test_drift_parity_symmetric_gap_near_zero_marginal_rises``'s
    statistical magnitude check with a single deterministic draw pair per
    parity: mutating the comparison from ``roll < drift.delta`` to
    ``roll < drift.delta / 2`` or ``roll < 2 * drift.delta`` moves the
    substitution boundary away from these two pinned draws and flips at
    least one of the four assertions below, regardless of sample size."""
    geom = _tiny_geometry()
    rates = NuisanceRates(0.0, 0.0, 0.0, 0.0)
    delta = 0.3
    drift = DriftSpec(kind="parity_symmetric", stream="a_own", delta=delta)
    batches = [_mini_batch(1), _mini_batch(2)]

    for cidx in (0, 1):  # BOTH parity halves — symmetric kind treats them identically
        gen = _FixedDriftUniformGenerator(
            geom=geom,
            corpus_seed=1,
            rnd=0,
            stream="a_own",
            cidx=cidx,
            batches=batches,
            rates=rates,
            drift=drift,
            slots_per_block=4,
            h_blocks=2,
            drift_uniforms=[delta - 0.01, delta + 0.01],
        )

        # roll = delta - 0.01 < delta: substitutes the certain-ineligible proposal
        substituted = gen.propose(100, [])
        assert substituted is not None
        assert substituted.taxonomy == "a9_drift_ineligible"

        # roll = delta + 0.01 >= delta: falls through to the ordinary seam proposal
        not_substituted = gen.propose(101, [])
        assert not_substituted is not None
        assert not_substituted.taxonomy == "null_jitter"
