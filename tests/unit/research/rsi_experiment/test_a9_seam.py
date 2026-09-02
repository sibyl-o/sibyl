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


def _mini_round(generator_factory, tmp_path, *, rnd: int = 0):
    """Bind ``generator_factory`` into ``collect_a7_round`` at the
    test_a7_collector.py mini-round shape. Returns (committed-row map,
    config) — never touches the frozen collector's internals, only its
    public seam."""
    cc = A7CollectionConfig(
        master_seed=20260828,
        k_pairs=_K_PAIRS,
        h_blocks=_H_BLOCKS,
        slots_per_block=_SLOTS_PER_BLOCK,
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
