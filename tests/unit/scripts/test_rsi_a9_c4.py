"""A9 C4 calibration driver (``scripts/rsi_a9_c4.py``) — unit pins.

Every test here drives the driver's PURE decision logic, or its
orchestration through the ``_TestOverrides`` scale seam. **No test may
require the real run-3 geometry** (``data/research/rsi_run3/
rsi_geometry.npz``, sha ``73e15603…``): that artifact lives on gmk and is
absent from this checkout, so the tests inject a tiny hand-built
:class:`FittedGeometry` (the ``test_a9_seam.py`` mini-harness idiom,
replicated here rather than imported across test packages — ``tests/`` is
not a package, so a cross-package test import would depend on pytest's
rootdir insertion) plus a file whose sha the overrides pin, and the
geometry precondition then runs for real against THAT file.

The corpora built by ``_grid_corpus`` are hand-written A7 rows, not
collected ones: the split-half statistic is a function of the composition
grid alone, so a hand-built grid is the only way to pin a d_max at an
exact value (Ruling 10's unit discrimination needs d_max strictly between
``tau`` and ``100*tau`` in band units — unreachable by sampling).
"""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import importlib.util
import inspect
import json
import math
import os
import random
import re
import shutil
import stat
import sys
import textwrap
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pytest

from sibyl.monitoring.exit_contract import lint_launch_text
from sibyl.research.rsi_experiment import a9_stats
from sibyl.research.rsi_experiment.a7_collector import (
    A7_CORPUS_SCHEMA_VERSION,
    A7_STREAMS,
    world_block_id,
)
from sibyl.research.rsi_experiment.a7_constants import TOKEN_RENDERINGS, margin_bucket
from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
from sibyl.research.rsi_experiment.a9_seam import A9DriftRefusal
from sibyl.research.rsi_experiment.collector import unit_map
from sibyl.research.rsi_experiment.gate import EventBatch
from sibyl.research.rsi_experiment.generators import FittedGeometry

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "scripts" / "rsi_a9_c4.py"
_spec = importlib.util.spec_from_file_location("rsi_a9_c4", _SCRIPT)
assert _spec is not None and _spec.loader is not None
drv = importlib.util.module_from_spec(_spec)
# registered BEFORE exec: `from __future__ import annotations` makes every
# dataclass field annotation a string, and `dataclasses` resolves them through
# `sys.modules[cls.__module__]` — an unregistered module makes that lookup None.
sys.modules["rsi_a9_c4"] = drv
_spec.loader.exec_module(drv)


# ---------------- synthetic corpora ---------------------------------------


def _row(*, stream: str, rnd: int, cidx: int, block: int, slot: int, status: str, k_pairs: int):
    pair, arm = unit_map(cidx, k_pairs=k_pairs)
    param_statuses = {
        "gated_scored",
        "duplicate",
        "ineligible_identity",
        "ineligible_tail_floor",
        "ineligible_proximity",
    }
    params = None
    if status in param_statuses:
        params = {
            "nu": 3.0 + 0.001 * (((cidx * 97 + block) * 101 + slot) % 9000),
            "scale_mult": 1.0,
            "shift_sd": 0.0,
        }
    if status == "gated_scored":
        token = TOKEN_RENDERINGS["m3"]  # margin_bucket(0.0) == "m3"
    elif status == "duplicate":
        token = TOKEN_RENDERINGS["duplicate"]
    else:
        token = TOKEN_RENDERINGS["ineligible"]
    return {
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
        "invalid_text": None,
        "fingerprint": None,
        "score_s_bits": 0.0 if status == "gated_scored" else None,
        "leg_d_bits": {f"leg{i}": 0.0 for i in range(11)} if status == "gated_scored" else None,
        "distance_nats": None,
        "fed_token": token,
        "world_block_id": world_block_id(rnd=rnd, cidx=cidx, block=block),
        "donor_index": None,
        "cell_permutation": None,
        "fed_history_hash": "0" * 16,
        "payload_hash": "0" * 16 if params else None,
        "model_id": "a9-c4-test",
        "instrument_sha": "deadbeefdeadbeef",
        "ts": "2026-09-02T00:00:00+00:00",
    }


def _grid_corpus(
    status_of, *, k_pairs: int = 1, h_blocks: int = 2, slots_per_block: int = 20, n_rounds: int = 1
) -> A7Corpus:
    rows = [
        _row(
            stream=stream,
            rnd=rnd,
            cidx=cidx,
            block=block,
            slot=slot,
            status=status_of(stream, rnd, cidx, block, slot),
            k_pairs=k_pairs,
        )
        for stream in ("f", "a_own", "a_null")
        for rnd in range(n_rounds)
        for cidx in range(k_pairs * 2)
        for block in range(h_blocks)
        for slot in range(slots_per_block)
    ]
    return A7Corpus(rows, k_pairs=k_pairs, h_blocks=h_blocks, slots_per_block=slots_per_block)


def _error_row_corpus(text: str | None) -> A7Corpus:
    """A grid whose ``f``/even/0/0 slot is an ERROR row carrying ``text`` as
    its ``invalid_text`` — the field the frozen collector stamps
    ``"error: {ExcName}: {msg}"`` into (a7_collector.py's ``except
    Exception`` arm)."""

    def status_of(stream, rnd, cidx, block, slot):
        if stream == "f" and cidx == 0 and block == 0 and slot == 0:
            return "error"
        return "gated_scored"

    corpus = _grid_corpus(status_of)
    for row in corpus.rows:
        if row["status"] == "error":
            row["invalid_text"] = text
    return corpus


def _one_ineligible_corpus() -> A7Corpus:
    """f/even carries exactly 1 ineligible of its 40 slots; everything else
    is gated. d(f, gated_scored) == d(f, ineligible) == 1/40 == 0.025 and
    every other cell is 0, so ``d_max == 0.025`` EXACTLY (a power of two
    over 40 — representable, so the flip band arithmetic is exact)."""

    def status_of(stream, rnd, cidx, block, slot):
        if stream == "f" and cidx == 0 and block == 0 and slot == 0:
            return "ineligible_identity"
        return "gated_scored"

    return _grid_corpus(status_of)


# ---------------- mini geometry (no real npz anywhere) ---------------------


def _mini_batch(seed: int) -> EventBatch:
    rng = random.Random(seed % (2**31))
    ladders: list[np.ndarray] = []
    realized: list[int] = []
    days: list[object] = []
    for i in range(8):
        raw = np.array([rng.random() + 0.1 for _ in range(4)])
        ladders.append(raw / raw.sum())
        realized.append(rng.randrange(4))
        days.append(i % 2)
    return EventBatch(ladders, realized, days)


def _tiny_geometry(n: int = 8) -> FittedGeometry:
    lo = np.array([-np.inf, -0.5, 0.0, 0.5])
    hi = np.array([-0.5, 0.0, 0.5, np.inf])
    return FittedGeometry([0.0] * n, [1.0] * n, [lo] * n, [hi] * n)


def _mini_env(tmp_path: Path, **over):
    """A miniature but otherwise REAL run environment.

    ``repo_root`` deliberately stays the real checkout, so the freeze tripwire
    re-hashes the 27 genuine frozen surfaces and the operator-signature check
    reads the genuine pre-registration on every orchestration test. Only three
    things are redirected: the sealed-corpus root (so a test can plant a fake
    ``rsi_run4_a7`` without touching the tree), the geometry (a real FILE whose
    sha the overrides pin, loaded by a tiny in-memory loader — the run-3 npz is
    on gmk, not here), and the study scale.
    """
    geo = tmp_path / "geometry.npz"
    geo.write_bytes(b"not-really-an-npz-but-its-sha-is-pinned")
    defaults = {
        "k_pairs": 2,
        "h_blocks": 2,
        "slots_per_block": 4,
        "n_rounds": 1,
        "b_resamples": 20,
        "r0": 2,
        "r1": 2,
        "r1_prime": 1,
        "tau_hat_corpora": 1,
        "n_perm": 5,
        "geometry_sha256": drv.sha256_file(geo),
        "geometry_loader": lambda path: (_mini_batch(0), _tiny_geometry()),
        "sealed_corpus_root": tmp_path / "fleet",
    }
    defaults.update(over)
    ov = drv._TestOverrides(**defaults)
    cfg = drv._RunConfig(out_dir=tmp_path / "out", geometry=geo)
    return cfg, ov


# ---------------- §4.1 / §4.3 gated literals -------------------------------


def test_gated_literals_are_the_registered_values():
    assert drv.A9_MASTER_SEED == 20260902
    assert drv.B_RESAMPLES == 10000
    assert drv.R0 == 1000
    assert drv.R1 == 1000
    assert drv.R1_PRIME == 200
    assert drv.NUISANCE_CELLS == (0.5, 1.0, 2.0)
    assert drv.TAU_MAX == 0.100
    assert drv.VALIDITY_BAND == (0.030, 0.130)
    assert drv.FF_GATE_INTERVAL == (0.05, 0.15)
    assert drv.POW_FLOOR == 0.80
    assert drv.DELTA_DETECT == 0.100
    assert drv.EPS_PP == 1e-6
    c = drv.NUISANCE_CENTRES
    assert (c.p_abstain, c.p_error, c.p_dup, c.p_invalid) == (0.00234, 0.00208, 0.00538, 0.00946)


def test_worst_case_corpus_count_is_the_registered_3202():
    """§6.1.6: ``1 + 1 + 2R₀ + R₁ + R₁′``. DERIVED from R₀/R₁/R₁′, then
    pinned against the registered literal — a duplicated-literal tripwire
    in the A7 driver's own style."""
    assert drv.worst_case_corpus_count(drv._TestOverrides()) == 3202


def test_seed_protocol_matches_the_registered_formula_verbatim():
    import hashlib

    for r in (0, 1, 1001, 2001, 3200):
        want = (
            int.from_bytes(hashlib.sha256(f"a9-c4|20260902|{r}".encode()).digest()[:8], "big")
            % 2**32
        )
        assert drv.seed_for(r) == want
    want_boot = (
        int.from_bytes(hashlib.sha256(b"a9-c4-bootstrap|20260902").digest()[:8], "big") % 2**32
    )
    assert drv.bootstrap_seed() == want_boot


def test_analysis_families_are_the_registered_closed_intervals():
    fams = drv.analysis_families(drv._TestOverrides())
    assert list(fams["h0"]) == list(range(1, 1001))
    assert list(fams["h1"]) == list(range(2001, 3001))
    assert list(fams["h1_prime"]) == list(range(3001, 3201))
    for name, rng in fams.items():
        assert drv.SACRIFICIAL_INDEX not in rng, name


def test_analysis_families_refuse_if_an_allocation_would_swallow_1001():
    """§4.3: the driver ASSERTS the exclusion rather than relying on the
    allocation table. R₀ = 1001 makes ``range(1, 1002)`` contain 1001."""
    ov = dataclasses.replace(drv._TestOverrides(), r0=1001)
    with pytest.raises(drv.StructuralRefusal, match="1001"):
        drv.analysis_families(ov)


def test_a_bad_index_allocation_refuses_before_any_corpus_is_generated(tmp_path, monkeypatch):
    """The exclusion is asserted in the FIRST precondition, so a swallowed
    r=1001 cannot cost a sacrificial-corpus generation first."""
    cfg, ov = _mini_env(tmp_path, r0=1001)
    made: list = []
    monkeypatch.setattr(drv, "make_corpus", lambda *a, **k: made.append(k) or None)
    with pytest.raises(drv.StructuralRefusal, match="1001"):
        drv._preflight(cfg, ov)
    assert made == []


def test_module_docstring_records_the_no_partial_resume_rule():
    assert "regenerated whole" in drv.__doc__


# ---------------- Ruling 9: argmax with a relative tolerance --------------


def test_argmax_keys_treats_ulp_ties_as_the_max():
    top = 0.0512345
    dv = {
        ("f", "gated_scored"): top,
        ("f", "ineligible"): math.nextafter(top, 0.0),  # 1 ULP below
        ("a_own", "gated_scored"): top - 1e-3,
    }
    keys = drv.argmax_keys(dv)
    assert keys == frozenset({("f", "gated_scored"), ("f", "ineligible")})


def test_argmax_keys_all_zero_is_every_key():
    dv = {("f", "gated_scored"): 0.0, ("a_own", "error"): 0.0}
    assert drv.argmax_keys(dv) == frozenset(dv)


def test_detail_split_half_keys_ignores_the_monotone_prong():
    detail = (
        "f/gated_scored: split-half |0.975 - 1.000| > 0.025; "
        "a_null/ineligible: strictly monotone per-round trend [0.1, 0.2, 0.3]; "
        "f/ineligible: split-half |0.025 - 0.000| > 0.025"
    )
    assert drv.detail_split_half_keys(detail) == frozenset(
        {("f", "gated_scored"), ("f", "ineligible")}
    )


def test_detail_split_half_keys_on_a_clean_detail_is_empty():
    assert drv.detail_split_half_keys("stable") == frozenset()


# ---------------- §2.6 seam round-trip ------------------------------------


def test_seam_round_trip_passes_and_pins_the_argmax_set():
    corpus = _one_ineligible_corpus()
    rec = drv.seam_round_trip(corpus, index=1001, family="sacrificial", cell=1.0)
    assert rec["d_max"] == pytest.approx(0.025)
    assert set(map(tuple, rec["argmax_keys"])) == {("f", "gated_scored"), ("f", "ineligible")}
    assert rec["fires_below"] is True
    assert rec["fires_above"] is False


def test_seam_round_trip_refuses_when_argmax_disagrees(monkeypatch):
    corpus = _one_ineligible_corpus()
    monkeypatch.setattr(drv, "argmax_keys", lambda dv, **kw: frozenset({("f", "error")}))
    with pytest.raises(drv.StructuralRefusal, match="argmax"):
        drv.seam_round_trip(corpus, index=1001, family="sacrificial", cell=1.0)


def test_seam_round_trip_pins_the_recomputed_breaching_set_independently(monkeypatch):
    """Ruling 9 asserts TWO equalities against the argmax set. Corrupting only
    the driver's own recomputation must still refuse — otherwise the first
    equality is dead weight the frozen-set check silently covers for."""
    corpus = _one_ineligible_corpus()
    monkeypatch.setattr(drv, "breaching_keys", lambda rates, band: frozenset({("f", "error")}))
    with pytest.raises(drv.StructuralRefusal, match="breaching set"):
        drv.seam_round_trip(corpus, index=1001, family="sacrificial", cell=1.0)


def test_seam_round_trip_pins_the_frozen_reported_set_independently(monkeypatch):
    """The mirror mutant: corrupting only the FROZEN check's reported set must
    still refuse, so the second equality is load-bearing too."""
    corpus = _one_ineligible_corpus()
    monkeypatch.setattr(drv, "detail_split_half_keys", lambda detail: frozenset({("f", "error")}))
    with pytest.raises(drv.StructuralRefusal, match="frozen check's own fired split-half set"):
        drv.seam_round_trip(corpus, index=1001, family="sacrificial", cell=1.0)


def test_seam_round_trip_refuses_when_the_flip_does_not_fire(monkeypatch):
    """The frozen check must FIRE at ``d_max − ε``. A stub that never fires
    proves the low-side assertion is load-bearing."""
    from sibyl.research.rsi_experiment.a7_sufficiency import CeilingResult

    corpus = _one_ineligible_corpus()
    monkeypatch.setattr(
        drv, "check_a7_composition", lambda c, k: CeilingResult("composition", True, "stable")
    )
    with pytest.raises(drv.StructuralRefusal, match="split-half"):
        drv.seam_round_trip(corpus, index=1001, family="sacrificial", cell=1.0)


# ---------------- Ruling 10: composite_fired is PERCENTAGE POINTS ---------


def test_composite_band_units_discriminate_tau_from_100_tau():
    """Ruling 10. ``d_max == 0.025`` and ``tau == 0.065``: at the CORRECT
    call (``band_pp = 100*tau = 6.5`` ⇒ band 0.065) the check does not
    fire; at the wrong-unit call (``band_pp = tau = 0.065`` ⇒ band
    0.00065, a 100× tightening) it does. A single-round corpus makes the
    monotone prong structurally silent (``len(series) < 2``), so the
    disagreement is the split-half prong's alone."""
    from sibyl.research.rsi_experiment.a9_stats import composite_fired

    corpus = _one_ineligible_corpus()
    tau = 0.065
    assert composite_fired(corpus, band_pp=100.0 * tau) is False
    assert composite_fired(corpus, band_pp=tau) is True


def test_driver_evaluates_the_composite_in_percentage_points():
    corpus = _one_ineligible_corpus()
    assert drv.composite_fired_at(corpus, tau=0.065) is False
    assert drv.composite_fired_at(corpus, tau=0.02) is True


# ---------------- report-only numerics ------------------------------------


def test_wilson_ci_pins():
    lo, hi = drv.wilson_ci(50, 100)
    assert lo == pytest.approx(0.4038, abs=1e-4)
    assert hi == pytest.approx(0.5962, abs=1e-4)
    lo0, hi0 = drv.wilson_ci(0, 100)
    # analytically exactly 0 at k=0; the residual is representation dust from
    # `centre - half`, deliberately NOT special-cased away in the estimator
    assert lo0 == pytest.approx(0.0, abs=1e-12)
    assert hi0 == pytest.approx(0.0370, abs=1e-4)
    assert drv.wilson_ci(0, 0) == (0.0, 1.0)


def test_block_icc_is_one_when_blocks_are_pure():
    def status_of(stream, rnd, cidx, block, slot):
        return "ineligible_identity" if (cidx + block) % 2 == 0 else "gated_scored"

    rec = drv.block_icc(_grid_corpus(status_of))
    assert rec["icc"] == pytest.approx(1.0)
    assert rec["design_effect"] == pytest.approx(1.0 + 19 * 1.0)
    assert rec["m"] == 20
    assert rec["class"] == "ineligible"


def test_block_icc_is_minus_one_over_m_minus_one_with_no_between_variance():
    def status_of(stream, rnd, cidx, block, slot):
        return "ineligible_identity" if slot < 10 else "gated_scored"

    rec = drv.block_icc(_grid_corpus(status_of))
    assert rec["icc"] == pytest.approx(-1.0 / 19.0)


def test_ecdf_density_at_q90_and_its_unmeasurable_case():
    """Uniform(0, 1) draws have density 1.0 everywhere, so the ``0.10 /
    (q95 - q85)`` central difference must return 1.0. A degenerate bootstrap
    (every draw identical) is UNMEASURABLE, not infinite — ``None``, never a
    fabricated number."""
    boots = [i / 1000.0 for i in range(1000)]
    assert drv.ecdf_density_at_q90(boots) == pytest.approx(1.0, rel=0.05)
    assert drv.ecdf_density_at_q90([0.5] * 100) is None


# ---------------- §7.1 exit-code mapping ----------------------------------


def test_exit_code_mapping():
    assert drv.exit_code_for("VALID") == 0
    assert drv.exit_code_for("VALID_BUT_VACUOUS") == 2
    assert drv.exit_code_for("INVALID") == 2
    assert drv.exit_code_for("STRUCTURAL_REFUSAL") == 1
    with pytest.raises(ValueError):
        drv.exit_code_for("MAYBE")


# ---------------- §6.1.6 feasibility --------------------------------------


def test_feasibility_records_the_probe_numbers():
    rec = drv.feasibility_record(probe_seconds=10.0, n_corpora=3202, n_corpora_actual=3204)
    assert rec["probe_seconds"] == 10.0
    assert rec["n_corpora_worst_case"] == 3202
    assert rec["n_corpora_actual_worst_case"] == 3204
    assert rec["projected_hours"] == pytest.approx(32020 / 3600.0)
    assert rec["ceiling_hours"] == 24.0


def test_feasibility_refuses_above_the_24h_ceiling():
    with pytest.raises(drv.StructuralRefusal, match="feasibility"):
        drv.feasibility_record(probe_seconds=30.0, n_corpora=3202, n_corpora_actual=3204)


def test_the_registered_formula_gates_and_the_actual_plan_is_disclosed_beside_it():
    """§6.1.6's ``1 + 1 + 2R₀ + R₁ + R₁′ = 3,202`` prices the derivation as ONE
    corpus, but §3.1 step 5 re-doses ``r = 0`` at all THREE nuisance cells, so
    the plan really generates 3,204. Both numbers are pinned, and the GATE is
    the registered one: the projection and the ceiling test read
    ``n_corpora_worst_case`` alone, so a driver that quietly substituted its own
    arithmetic for a registered literal (making the ceiling a fraction harder to
    clear) would be re-parameterizing the study without an amendment.
    """
    ov = drv._TestOverrides()
    assert drv.worst_case_corpus_count(ov) == 3202
    assert drv.actual_worst_case_corpus_count(ov) == 3204
    assert drv.actual_worst_case_corpus_count(ov) - drv.worst_case_corpus_count(ov) == 2

    # the disclosed number reaches the record but NOT the projection or the gate
    rec = drv.feasibility_record(probe_seconds=1.0, n_corpora=3202, n_corpora_actual=999_999)
    assert rec["projected_hours"] == pytest.approx(3202 / 3600.0)
    assert rec["n_corpora_actual_worst_case"] == 999_999
    assert "generation plan" in drv.actual_worst_case_corpus_count.__doc__


# ---------------- §7.5 parameter set --------------------------------------


def test_parameter_set_excludes_the_binding_cell_and_is_byte_stable():
    from sibyl.research.rsi_experiment.a9_artifacts import parameter_set_sha

    ps = drv.parameter_set(drv._TestOverrides())
    # the token itself, not merely the key: §7.5's exclusion is easiest to read
    # off the sealed bytes, so no key or value may even contain it (which is why
    # the tie-break rule is keyed `tau_min_argmax_tie_rule`, not
    # `binding_cell_tie_rule`)
    assert "binding_cell" not in json.dumps(ps)
    assert parameter_set_sha(ps) == parameter_set_sha(drv.parameter_set(drv._TestOverrides()))
    assert ps["tau_max"] == 0.100
    assert ps["pow_floor"] == 0.80
    assert ps["delta_detect"] == 0.100
    assert ps["ff_gate_interval"] == [0.05, 0.15]
    assert ps["validity_band"] == [0.030, 0.130]
    assert ps["master_seed"] == 20260902
    assert ps["index_allocation"]["sacrificial"] == 1001


def test_parameter_set_moves_when_a_registered_parameter_moves():
    from sibyl.research.rsi_experiment.a9_artifacts import parameter_set_sha

    base = parameter_set_sha(drv.parameter_set(drv._TestOverrides()))
    scaled = parameter_set_sha(drv.parameter_set(dataclasses.replace(drv._TestOverrides(), r0=10)))
    assert base != scaled


# ---------------- §6.1 precondition ORDER ---------------------------------


def test_precondition_order_is_the_registered_sequence():
    assert drv.PRECONDITION_ORDER == (
        "parameter_identity",
        "operator_signature",
        "freeze_tripwire",
        "geometry_sha",
        "sealed_corpus_isolation",
        "seam_round_trip_sacrificial",
        "feasibility_probe",
    )


def test_preconditions_run_in_order_and_nothing_generates_before_them(tmp_path, monkeypatch):
    """§6.1's preamble: every precondition is 'verified before any generation'.

    The log interleaves the precondition names with the ONE generation event,
    so the claim is checked against the observed interleaving rather than
    against :data:`PRECONDITION_ORDER` — a test that only compared the trace to
    that constant would still pass if the constant itself were reordered (it
    does; the pinned-sequence test above is what catches that).
    """
    cfg, ov = _mini_env(tmp_path)
    log: list[str] = []
    real_make = drv.make_corpus

    def spy(*args, **kw):
        log.append(f"GENERATE r={kw.get('index')} cell={kw.get('cell')}")
        return real_make(*args, **kw)

    monkeypatch.setattr(drv, "make_corpus", spy)
    for name, fn in list(drv._PRECONDITIONS.items()):

        def wrapped(cfg_, ov_, st_, _name=name, _fn=fn):
            log.append(_name)
            return _fn(cfg_, ov_, st_)

        monkeypatch.setitem(drv._PRECONDITIONS, name, wrapped)

    ctx = drv._preflight(cfg, ov)
    assert ctx.trace == list(drv.PRECONDITION_ORDER)
    generate = [i for i, e in enumerate(log) if e.startswith("GENERATE")]
    assert len(generate) == 1, log
    assert log[generate[0]] == f"GENERATE r={drv.SACRIFICIAL_INDEX} cell=1.0"
    non_generating = {
        "parameter_identity",
        "operator_signature",
        "freeze_tripwire",
        "geometry_sha",
        "sealed_corpus_isolation",
    }
    for name in non_generating:
        assert log.index(name) < generate[0], f"{name} ran after generation: {log}"


def test_sealed_corpus_isolation_refuses_and_nothing_is_generated(tmp_path, monkeypatch):
    cfg, ov = _mini_env(tmp_path)
    sealed = ov.resolved_sealed_root() / drv.SEALED_CORPUS_REL
    sealed.mkdir(parents=True)
    (sealed / "corpus_sealed.jsonl").write_text("{}\n")
    made: list = []
    monkeypatch.setattr(drv, "make_corpus", lambda *a, **k: made.append(k) or None)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "sealed_corpus_isolation"
    assert made == []


def test_operator_signature_refuses_without_the_status_line(tmp_path):
    unsigned = tmp_path / "a9_unsigned.md"
    unsigned.write_text("# A9\n\nSTATUS: DRAFT — unsigned\n")
    cfg, ov = _mini_env(tmp_path, prereg_path=unsigned)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "operator_signature"


def test_the_real_preregistration_carries_the_operator_signature():
    """The signature check is only meaningful if the marker it looks for is the
    one the REGISTERED document actually carries."""
    text = (drv.repo_root() / drv.PREREG_REL).read_text(encoding="utf-8")
    assert drv.PREREG_SIGNATURE_MARKER in text


def test_geometry_sha_mismatch_refuses(tmp_path):
    cfg, ov = _mini_env(tmp_path, geometry_sha256="0" * 64)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "geometry_sha"


def test_freeze_tripwire_covers_the_11_surface_subset():
    """§6.1.2 names 11 frozen surfaces by hand; the driver re-hashes the
    MERGED A7 tables and additionally asserts all 11 are present in them,
    so a table that silently dropped one cannot pass."""
    a7 = drv.a7_driver()
    merged = {**a7.FROZEN_HASHES, **a7.INSTRUMENT_HASHES}
    assert len(drv.REQUIRED_FROZEN_SURFACES) == 11
    assert set(drv.REQUIRED_FROZEN_SURFACES) <= set(merged)


def test_freeze_tripwire_refuses_when_a_required_surface_is_absent(monkeypatch, tmp_path):
    cfg, ov = _mini_env(tmp_path)
    monkeypatch.setattr(
        drv, "REQUIRED_FROZEN_SURFACES", (*drv.REQUIRED_FROZEN_SURFACES, "src/sibyl/nope.py")
    )
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "freeze_tripwire"


# ---------------- §6.1.6 both doses mandatory -----------------------------


def test_h0_family_re_doses_at_1x_when_the_binding_cell_is_not_1x():
    corpus = _one_ineligible_corpus()
    asked: list[tuple[int, float]] = []

    def make(r, *, cell, drift):
        asked.append((r, cell))
        return corpus

    out = drv.collect_h0_family(
        range(1, 4), binding_cell=2.0, tau=0.5, run=drv.serial_task_runner(make)
    )
    # the ORDER of generation is part of the contract, not an accident: the W=1
    # runner must visit binding dose then re-dose, index by index, exactly as
    # the pre-Amendment-1 loop did
    assert asked == [(1, 2.0), (1, 1.0), (2, 2.0), (2, 1.0), (3, 2.0), (3, 1.0)]
    assert out["n_binding"] == 3
    assert out["n_one_x"] == 3


def test_h0_family_skips_the_re_dose_when_the_binding_cell_is_1x():
    corpus = _one_ineligible_corpus()
    asked: list[tuple[int, float]] = []

    def make(r, *, cell, drift):
        asked.append((r, cell))
        return corpus

    out = drv.collect_h0_family(
        range(1, 4), binding_cell=1.0, tau=0.5, run=drv.serial_task_runner(make)
    )
    assert asked == [(1, 1.0), (2, 1.0), (3, 1.0)]
    assert out["ff_gate"] == out["ff_one_x"]
    assert out["discordant_pairs"] == {"binding_only": 0, "one_x_only": 0}


def test_h0_family_refuses_a_short_re_dose_family():
    """§6.1.6: 'a run that cannot produce FF_1.0× is a STRUCTURAL_REFUSAL,
    never a silently smaller study.'"""
    corpus = _one_ineligible_corpus()
    calls = {"n": 0}

    def make(r, *, cell, drift):
        calls["n"] += 1
        if cell == 1.0 and r == 2:
            raise drv.StructuralRefusal("boom", precondition="h0_re_dose")
        return corpus

    with pytest.raises(drv.StructuralRefusal):
        drv.collect_h0_family(
            range(1, 4), binding_cell=2.0, tau=0.5, run=drv.serial_task_runner(make)
        )


# ---------------- §7.5: an ERROR row is §2.4's injection or nothing -------


def test_error_row_scan_matches_the_frozen_collectors_text_format():
    """The scan matches the collector's REAL rendering, not a guess: the
    frozen ``except Exception`` arm writes ``f"error: {type(exc).__name__}:
    {exc}"`` into ``invalid_text``, so the modeled class is checkable by
    name."""
    modeled = "error: A9InjectedError: a9-nuisance injected error at a_null/0/1/0"
    drv.assert_error_rows_are_modeled(_error_row_corpus(modeled), index=1, cell=1.0)

    for foreign in (
        "error: RuntimeError: unmodeled pipeline defect",
        "error: SeamIdentityError: recipe drift",
        "",
        None,
    ):
        with pytest.raises(drv.StructuralRefusal) as exc:
            drv.assert_error_rows_are_modeled(_error_row_corpus(foreign), index=1, cell=1.0)
        assert exc.value.precondition == "unmodeled_error_row"


def test_error_row_scan_matches_the_FROZEN_PREFIX_not_mere_containment():
    """The match is ``text.startswith("error: A9InjectedError: ")``, not
    ``MODELED_ERROR_SIGNATURE in text``. Both rows below CONTAIN the modeled
    class name — a containment test accepts them — and neither is the modeled
    injection: one is a different exception class whose name merely embeds it,
    the other an unmodeled defect whose message quotes it. Exactly the case
    §7.5 forbids: a pipeline defect scored as a datum.
    """
    for impostor in (
        "error: A9InjectedErrorSomethingElse: a subclass this study never modeled",
        "error: RuntimeError: wrapped A9InjectedError: boom",
    ):
        assert drv.MODELED_ERROR_SIGNATURE in impostor, "the containment test would accept this"
        with pytest.raises(drv.StructuralRefusal) as exc:
            drv.assert_error_rows_are_modeled(_error_row_corpus(impostor), index=1, cell=1.0)
        assert exc.value.precondition == "unmodeled_error_row"

    # the prefix the collector really emits — class name + ": " survives its
    # own 200-char truncation, so the prefix is always checkable
    assert f"error: {drv.MODELED_ERROR_SIGNATURE}: " == "error: A9InjectedError: "


@pytest.mark.timeout(180)
def test_make_corpus_accepts_the_modeled_injected_error_rows(tmp_path):
    """The POSITIVE half: a corpus whose ERROR rows are exactly §2.4's
    ``p_error`` injection passes, and the test is not vacuous — the amplified
    cell really does produce ERROR rows."""
    _cfg, ov = _mini_env(tmp_path)
    corpus = drv.make_corpus(
        index=1, cell=50.0, drift=None, ov=ov, geom=_tiny_geometry(), base_batch=_mini_batch(0)
    )
    errors = [r for r in corpus.rows if r["status"] == "error"]
    assert errors, "amplified p_error produced no ERROR rows — the check would be vacuous"
    assert all(drv.MODELED_ERROR_SIGNATURE in (r["invalid_text"] or "") for r in errors)


@pytest.mark.timeout(180)
def test_make_corpus_refuses_an_unmodeled_error_row(tmp_path, monkeypatch):
    """C-1: an unmodeled defect on the proposal path becomes an ERROR *data*
    row in the frozen collector, which the strict loader happily accepts. That
    is a code bug about to be scored as science — refuse instead."""
    _cfg, ov = _mini_env(tmp_path)
    real_builder = drv.make_c4_generator_factory

    class _ForeignErrorGen:
        def __init__(self, inner):
            self._inner = inner
            self._n = 0

        def propose(self, seed, feedback):
            self._n += 1
            if self._n % 3 == 0:
                raise RuntimeError("unmodeled pipeline defect")
            return self._inner.propose(seed, feedback)

    def builder(geom, **kw):
        inner = real_builder(geom, **kw)
        return lambda stream, cidx, batches: _ForeignErrorGen(inner(stream, cidx, batches))

    monkeypatch.setattr(drv, "make_c4_generator_factory", builder)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.make_corpus(
            index=1, cell=1.0, drift=None, ov=ov, geom=_tiny_geometry(), base_batch=_mini_batch(0)
        )
    assert exc.value.precondition == "unmodeled_error_row"
    assert "RuntimeError" in str(exc.value)


@pytest.mark.timeout(180)
def test_make_corpus_maps_an_instrument_refusal_to_a_structural_refusal(tmp_path, monkeypatch):
    """The other arm of ``make_corpus``'s refusal mapping: an
    ``InstrumentRefusal`` (``A9DriftRefusal``, ``SeamIdentityError``, or any
    frozen-collector refusal) aborts the corpus loudly."""
    _cfg, ov = _mini_env(tmp_path)

    class _RefusingGen:
        def propose(self, seed, feedback):
            raise A9DriftRefusal("redraw budget exhausted")

    monkeypatch.setattr(
        drv, "make_c4_generator_factory", lambda geom, **kw: lambda s, c, b: _RefusingGen()
    )
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.make_corpus(
            index=1, cell=1.0, drift=None, ov=ov, geom=_tiny_geometry(), base_batch=_mini_batch(0)
        )
    assert exc.value.precondition == "corpus_generation"
    assert "instrument refusal" in str(exc.value)


# ---------------- §4.4 the sealed root is never WRITTEN to ----------------


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_out_dir_under_an_existing_sealed_root_refuses_and_writes_nothing(tmp_path):
    """§4.4: ``run()`` must mkdir the out-dir before the preflight so a
    refusal outcome can persist — which means an out-dir inside the sealed
    root would be created, and ``verdict.json``/``manifest.json`` deposited
    there, before any precondition could object."""
    cfg, ov = _mini_env(tmp_path)
    sealed = ov.resolved_sealed_root() / drv.SEALED_CORPUS_REL
    sealed.mkdir(parents=True)
    (sealed / "corpus_sealed.jsonl").write_text('{"sealed": true}\n')
    before = _tree_bytes(sealed)

    rc = drv.run(dataclasses.replace(cfg, out_dir=sealed / "a9_out"), ov)
    assert rc == 1
    assert _tree_bytes(sealed) == before
    assert not (sealed / "a9_out").exists()


def test_out_dir_under_a_not_yet_created_sealed_root_refuses(tmp_path):
    """The path guard is pure path arithmetic, not an ``exists()`` test — the
    dangerous case is precisely the one where the mkdir would CREATE the
    sealed path."""
    cfg, ov = _mini_env(tmp_path)
    sealed = ov.resolved_sealed_root() / drv.SEALED_CORPUS_REL
    assert not sealed.exists()

    assert drv.run(dataclasses.replace(cfg, out_dir=sealed / "deep" / "out"), ov) == 1
    assert not sealed.exists()

    # the sealed root ITSELF, and the geometry argument, are refused too
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.validate_paths(dataclasses.replace(cfg, out_dir=sealed), ov)
    assert exc.value.precondition == "path_isolation"
    with pytest.raises(drv.StructuralRefusal):
        drv.validate_paths(dataclasses.replace(cfg, geometry=sealed / "geometry.npz"), ov)


def test_a_legitimate_out_dir_still_persists_its_refusal_outcome(tmp_path):
    """The guard must not cost the property it is ordered around: an out-dir
    OUTSIDE the sealed root still gets its refusal sealed to disk."""
    cfg, ov = _mini_env(tmp_path)
    (ov.resolved_sealed_root() / drv.SEALED_CORPUS_REL).mkdir(parents=True)
    assert drv.run(cfg, ov) == 1
    assert json.loads((cfg.out_dir / "verdict.json").read_text())["verdict"] == "STRUCTURAL_REFUSAL"


# ---------------- §7.5 the parameter FILE of record -----------------------


@pytest.mark.timeout(180)
def test_the_parameter_file_is_written_and_its_sha_is_the_parameter_sha(tmp_path):
    """§7.5: "the file's path and its sha256 are recorded in manifest.json for
    every attempt, so parameter identity across attempts is checkable from the
    artifacts rather than asserted". A sha with no file is not checkable.

    ``write_sealed`` and ``parameter_set_sha`` both hash ``canonical_json`` of
    the same dict, so the digests are definitionally equal — VERIFIED here
    rather than assumed, because that equality is the whole reason the file
    can serve as the check.
    """
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)
    path = cfg.out_dir / drv.PARAMETER_FILE_NAME
    assert path.exists()
    assert json.loads(path.read_text()) == drv.parameter_set(ov)

    attempt = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]
    recorded = attempt["metadata"]["parameter_file"]
    assert recorded["path"] == str(path)
    assert (
        recorded["sha256"] == attempt["param_sha"] == drv.parameter_set_sha(drv.parameter_set(ov))
    )
    assert attempt["artifacts"][drv.PARAMETER_FILE_NAME] == recorded["sha256"]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == recorded["sha256"], (
        "the recorded sha must be of the BYTES on disk, not of a parallel encoding"
    )


def test_seal_parameter_file_refuses_a_smuggled_binding_cell_and_writes_nothing(tmp_path):
    """§7.5's binding-cell exclusion must guard the FILE, not only the sha
    recorded beside it. ``write_sealed`` is a general-purpose sealer, so a
    future caller routing a parameter set straight to it would put an
    inadmissible set on disk under the name the manifest calls the attempt's
    identity. The guard runs BEFORE the write: nothing is created."""
    cfg, _ov = _mini_env(tmp_path)
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    smuggled = {"r0": 1000, "index_allocation": {"binding_cell": 2.0}}
    with pytest.raises(ValueError, match="binding_cell"):
        drv.seal_parameter_file(cfg, smuggled)
    assert not (cfg.out_dir / drv.PARAMETER_FILE_NAME).exists()


@pytest.mark.timeout(180)
def test_the_parameter_file_is_written_on_the_refusal_path_too(tmp_path):
    """ "for every attempt" — a refusal is an attempt."""
    cfg, ov = _mini_env(tmp_path)
    (ov.resolved_sealed_root() / drv.SEALED_CORPUS_REL).mkdir(parents=True)
    assert drv.run(cfg, ov) == 1
    attempt = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]
    assert attempt["metadata"]["parameter_file"]["sha256"] == attempt["param_sha"]
    assert (cfg.out_dir / drv.PARAMETER_FILE_NAME).exists()


# ---------------- §7.1 the gated thresholds live in TWO places ------------


def test_a9_stats_verdict_thresholds_are_the_drivers_registered_constants():
    """``a9_stats.verdict`` hardcodes the §7.1 predicate's bounds while the
    driver names them as constants. Two copies of a gated literal is exactly
    the drift §7.5 forbids, so pin them equal — by the SET of float literals
    in the frozen predicate's source, and by boundary behaviour wherever a
    bound is separately observable through ``verdict`` itself.
    """
    literals = {
        node.value
        for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(a9_stats.verdict))))
        if isinstance(node, ast.Constant) and isinstance(node.value, float)
    }
    assert literals == {
        drv.VALIDITY_BAND[0],
        drv.VALIDITY_BAND[1],
        drv.TAU_MAX,
        drv.FF_GATE_INTERVAL[0],
        drv.FF_GATE_INTERVAL[1],
        drv.POW_FLOOR,
    }

    eps = 1e-9
    ok = {"tau": 0.05, "ff_gate": 0.10, "pow_": 0.9}
    # validity-band floor and the τ_max window: inclusive, and INVALID outside
    assert a9_stats.verdict(tau_min=drv.VALIDITY_BAND[0], **ok) == "VALID"
    assert a9_stats.verdict(tau_min=drv.VALIDITY_BAND[0] - eps, **ok) == "INVALID"
    assert a9_stats.verdict(tau_min=drv.TAU_MAX, **ok) == "VALID"
    assert a9_stats.verdict(tau_min=drv.TAU_MAX + eps, **ok) == "INVALID"
    # FF_gate interval, both edges
    mid = {"tau": 0.05, "tau_min": 0.05, "pow_": 0.9}
    for edge, outside in (
        (drv.FF_GATE_INTERVAL[0], drv.FF_GATE_INTERVAL[0] - eps),
        (drv.FF_GATE_INTERVAL[1], drv.FF_GATE_INTERVAL[1] + eps),
    ):
        assert a9_stats.verdict(ff_gate=edge, **mid) == "VALID"
        assert a9_stats.verdict(ff_gate=outside, **mid) == "INVALID"
    # the POW floor separates VALID from VALID_BUT_VACUOUS, never INVALID
    base = {"tau": 0.05, "tau_min": 0.05, "ff_gate": 0.10}
    assert a9_stats.verdict(pow_=drv.POW_FLOOR, **base) == "VALID"
    assert a9_stats.verdict(pow_=drv.POW_FLOOR - eps, **base) == "VALID_BUT_VACUOUS"


# ---------------- §6.2 launch contract ------------------------------------


def test_launch_block_lints_clean():
    assert lint_launch_text(drv.launch_block(), source="rsi_a9_c4 --help") == []
    assert "SuccessExitStatus=2" in drv.launch_block()
    assert "sibyl-a9-c4" in drv.launch_block()


def test_help_epilog_carries_the_launch_block(capsys):
    with pytest.raises(SystemExit) as exc:
        drv.main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "systemd-run" in out
    assert lint_launch_text(out, source="--help") == []


# ---------------- orchestration end-to-end (miniature) --------------------


@pytest.mark.timeout(180)
def test_miniature_run_writes_every_artifact_and_maps_its_own_exit_code(tmp_path):
    cfg, ov = _mini_env(tmp_path)
    rc = drv.run(cfg, ov)
    out = cfg.out_dir
    for name in drv.ARTIFACT_NAMES:
        assert (out / name).exists(), name
    verdict = json.loads((out / "verdict.json").read_text())
    assert verdict["verdict"] in {"VALID", "VALID_BUT_VACUOUS", "INVALID"}
    assert verdict["deciding_quantity"]
    assert rc == drv.exit_code_for(verdict["verdict"])
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["attempts"][-1]["metadata"]["feasibility"]["probe_seconds"] >= 0.0
    assert manifest["attempts"][-1]["binding_cell"] in drv.NUISANCE_CELLS
    assert len(manifest["attempts"][-1]["metadata"]["frozen_surface_sha256"]) >= 11


@pytest.mark.timeout(180)
def test_seam_records_are_not_duplicated_and_exclude_the_sacrificial_corpus(tmp_path):
    """The sacrificial corpus rides its own key — repeating it inside
    ``per_corpus`` would make r=1001 look like a member of an analysis family
    §4.3 asserts it out of. And when the binding cell IS 1.0×, no re-dose
    happened, so ``h0["one_x"]`` holds the SAME records as ``h0["binding"]``:
    writing them twice would invent corpora that were never generated."""
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)
    seam = json.loads((cfg.out_dir / "c4_seam_verification.json").read_text())

    assert seam["sacrificial"]["index"] == drv.SACRIFICIAL_INDEX
    per_corpus = seam["per_corpus"]
    assert per_corpus
    assert drv.SACRIFICIAL_INDEX not in {rec["index"] for rec in per_corpus}

    keys = [(rec["family"], rec["index"], rec["cell"]) for rec in per_corpus]
    assert len(keys) == len(set(keys)), "a corpus is recorded twice"

    binding_cell = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1][
        "binding_cell"
    ]
    re_dosed = binding_cell != 1.0
    assert seam["one_x"] == ("distinct_records_in_per_corpus" if re_dosed else "same_as_binding")
    assert any(rec["family"] == "h0_1.0x" for rec in per_corpus) is re_dosed


@pytest.mark.timeout(180)
def test_h0_one_x_seam_records_are_written_once_when_the_binding_cell_is_1x(tmp_path, monkeypatch):
    """The mini environment's derivation does not happen to bind at 1.0×, so
    the aliasing branch needs forcing: with ``binding_cell == 1.0`` no re-dose
    runs and ``h0["one_x"] is h0["binding"]``, and the per-corpus list must
    still name each corpus exactly once."""
    cfg, ov = _mini_env(tmp_path)
    real_derive = drv.derive_tau
    monkeypatch.setattr(drv, "derive_tau", lambda per_cell: (*real_derive(per_cell)[:2], 1.0))
    drv.run(cfg, ov)

    seam = json.loads((cfg.out_dir / "c4_seam_verification.json").read_text())
    assert seam["one_x"] == "same_as_binding"
    assert not [rec for rec in seam["per_corpus"] if rec["family"] == "h0_1.0x"]
    keys = [(rec["family"], rec["index"], rec["cell"]) for rec in seam["per_corpus"]]
    assert len(keys) == len(set(keys))
    oc = json.loads((cfg.out_dir / "c4_operating_characteristics.json").read_text())
    assert oc["re_dosed_at_1.0x"] is False


@pytest.mark.timeout(180)
def test_d_max_lists_carry_their_corpus_index(tmp_path):
    """§6.3 asks for "the d_max values"; keying each by its ``r`` is additive
    and makes the correspondence readable from the artifact rather than
    inferred from list position."""
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)
    oc = json.loads((cfg.out_dir / "c4_operating_characteristics.json").read_text())
    power = json.loads((cfg.out_dir / "c4_power.json").read_text())
    fams = drv.analysis_families(ov)

    for entries, want in ((oc["d_max_binding"], fams["h0"]), (power["d_max"], fams["h1"])):
        assert [sorted(e) for e in entries] == [["d_max", "r"]] * len(entries)
        assert [e["r"] for e in entries] == list(want)
        assert all(isinstance(e["d_max"], float) for e in entries)


def test_finite_or_none_maps_undefined_correlations_to_null():
    assert drv.finite_or_none(0.5) == 0.5
    assert drv.finite_or_none(float("nan")) is None
    assert drv.finite_or_none(float("inf")) is None


@pytest.mark.timeout(180)
def test_sealed_artifacts_are_strict_json(tmp_path):
    """``json.dumps`` emits bare ``NaN``/``Infinity`` tokens by default, which
    are not JSON and which any non-Python reader of these artifacts of record
    rejects. An undefined cross-stream correlation must arrive as ``null``."""
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)
    for name in drv.ARTIFACT_NAMES:
        raw = (cfg.out_dir / name).read_text()
        assert "NaN" not in raw, name
        assert "Infinity" not in raw, name
    diagnostics = json.loads((cfg.out_dir / "c4_diagnostics.json").read_text())
    assert diagnostics["cross_stream_class_corr"]


@pytest.mark.timeout(180)
def test_parameter_sha_is_recorded_per_attempt_and_stable_across_runs(tmp_path):
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)
    drv.run(cfg, ov)
    manifest = json.loads((cfg.out_dir / "manifest.json").read_text())
    assert [a["attempt"] for a in manifest["attempts"]] == [1, 2]
    shas = {a["param_sha"] for a in manifest["attempts"]}
    assert len(shas) == 1


@pytest.mark.timeout(180)
def test_a_re_run_with_changed_parameters_refuses(tmp_path):
    """§7.5: re-runs after a refusal must be parameter-identical."""
    cfg, ov = _mini_env(tmp_path)
    assert drv.run(cfg, ov) in (0, 2)
    rc = drv.run(cfg, dataclasses.replace(ov, r1_prime=2))
    assert rc == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["verdict"] == "STRUCTURAL_REFUSAL"
    assert verdict["deciding_quantity"] == "precondition:parameter_identity"
    # the refusal APPENDS to the lineage rather than rewriting it as attempt 1
    # — the history §7.5 makes the refusal checkable against must survive it
    manifest = json.loads((cfg.out_dir / "manifest.json").read_text())
    assert len(manifest["attempts"]) == 2
    assert [a["attempt"] for a in manifest["attempts"]] == [1, 2]


@pytest.mark.timeout(180)
def test_an_unreadable_manifest_is_PRESERVED_not_overwritten(tmp_path):
    """Ruling 19. ``_pre_parameter_identity`` refuses when the existing
    manifest cannot be read — and the refusal's whole SUBJECT is those bytes.
    The ordinary outcome path would then append to an empty lineage and
    ``os.replace`` a fresh single-attempt manifest over them, destroying the
    only evidence the operator has to diagnose the refusal with.

    So on this one refusal the manifest write is suppressed: ``verdict.json``
    and the parameter file are still sealed (they live at their own paths and
    ARE the outcome), and the verdict names the preserved path so a suppressed
    manifest is legible rather than silent.
    """
    cfg, ov = _mini_env(tmp_path)
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    manifest = cfg.out_dir / "manifest.json"
    corrupt = b'{"attempts": [{"attempt": 1, "param_sha": "abc"} TRUNCATED'
    manifest.write_bytes(corrupt)

    assert drv.run(cfg, ov) == 1
    assert manifest.read_bytes() == corrupt, "the refused-on evidence was overwritten"

    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["verdict"] == "STRUCTURAL_REFUSAL"
    assert verdict["deciding_quantity"] == "precondition:parameter_identity"
    assert verdict["preserved_path"] == str(manifest)
    assert str(manifest) in verdict["detail"]
    assert set(verdict) == _REFUSAL_VERDICT_SCHEMA
    # the outcome is still sealed — preservation suppresses the manifest ALONE
    assert (cfg.out_dir / drv.PARAMETER_FILE_NAME).exists()


@pytest.mark.timeout(180)
def test_an_ordinary_refusal_still_appends_to_the_manifest(tmp_path):
    """The mirror of the preservation case: every OTHER refusal is not about
    the manifest's bytes, so it must still be recorded there — otherwise
    Ruling 19 would have bought evidence preservation by silently dropping the
    §7.5 attempt lineage on every refusal."""
    cfg, ov = _mini_env(tmp_path)
    (ov.resolved_sealed_root() / drv.SEALED_CORPUS_REL).mkdir(parents=True)
    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["preserved_path"] is None
    assert set(verdict) == _REFUSAL_VERDICT_SCHEMA
    attempts = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"]
    assert [a["attempt"] for a in attempts] == [1]


@pytest.mark.timeout(180)
def test_a_non_manifest_preservation_still_appends_to_the_manifest(tmp_path, monkeypatch):
    """Two-site fix: ``preserve_manifest`` must be keyed on the MANIFEST path
    specifically, not merely "was anything preserved" (``exc.preserved_path
    is not None``). A future refusal whose evidence lives at some OTHER path
    must still append its own attempt record to ``manifest.json`` — the old
    derivation would have silently suppressed it because *some* file was
    preserved, just not the manifest.

    ``operator_signature`` (the second precondition) is swapped for a fake
    that preserves a DIFFERENT file, so this exercises the real
    ``PRECONDITION_ORDER``/``_preflight`` plumbing rather than hand-building
    a ``StructuralRefusal``.
    """
    cfg, ov = _mini_env(tmp_path)
    other = cfg.out_dir / "some_other_evidence.json"

    def fake_operator_signature(cfg, ov, st):
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("evidence this refusal is about")
        raise drv.StructuralRefusal(
            "refusing about a different file entirely",
            precondition="operator_signature",
            preserved_path=str(other),
        )

    monkeypatch.setitem(drv._PRECONDITIONS, "operator_signature", fake_operator_signature)

    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["preserved_path"] == str(other)
    assert set(verdict) == _REFUSAL_VERDICT_SCHEMA
    # the manifest must still be written — this refusal's evidence lives at
    # `other`, not at manifest.json, so nothing here licenses suppressing it
    manifest = json.loads((cfg.out_dir / "manifest.json").read_text())
    assert [a["attempt"] for a in manifest["attempts"]] == [1]
    assert other.exists(), "the actually-preserved file should still be there too"


# ---------------- Finding 5: manifest.attempts must be TYPE-validated -----


@pytest.mark.timeout(180)
@pytest.mark.parametrize(
    "payload",
    [
        {"attempts": {"a": 1}},
        {"attempts": [1, 2]},
    ],
    ids=["attempts_is_a_dict", "attempts_is_a_list_of_non_dicts"],
)
def test_a_manifest_with_wrongly_typed_attempts_is_the_same_preserving_refusal(tmp_path, payload):
    """REPRODUCED bug: a manifest that PARSES but whose ``attempts`` is the
    wrong type escaped the ``(ValueError, KeyError, OSError)`` catch in
    ``_pre_parameter_identity`` — ``{"attempts": {"a": 1}}`` reached
    ``st.prior_attempts[0]`` as an uncaught ``KeyError`` (dict keys are
    strings, not ``0``), and ``{"attempts": [1, 2]}`` reached
    ``st.prior_attempts[0].get(...)`` as an uncaught ``AttributeError`` (an
    ``int`` has no ``.get``) — either way, propagating out of ``run()``
    entirely: no sealed verdict, no preservation.

    Fixed by validating ``attempts`` is a list of dicts INSIDE the try, so
    both payloads become the exact SAME preserving refusal as the
    unreadable-manifest case: the corrupt bytes survive byte-identical and
    the verdict names the path.
    """
    cfg, ov = _mini_env(tmp_path)
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    manifest = cfg.out_dir / "manifest.json"
    corrupt = json.dumps(payload).encode()
    manifest.write_bytes(corrupt)

    assert drv.run(cfg, ov) == 1
    assert manifest.read_bytes() == corrupt, "the malformed manifest was overwritten"

    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["verdict"] == "STRUCTURAL_REFUSAL"
    assert verdict["deciding_quantity"] == "precondition:parameter_identity"
    assert verdict["preserved_path"] == str(manifest)
    assert set(verdict) == _REFUSAL_VERDICT_SCHEMA
    # the outcome is still sealed — preservation suppresses the manifest ALONE
    assert (cfg.out_dir / drv.PARAMETER_FILE_NAME).exists()


@pytest.mark.timeout(180)
def test_feasibility_only_probes_and_exits_without_families(tmp_path, monkeypatch):
    cfg, ov = _mini_env(tmp_path)
    cfg = dataclasses.replace(cfg, feasibility_only=True)
    made: list = []
    real_make = drv.make_corpus
    monkeypatch.setattr(
        drv, "make_corpus", lambda *a, **k: (made.append(k.get("index")), real_make(*a, **k))[1]
    )
    rc = drv.run(cfg, ov)
    assert rc == drv.FEASIBILITY_ONLY_EXIT
    assert made == [drv.SACRIFICIAL_INDEX]
    assert not (cfg.out_dir / "c4_derivation.json").exists()
    manifest = json.loads((cfg.out_dir / "manifest.json").read_text())
    assert manifest["attempts"][-1]["metadata"]["mode"] == "feasibility_only"


@pytest.mark.timeout(180)
def test_feasibility_only_exits_OUTSIDE_the_registered_verdict_contract(tmp_path, capsys):
    """It used to exit 0 — VALID's code (§6.2) — for a run that produced no
    verdict at all, so a probe and an adoption were indistinguishable to every
    consumer that reads only the status: a log grep, a shell ``&&``, a systemd
    unit's ``Result``. The fix is a code the contract does not assign to any
    verdict, so no verdict can be inferred from it by mistake.

    The banner stays and now names the code, because stdout is what a human
    reads and the exit status is what a machine reads; both must say it.
    """
    cfg, ov = _mini_env(tmp_path)
    rc = drv.run(dataclasses.replace(cfg, feasibility_only=True), ov)

    assert rc == drv.FEASIBILITY_ONLY_EXIT == 3
    assert rc not in set(drv._EXIT_CODES.values()), "the probe borrowed a verdict's exit code"

    out = capsys.readouterr().out
    assert drv.FEASIBILITY_ONLY_BANNER in out
    assert "NOT a study verdict" in drv.FEASIBILITY_ONLY_BANNER
    assert str(drv.FEASIBILITY_ONLY_EXIT) in drv.FEASIBILITY_ONLY_BANNER
    assert json.loads(out.split("\n", 1)[1])["projected_hours"] >= 0.0
    # the exit contract in the module docstring names it too
    assert f"{drv.FEASIBILITY_ONLY_EXIT} = ``--feasibility-only``" in drv.__doc__


def test_a_usage_error_exits_1_not_argparses_2(capsys):
    """``argparse``'s default usage-exit is 2 — which is A9's NON-ADOPTION
    VERDICT code. A mistyped flag would be recorded by anything reading only the
    status as a scientific INVALID/VALID_BUT_VACUOUS: a study that never
    launched, laundered into one that ran and did not adopt.
    """
    for argv in (["--nope"], ["--out-dir"]):
        with pytest.raises(SystemExit) as exc:
            drv.main(argv)
        assert exc.value.code == 1, argv
        assert exc.value.code != drv._EXIT_CODES["INVALID"]
    err = capsys.readouterr().err
    assert "REFUSING TO LAUNCH" in err
    # --help still exits 0: it is not an error
    with pytest.raises(SystemExit) as ok:
        drv.main(["--help"])
    assert ok.value.code == 0


@pytest.mark.timeout(180)
def test_structural_refusal_exits_1_and_seals_a_verdict(tmp_path):
    cfg, ov = _mini_env(tmp_path)
    (ov.resolved_sealed_root() / drv.SEALED_CORPUS_REL).mkdir(parents=True)
    rc = drv.run(cfg, ov)
    assert rc == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["verdict"] == "STRUCTURAL_REFUSAL"
    assert verdict["deciding_quantity"] == "precondition:sealed_corpus_isolation"
    manifest = json.loads((cfg.out_dir / "manifest.json").read_text())
    assert manifest["attempts"][-1]["binding_cell"] is None


# ---------------- the composite's OR-half, demonstrated live ---------------


def _monotone_corpus() -> A7Corpus:
    """Three rounds; ``f``'s ineligible count per (cidx, block) is the ROUND
    index, so its per-round ineligible rate climbs 0.000 → 0.050 → 0.100 and
    its gated rate falls in lockstep — both strictly monotone.

    Every parity half is built identically (the rule reads ``slot``, never
    ``cidx``), so EVERY split-half distance is exactly 0: the split-half prong
    is unreachable at any positive band, and anything the composite reports is
    the monotone prong alone.
    """

    def status_of(stream, rnd, cidx, block, slot):
        if stream == "f" and slot < rnd:
            return "ineligible_identity"
        return "gated_scored"

    return _grid_corpus(status_of, n_rounds=3)


def test_the_composites_monotone_or_half_fires_where_split_half_cannot():
    """§7.2's claim rule reads the COMPOSITE (split-half OR strictly-monotone)
    null fire-rate, so the OR-half must be demonstrated live at least once
    rather than assumed: a driver whose corpora are all single-round would make
    ``monotone_null_fired`` vacuously False everywhere (``len(series) < 2``)
    and the diagnostic would report a calibrated-looking zero for a prong that
    was never evaluated."""
    corpus = _monotone_corpus()
    rates = a9_stats.parity_rates(corpus)

    assert a9_stats.d_max(rates) == 0.0, "the split-half prong must be silent here"
    assert corpus.per_round_rates("f")["ineligible"] == [0.0, 0.05, 0.10]

    assert a9_stats.monotone_null_fired(corpus) is True
    # the composite fires at the widest band the study can adopt, where the
    # split-half prong provably cannot: that IS the OR
    assert drv.composite_fired_at(corpus, tau=drv.TAU_MAX) is True
    assert drv.composite_fired_at(corpus, tau=0.065) is True


def test_a_single_round_corpus_makes_the_monotone_prong_structurally_silent():
    """The negative control for the case above — and the reason the E2E
    miniature's own composite numbers say nothing about the monotone prong."""
    corpus = _one_ineligible_corpus()
    assert corpus.n_rounds == 1
    assert a9_stats.monotone_null_fired(corpus) is False


# ---------------- §6.3 schema pin -----------------------------------------

#: The TOP-LEVEL key set of every §6.3 artifact of record, written as a
#: LITERAL. This is the schema regression pin: a key added, renamed or dropped
#: from a sealed artifact is a change to a file the A10 amendment will be read
#: off, so it must be a deliberate edit here and not a silent consequence of
#: refactoring the writer.
_ARTIFACT_SCHEMA: dict[str, set[str]] = {
    "c4_parameters.json": {
        "statistic",
        "cluster_unit",
        "split_rule",
        "confidence_level_one_sided",
        "b_resamples",
        "corpus_geometry",
        "r0",
        "r1",
        "r1_prime",
        "nuisance_centres",
        "nuisance_cells",
        "nuisance_aggregation",
        "tau_max",
        "validity_band",
        "ff_gate_interval",
        "delta_detect",
        "drift_stream",
        "pow_floor",
        "rounding",
        "master_seed",
        "seed_recipe",
        "bootstrap_seed_recipe",
        "index_allocation",
        "feasibility_ceiling_hours",
        "eps_pp",
        # F22-D: verdict-affecting recipe choices §7.5's own list does not name
        "drift_bernoulli_key_recipe",
        "drift_eligible_redraw_key_recipe",
        "max_drift_redraws",
        "tau_min_argmax_tie_rule",
    },
    "c4_derivation.json": {
        "per_cell",
        "tau_min",
        "tau",
        "binding_cell",
        "b_resamples",
        "seeds",
        "frozen_surface_sha256",
        "geometry_sha256",
    },
    "c4_operating_characteristics.json": {
        "binding_cell",
        "tau",
        "n",
        "d_max_binding",
        "ff_gate",
        "ff_gate_ci",
        "ff_one_x",
        "ff_one_x_ci",
        "re_dosed_at_1.0x",
        "icc_binding",
        "icc_one_x",
    },
    "c4_power.json": {
        "delta_detect",
        "cell",
        "drift",
        "n",
        "d_max",
        "pow",
        "pow_ci",
        "pow_floor",
    },
    "c4_seam_verification.json": {"sacrificial", "per_corpus", "one_x"},
    "c4_diagnostics.json": {
        "monotone_null_rate",
        "composite_null_rate",
        "discordant_pairs",
        "pow_prime",
        "cross_stream_class_corr",
        "marginal_d_by_stream_class",
        "tau_hat_spread",
        "permutation_null_q90",
    },
    "verdict.json": {
        "verdict",
        "deciding_quantity",
        "deciding_value",
        "deciding_threshold",
        "fired_sub_conditions",
        "tau_min",
        "tau",
        "binding_cell",
        "ff_gate",
        "ff_one_x",
        "pow",
        "note",
    },
    "manifest.json": {"attempts"},
}

#: One attempt record's key set (``a9_artifacts.build_manifest``'s shape).
_ATTEMPT_SCHEMA = {"artifacts", "binding_cell", "param_sha", "attempt", "metadata"}

#: One level down: ``c4_derivation.json["per_cell"][<cell>]``'s inner key
#: set, pinned the same way as the top-level schema — a per-cell key added,
#: renamed, or dropped (``ecdf_density_at_q90`` in particular, §3.1's anchor
#: check) is a change to the file the A10 amendment reads off.
_PER_CELL_INNER_SCHEMA: set[str] = {
    "tau_min_cell",
    "bootstrap",
    "ecdf_density_at_q90",
    "observed_d_max",
    "icc",
}

#: ``c4_diagnostics.json``'s nested sub-dicts, one level down. The
#: ``monotone_null_rate``/``composite_null_rate`` prongs are proven live
#: (not merely schema-pinned) in the E2E test itself, via the independent
#: recomputation below.
_DIAGNOSTICS_NESTED_SCHEMA: dict[str, set[str]] = {
    "pow_prime": {
        "rate",
        "ci",
        "n",
        "drift",
        "same_cell_comparator_ff_1.0x",
        "same_cell_comparator_ci",
    },
    "tau_hat_spread": {
        "n_corpora",
        "values",
        "summary_n",
        "summary_mean",
        "summary_p50",
        "summary_p90",
        "summary_p95",
        "summary_max",
    },
    "permutation_null_q90": {"value", "n_perm", "cell", "bootstrap_q90"},
}

#: The refusal-shape ``verdict.json`` (Ruling 19) is a DIFFERENT, unpinned
#: shape from the full-run verdict in ``_ARTIFACT_SCHEMA`` — five keys, named
#: here so both Ruling-19 tests assert it explicitly.
_REFUSAL_VERDICT_SCHEMA: set[str] = {
    "verdict",
    "deciding_quantity",
    "detail",
    "preconditions_run",
    "preserved_path",
}


def _e2e_env(tmp_path: Path):
    """The Task-6 end-to-end scale: a REAL full run of every family, shrunk
    only through ``_TestOverrides`` — 3 derivation corpora + 1 sacrificial +
    R₀=20 (dosed twice unless the binding cell is 1.0×) + R₁=20 + R₁′=5,
    against a 2×2×2 geometry. Nothing else is stubbed: the freeze tripwire
    re-hashes the 27 genuine frozen surfaces and the collector, loader,
    bootstrap, permutation null and verdict predicate all run for real.

    ``n_rounds=2`` (not ``_mini_env``'s default of 1): with a single round,
    every corpus's per-round series has length < 2 and
    ``monotone_null_fired`` is STRUCTURALLY False everywhere (see
    ``test_a_single_round_corpus_makes_the_monotone_prong_structurally_
    silent``), which makes the sealed ``monotone_null_rate``/
    ``composite_null_rate`` always 0.0 regardless of what the writer does —
    a mutant hardcoding ``rec["monotone_fired"] = False`` would be invisible
    to any check run at that scale. Two rounds make the OR-half of the
    composite check EVALUABLE for every corpus in the run.
    """
    return _mini_env(
        tmp_path,
        k_pairs=2,
        h_blocks=2,
        slots_per_block=2,
        n_rounds=2,
        b_resamples=200,
        r0=20,
        r1=20,
        r1_prime=5,
        tau_hat_corpora=5,
        n_perm=50,
    )


@pytest.mark.timeout(600)
def test_end_to_end_miniature_seals_the_pinned_schemas_and_is_reproducible(tmp_path, monkeypatch):
    """The full driver, end to end, at miniature scale (brief Step 1).

    Asserts four things a per-function test cannot: every §6.3 artifact is
    written; each one's TOP-LEVEL (and, for the two nested structures §6.3
    depends on most, one-level-down) key set is exactly the pinned schema;
    the §7.5 parameter sha is byte-identical across two independent attempts
    in the same lineage; and the process exit code is the §7.1 mapping of
    the verdict the sealed numbers themselves imply.

    It also proves the monotone/composite diagnostic WIRING rather than
    merely its schema: ``_e2e_env`` runs at ``n_rounds=2`` so the composite's
    monotone OR-half is evaluable for every H0 corpus (at ``n_rounds=1`` it
    is structurally False everywhere, and the sealed rates would be 0.0
    regardless of what the writer does — see ``_e2e_env``'s docstring). The
    H0 corpora are captured as ``make_corpus`` produces them and the
    ``monotone_null_rate``/``composite_null_rate`` numbers are recomputed
    INDEPENDENTLY of ``reduce_corpus`` (calling ``a9_stats.monotone_null_
    fired``/``drv.composite_fired_at`` directly on the captured corpora), so
    a mutant hardcoding ``rec["monotone_fired"] = False`` — or swapping the
    ``binding_cell``/``1.0x`` sub-keys of ``composite_null_rate`` — disagrees
    with this recomputation even though it agrees with itself.
    """
    cfg, ov = _e2e_env(tmp_path)
    fams = drv.analysis_families(ov)
    h0_indices = set(fams["h0"])

    # capture every H0-family corpus (both the binding-cell dose and the
    # 1.0x re-dose, when one happens) as the driver itself generates it —
    # BEFORE reduce_corpus ever sees it, so this recomputation cannot share
    # a bug with reduce_corpus's own dict-building code.
    captured_h0: dict[tuple[int, float], A7Corpus] = {}
    real_make_corpus = drv.make_corpus

    def spy_make_corpus(*, index, cell, drift, **kwargs):
        corpus = real_make_corpus(index=index, cell=cell, drift=drift, **kwargs)
        if index in h0_indices and drift is None:
            captured_h0[(index, cell)] = corpus
        return corpus

    monkeypatch.setattr(drv, "make_corpus", spy_make_corpus)

    rc = drv.run(cfg, ov)
    out = cfg.out_dir

    sealed: dict[str, dict] = {}
    for name in drv.ARTIFACT_NAMES:
        path = out / name
        assert path.exists(), f"{name} was not written"
        sealed[name] = json.loads(path.read_text())
    assert set(sealed) == set(_ARTIFACT_SCHEMA), "ARTIFACT_NAMES and the schema pin disagree"
    for name, want in _ARTIFACT_SCHEMA.items():
        assert set(sealed[name]) == want, f"{name} top-level keys drifted"
    for attempt in sealed["manifest.json"]["attempts"]:
        assert set(attempt) == _ATTEMPT_SCHEMA

    # one level down: the nested structures §6.3's contents most depend on
    for cell_key, detail in sealed["c4_derivation.json"]["per_cell"].items():
        assert set(detail) == _PER_CELL_INNER_SCHEMA, f"per_cell[{cell_key}] keys drifted"
    diagnostics = sealed["c4_diagnostics.json"]
    for key, want in _DIAGNOSTICS_NESTED_SCHEMA.items():
        assert set(diagnostics[key]) == want, f"{key} keys drifted"

    # §7.1: the exit code is the mapping of the verdict, and the verdict is
    # what the predicate says about the numbers sealed beside it
    verdict = sealed["verdict.json"]
    assert verdict["verdict"] == a9_stats.verdict(
        tau_min=verdict["tau_min"],
        tau=verdict["tau"],
        ff_gate=verdict["ff_gate"],
        pow_=verdict["pow"],
    )
    assert rc == drv.exit_code_for(verdict["verdict"])
    assert rc in (0, 2)

    # the families really ran at the registered sizes
    assert [e["r"] for e in sealed["c4_operating_characteristics.json"]["d_max_binding"]] == list(
        fams["h0"]
    )
    assert [e["r"] for e in sealed["c4_power.json"]["d_max"]] == list(fams["h1"])
    assert sealed["c4_diagnostics.json"]["pow_prime"]["n"] == ov.r1_prime
    assert set(sealed["c4_derivation.json"]["per_cell"]) == {str(c) for c in drv.NUISANCE_CELLS}

    # the monotone/composite wiring, proven live: every captured H0 corpus
    # really did collect 2 rounds, and the independently-recomputed rates
    # equal the sealed ones EXACTLY — cell by cell, prong by prong.
    binding_cell = verdict["binding_cell"]
    tau = verdict["tau"]
    assert captured_h0, "no H0 corpora were captured — the spy's filter is wrong"
    assert all(corpus.n_rounds == 2 for corpus in captured_h0.values())

    def _independent_rate(cell: float, fn) -> float:
        keys = [k for k in captured_h0 if k[1] == cell]
        assert keys, f"no H0 corpora captured at cell={cell}"
        flags = [fn(captured_h0[k]) for k in keys]
        return sum(1 for f in flags if f) / len(flags)

    monotone_binding = _independent_rate(binding_cell, a9_stats.monotone_null_fired)
    monotone_one_x = _independent_rate(1.0, a9_stats.monotone_null_fired)
    composite_binding = _independent_rate(
        binding_cell, lambda c: drv.composite_fired_at(c, tau=tau)
    )
    composite_one_x = _independent_rate(1.0, lambda c: drv.composite_fired_at(c, tau=tau))

    assert diagnostics["monotone_null_rate"]["binding_cell"] == monotone_binding
    assert diagnostics["monotone_null_rate"]["1.0x"] == monotone_one_x
    assert diagnostics["composite_null_rate"]["binding_cell_at_adopted_tau"] == composite_binding
    assert diagnostics["composite_null_rate"]["1.0x_at_adopted_tau"] == composite_one_x
    # the prong must be EVALUABLE, not merely reachable: at n_rounds=2 with a
    # real generator, at least one of the 3 streams x 5 classes trends
    # strictly across the 2 rounds for at least one corpus. A writer that
    # hardcoded the monotone flag False would report 0.0 here while this
    # independent rate is > 0.0.
    assert monotone_binding > 0.0 or monotone_one_x > 0.0

    # §7.5: attempt 2 in the SAME lineage is parameter-identical, bytes and all
    param_bytes = (out / drv.PARAMETER_FILE_NAME).read_bytes()
    assert drv.run(cfg, ov) == rc
    assert (out / drv.PARAMETER_FILE_NAME).read_bytes() == param_bytes
    attempts = json.loads((out / "manifest.json").read_text())["attempts"]
    assert [a["attempt"] for a in attempts] == [1, 2]
    assert len({a["param_sha"] for a in attempts}) == 1
    assert attempts[0]["param_sha"] == drv.parameter_set_sha(drv.parameter_set(ov))


# ==========================================================================
# F22 panel fix batch
# ==========================================================================

# ---------------- B: the tripwire binds the IMPORTED bytes ----------------


def test_the_registered_catalog_sha_is_this_trees_catalog():
    """The pin is only a pin if it matches the file the A7 freeze record
    signed. The full digest lives in ``DRAFT-2026-08-21-instrument-lane-
    amendment-a7.md``; the A9 prereg cites its ``de1e0718…`` prefix."""
    assert drv.A7_CATALOG_SHA256.startswith("de1e0718")
    assert len(drv.A7_CATALOG_SHA256) == 64
    assert drv.sha256_file(drv.repo_root() / drv.A7_CATALOG_REL) == drv.A7_CATALOG_SHA256
    assert drv.A7_CATALOG_REL not in {
        **drv.a7_driver().FROZEN_HASHES,
        **drv.a7_driver().INSTRUMENT_HASHES,
    }


def test_a_drifted_freeze_CATALOG_refuses_even_though_every_surface_matches(tmp_path, monkeypatch):
    """Every ``want`` the tripwire compares against is read out of the catalog's
    own tables, so an edited catalog makes the check pass by construction — it
    would be verifying the tree against whatever the tree currently says. The
    catalog is not a member of its own tables, so it needs an outside pin."""
    cfg, ov = _mini_env(tmp_path)
    monkeypatch.setattr(drv, "A7_CATALOG_SHA256", "0" * 64)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "freeze_tripwire"
    assert "CATALOG" in str(exc.value)


def test_a_frozen_module_imported_from_OUTSIDE_the_repo_refuses(tmp_path, monkeypatch):
    """Hashing files under ``repo_root()`` certifies a TREE; what the run
    executes is whatever ``import`` resolved to. A shadowing ``PYTHONPATH``
    entry, an editable install pointing elsewhere, or a stale ``sibyl`` in
    site-packages makes those different sets of bytes — and the tripwire would
    pass while certifying files the process never ran.
    """
    from sibyl.research.rsi_experiment import a7_channel

    cfg, ov = _mini_env(tmp_path)
    shadow = tmp_path / "shadow" / "a7_channel.py"
    monkeypatch.setattr(a7_channel, "__file__", str(shadow))

    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "freeze_tripwire"
    assert "OUTSIDE the hashed repo root" in str(exc.value)


def test_a_frozen_module_imported_from_an_IN_TREE_shadow_refuses(tmp_path, monkeypatch):
    """The narrower half: a copy inside the repo is still bytes nothing
    hashed. Path containment alone is not enough — the resolved file must BE
    one of the surfaces the tripwire just verified."""
    from sibyl.research.rsi_experiment import canary

    cfg, ov = _mini_env(tmp_path)
    in_tree_but_unhashed = drv.repo_root() / "scripts" / "rsi_a9_c4.py"
    monkeypatch.setattr(canary, "__file__", str(in_tree_but_unhashed))

    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "freeze_tripwire"
    assert "not one of the hashed frozen surfaces" in str(exc.value)


def test_every_imported_frozen_module_is_a_hashed_surface_in_the_real_tree():
    """The positive control: in a clean checkout all eleven resolve into the
    merged A7 tables, so the two refusals above cannot fire spuriously."""
    root = drv.repo_root().resolve()
    merged = {**drv.a7_driver().FROZEN_HASHES, **drv.a7_driver().INSTRUMENT_HASHES}
    assert len(drv.IMPORTED_FROZEN_MODULES) == 11
    for name in drv.IMPORTED_FROZEN_MODULES:
        mod = importlib.import_module(name)
        rel = Path(mod.__file__).resolve().relative_to(root).as_posix()
        assert rel in merged, name


# ---------------- C: exit-contract holes (see also the two tests above) ---


def test_the_module_docstring_states_that_path_isolation_writes_nothing():
    """F22-K. ``validate_paths`` is the ONE refusal with no artifact trail, and
    that asymmetry has to be documented where a reader looking for the missing
    ``verdict.json`` will find it — including the case where only ``--geometry``
    is the offender and the out-dir was perfectly legitimate."""
    doc = drv.__doc__ or ""
    assert "write NOTHING" in doc
    assert "no ``verdict.json``, no attempt" in doc
    assert "``--geometry``-only offender" in doc
    assert "*writing* is the\nthing being refused" in doc.replace("\n  ", "\n")


@pytest.mark.timeout(180)
def test_only_the_geometry_argument_is_sealed_and_still_nothing_is_written(tmp_path):
    """The docstring's claim, executed: a legitimate out-dir plus a sealed-root
    geometry refuses and creates nothing at all — not even the out-dir."""
    fleet = tmp_path / "fleet"
    sealed = fleet / drv.SEALED_CORPUS_REL
    sealed.mkdir(parents=True)
    cfg, ov = _mini_env(tmp_path)
    cfg = dataclasses.replace(cfg, geometry=sealed / "rsi_geometry.npz")

    assert drv.run(cfg, ov) == 1
    assert not cfg.out_dir.exists(), "the path-isolation refusal created the out-dir"


# ---------------- D: the drift recipe is part of attempt identity ---------


def test_parameter_set_carries_the_drift_recipe_and_the_tie_rule():
    """§7.5's enumeration does not name these, but all three are
    verdict-affecting: the Bernoulli key selects WHICH slots are dosed (hence
    POW), the redraw bound decides which slots refuse instead of substituting,
    and the tie rule picks the cell the whole H₀ family is dosed at."""
    ps = drv.parameter_set(drv._TestOverrides())
    assert ps["drift_bernoulli_key_recipe"] == (
        "a9-drift|{corpus_seed}|{stream}|{rnd}|{cidx}|{block}|{slot}"
    )
    assert ps["drift_eligible_redraw_key_recipe"] == (
        "a9-drift-redraw|{corpus_seed}|{stream}|{rnd}|{cidx}|{block}|{slot}|{k}"
    )
    assert ps["max_drift_redraws"] == 200
    assert ps["tau_min_argmax_tie_rule"] == "larger"
    # templates, not rendered per-slot instances
    for key in ("drift_bernoulli_key_recipe", "drift_eligible_redraw_key_recipe"):
        assert "{slot}" in ps[key]


def test_the_recorded_key_templates_are_the_seams_own_literals():
    """A mirrored recipe that drifts from the code it describes is worse than
    no record: the sha would keep certifying identity across a real change."""
    import sibyl.research.rsi_experiment.a9_seam as seam

    # every pipe-delimited key literal in the seam, with the source's `self._`
    # attribute prefixes normalized away and whitespace/newlines from the
    # wrapped f-strings collapsed — so this compares the KEY SHAPE (its literal
    # head and its ordered placeholders), not the code that renders it
    src = re.sub(r"\s*\n\s*", "", inspect.getsource(seam)).replace("self._", "")
    ps = drv.parameter_set(drv._TestOverrides())

    for key in ("drift_bernoulli_key_recipe", "drift_eligible_redraw_key_recipe"):
        template = ps[key]
        assert template in src, f"{key} does not match the seam's own literal: {template}"
        # and the recorded value is the WHOLE key, not a prefix of a longer one
        assert re.search(re.escape(template) + r'(?=["|])', src), key

    # the two keys are genuinely distinct recipes, so a prefix match on one
    # cannot be standing in for the other
    assert not ps["drift_eligible_redraw_key_recipe"].startswith(ps["drift_bernoulli_key_recipe"])
    assert seam._MAX_DRIFT_REDRAWS == ps["max_drift_redraws"]


def test_the_attempt_sha_moves_when_the_redraw_bound_moves(monkeypatch):
    """Identity gets STRICTLY stricter — the sha can only refuse re-runs it
    used to accept, never accept ones it used to refuse — so it cannot launder
    a parameter change past §7.5."""
    ov = drv._TestOverrides()
    base = drv.parameter_set_sha(drv.parameter_set(ov))
    monkeypatch.setattr(drv, "_MAX_DRIFT_REDRAWS", 201)
    assert drv.parameter_set_sha(drv.parameter_set(ov)) != base


# ---------------- E: the signature is ANCHORED to §9 ----------------------


def _prereg(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "prereg.md"
    path.write_text(body, encoding="utf-8")
    return path


def test_a_marker_only_BEFORE_section_9_refuses(tmp_path):
    """``MARKER in text`` matches anywhere: the document's own front-matter
    status line, a narrative paragraph, a quoted diff, a §7.5 discussion of
    what the marker means. §6.1.1 says the signature is recorded IN §9."""
    unsigned = _prereg(
        tmp_path,
        f"**Status: {drv.PREREG_SIGNATURE_MARKER} (§9), pending**\n\n"
        "## §8 Predictions\n\ntext\n\n"
        "## §9 Sign-off surface\n\nSTATUS: DRAFT — awaiting the operator.\n",
    )
    cfg, ov = _mini_env(tmp_path, prereg_path=unsigned)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "operator_signature"
    assert "after its last" in str(exc.value)


def test_a_marker_AFTER_the_last_section_9_heading_passes(tmp_path):
    signed = _prereg(
        tmp_path,
        "**Status: pending**\n\n## §8 Predictions\n\ntext\n\n"
        f"## §9 Sign-off surface\n\nSTATUS: {drv.PREREG_SIGNATURE_MARKER}.\n",
    )
    cfg, ov = _mini_env(tmp_path, prereg_path=signed)
    st = drv._Preflight()
    drv._pre_parameter_identity(cfg, ov, st)
    drv._pre_operator_signature(cfg, ov, st)  # does not raise
    assert st.prereg_sha == hashlib.sha256(signed.read_bytes()).hexdigest()


def test_a_document_with_no_section_9_heading_at_all_refuses(tmp_path):
    nowhere = _prereg(tmp_path, f"# A9\n\n{drv.PREREG_SIGNATURE_MARKER}\n")
    cfg, ov = _mini_env(tmp_path, prereg_path=nowhere)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "operator_signature"
    assert "carries no" in str(exc.value)


def test_the_real_preregistration_carries_the_signature_INSIDE_section_9():
    """The anchored check is only meaningful if the REGISTERED document really
    satisfies it — it carries the marker twice, in front matter and again in
    §9, and only the second one counts."""
    text = (drv.repo_root() / drv.PREREG_REL).read_text(encoding="utf-8")
    anchor = text.rfind(drv.PREREG_SIGNATURE_SECTION)
    assert anchor > 0
    assert drv.PREREG_SIGNATURE_MARKER in text[anchor:]
    assert drv.PREREG_SIGNATURE_MARKER in text[:anchor], "the front-matter copy is expected"


def test_a_non_utf8_preregistration_is_a_SEALED_refusal(tmp_path):
    """``UnicodeDecodeError`` is a ``ValueError``, not an ``OSError``, so it
    escaped the catch and propagated out of ``run()`` as a bare traceback."""
    bad = tmp_path / "prereg.md"
    bad.write_bytes(b"## \xff\xfe not utf-8")
    cfg, ov = _mini_env(tmp_path, prereg_path=bad)
    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:operator_signature"


@pytest.mark.timeout(180)
def test_the_manifest_records_the_preregistrations_sha(tmp_path):
    """An ARTIFACT of record, not a tripwire: an amendment to a registered
    document is the prescribed mechanism (§7.5), so refusing on a changed
    prereg would refuse the protocol itself. What the sha buys is that a reader
    of two attempts' manifests can SEE whether the document moved."""
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)
    meta = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]["metadata"]
    want = hashlib.sha256((drv.repo_root() / drv.PREREG_REL).read_bytes()).hexdigest()
    assert meta["prereg_sha256"] == want


# ---------------- F: internal errors are SEALED, not leaked ---------------


@pytest.mark.timeout(180)
def test_an_unexpected_exception_in_a_family_is_sealed_as_a_refusal(tmp_path, monkeypatch):
    """``run()`` caught ``StructuralRefusal`` alone, so anything else — an
    ``exec_module`` failure, a decode error, a ``ValueError`` from a family
    phase — propagated out of the process. That exits 1 BY ACCIDENT, which is
    indistinguishable from a genuine refusal to any reader of the status, while
    leaving no ``verdict.json`` and no attempt record: the one outcome §7.5
    makes checkable-from-the-artifacts is the one that produced no artifact.
    """
    cfg, ov = _mini_env(tmp_path)

    def boom(*a, **k):
        raise ValueError("injected family-phase defect")

    monkeypatch.setattr(drv, "collect_h0_family", boom)

    rc = drv.run(cfg, ov)
    assert rc == 1

    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["verdict"] == "STRUCTURAL_REFUSAL"
    assert verdict["deciding_quantity"] == "precondition:internal_error"
    assert "internal error: ValueError: injected family-phase defect" in verdict["detail"]
    assert set(verdict) == _REFUSAL_VERDICT_SCHEMA

    attempts = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"]
    assert [a["attempt"] for a in attempts] == [1]
    assert attempts[-1]["metadata"]["refusal"]["precondition"] == "internal_error"


@pytest.mark.timeout(180)
def test_an_unexpected_exception_in_the_PREFLIGHT_is_sealed_too(tmp_path, monkeypatch):
    cfg, ov = _mini_env(tmp_path)

    def boom(cfg_, ov_, st_):
        raise RuntimeError("injected preflight defect")

    monkeypatch.setitem(drv._PRECONDITIONS, "geometry_sha", boom)
    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:internal_error"
    assert "RuntimeError" in verdict["detail"]


@pytest.mark.timeout(180)
def test_an_operator_interrupt_is_NOT_sealed_as_a_scientific_outcome(tmp_path, monkeypatch):
    """``KeyboardInterrupt``/``SystemExit`` are ``BaseException``, so the wide
    catch must not swallow them: a Ctrl-C is not a verdict, and §7.5's
    no-partial-resume rule means there is nothing to seal."""
    cfg, ov = _mini_env(tmp_path)

    def interrupt(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(drv, "collect_h0_family", interrupt)
    with pytest.raises(KeyboardInterrupt):
        drv.run(cfg, ov)


# ---------------- H: §3.3's derivation checkpoint -------------------------


@pytest.mark.timeout(180)
def test_a_refusal_after_the_derivation_keeps_the_derivation_and_binding_cell(
    tmp_path, monkeypatch
):
    """§3.3 wants the binding cell "recorded in manifest.json the moment the
    derivation completes". Sealed only at end of run, that record was
    conditional on ~3,200 later corpora succeeding: a refusal in any later
    family reported ``binding_cell: null``, as though the derivation had never
    happened — and the retained ``r = 0`` corpora on disk had no sealed
    statement of what was derived from them.
    """
    cfg, ov = _mini_env(tmp_path)

    def refuse(*a, **k):
        raise drv.StructuralRefusal("post-derivation boom", precondition="corpus_generation")

    monkeypatch.setattr(drv, "collect_h0_family", refuse)

    assert drv.run(cfg, ov) == 1

    derivation_path = cfg.out_dir / "c4_derivation.json"
    assert derivation_path.exists(), "the checkpointed derivation artifact was lost"
    derivation = json.loads(derivation_path.read_text())
    assert derivation["binding_cell"] in drv.NUISANCE_CELLS

    attempt = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]
    assert attempt["binding_cell"] == derivation["binding_cell"]
    assert attempt["artifacts"]["c4_derivation.json"] == drv.sha256_file(derivation_path)
    assert attempt["metadata"]["refusal"]["precondition"] == "corpus_generation"


@pytest.mark.timeout(180)
def test_the_checkpoint_manifest_write_survives_a_death_before_finalization(tmp_path, monkeypatch):
    """The checkpoint's whole reason to exist: a process killed between
    ``derive_tau`` and the end-of-run finalization must still leave
    ``manifest.json`` carrying the binding cell — because NEITHER the
    finalization NOR the ordinary sealed-refusal path runs in that scenario.

    A ``SystemExit`` raised from the first post-derivation family step is
    ``BaseException`` and propagates through ``run()`` untouched (the same
    shape a kill signal produces — see the ``KeyboardInterrupt`` sibling
    above), so ``_seal_refusal``/``_write_outcome`` never execute. The ONLY
    thing that can have put anything in ``manifest.json`` by the time this
    assertion runs is ``_checkpoint_manifest`` itself: a mutant that guts its
    body to a no-op (call site left intact) leaves every other test in this
    file green while this scenario writes nothing at all.
    """
    cfg, ov = _mini_env(tmp_path)

    def die(*a, **k):
        raise SystemExit(9)

    monkeypatch.setattr(drv, "collect_h0_family", die)

    with pytest.raises(SystemExit):
        drv.run(cfg, ov)

    manifest_path = cfg.out_dir / "manifest.json"
    assert manifest_path.exists(), "the derivation checkpoint never wrote manifest.json"
    attempts = json.loads(manifest_path.read_text())["attempts"]
    assert [a["attempt"] for a in attempts] == [1]
    last = attempts[-1]
    assert last["metadata"]["mode"] == "derivation_checkpoint"
    assert last["binding_cell"] is not None
    assert last["binding_cell"] in drv.NUISANCE_CELLS
    # nothing has been decided at a checkpoint — verdict.json is the one
    # artifact a reader is entitled to treat as an outcome
    assert not (cfg.out_dir / "verdict.json").exists()


@pytest.mark.timeout(180)
def test_the_checkpoint_is_REWRITTEN_by_the_finalization_not_appended(tmp_path):
    """One attempt, one record. The checkpoint writes at the attempt's own
    number against the same prior lineage, so the completed record replaces it
    instead of inventing a second attempt."""
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)
    attempts = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"]
    assert [a["attempt"] for a in attempts] == [1]
    assert attempts[-1]["metadata"]["mode"] == "full"
    assert attempts[-1]["binding_cell"] in drv.NUISANCE_CELLS


@pytest.mark.timeout(180)
def test_the_checkpoint_writes_no_verdict(tmp_path, monkeypatch):
    """Nothing has been decided at the checkpoint, and ``verdict.json`` is the
    one artifact a reader is entitled to read as an outcome."""
    cfg, ov = _mini_env(tmp_path)
    seen: list[bool] = []
    real = drv._checkpoint_manifest

    def spy(cfg_, st_):
        real(cfg_, st_)
        seen.append((cfg_.out_dir / "verdict.json").exists())

    monkeypatch.setattr(drv, "_checkpoint_manifest", spy)
    drv.run(cfg, ov)
    assert seen == [False]


# ---------------- J: the retained corpora are sealed too ------------------


@pytest.mark.timeout(180)
def test_the_manifest_seals_every_retained_corpus_file(tmp_path):
    """§4.3 keeps exactly two corpora on disk — the sacrificial ``r = 1001``
    and the derivation ``r = 0`` at each nuisance cell — and they are the only
    raw evidence a re-derivation could be checked against. Every other artifact
    of record is sha'd; these were not, so a silent edit left no trace."""
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)

    sealed = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]["metadata"][
        "persisted_corpora"
    ]
    assert sealed, "no retained corpus was sealed"
    for rel, sha in sealed.items():
        path = cfg.out_dir / rel
        assert path.is_file(), rel
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sha, rel

    keys = " ".join(sealed)
    assert f"r{drv.SACRIFICIAL_INDEX}_cell1.0x" in keys
    assert f"r{drv.DERIVATION_INDEX}_cell" in keys
    # every file actually on disk under corpora/ is accounted for
    on_disk = {
        p.relative_to(cfg.out_dir).as_posix()
        for p in (cfg.out_dir / "corpora").rglob("*")
        if p.is_file()
    }
    assert on_disk == set(sealed)


# ---------------- K: a9's own computing modules are provenance-stamped ----


def test_a9_module_shas_are_recorded_and_match_the_files(tmp_path):
    """Only the driver script's own sha rode the manifest before — the seam
    generator, the derivation/verdict statistics, and the artifact sealer
    (``a9_seam.py``/``a9_stats.py``/``a9_artifacts.py``) carried none, even
    though every C4 number runs through them. ``_common_metadata`` now stamps
    all three, keyed by their path relative to the repo root and hashed off
    the SAME bytes on disk — never a guessed path."""
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)

    shas = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]["metadata"][
        "a9_module_shas"
    ]
    expected_suffixes = {
        "a9_seam.py": "sibyl.research.rsi_experiment.a9_seam",
        "a9_stats.py": "sibyl.research.rsi_experiment.a9_stats",
        "a9_artifacts.py": "sibyl.research.rsi_experiment.a9_artifacts",
    }
    assert len(shas) == 3
    for rel, sha in shas.items():
        assert rel.endswith(tuple(expected_suffixes))
        path = drv.repo_root() / rel
        assert path.is_file(), rel
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sha, rel


# ---------------- O: the duplicated quantile convention -------------------


def test_the_drivers_quantile_agrees_with_a9_stats_q90_at_the_90th_point():
    """``drv._quantile`` re-implements ``a9_stats.q90``'s floor-index rule so
    it can straddle q90 for the density estimate. Two copies of one convention
    can drift silently, and the artifact would then report a ``bootstrap.p90``
    that disagrees with the ``tau_min_cell`` derived from the same draws.

    Pinned on a dust-free input: exact eighths, so the one DELIBERATE
    difference (``q90`` additionally de-dusts its return, F22-A) cannot mask a
    real divergence in the index rule this test exists to pin.
    """
    values = [((i * 7) % 137) / 8 for i in range(137)]
    assert math.floor(0.90 * len(values)) == 123
    assert drv._quantile(values, 0.90) == a9_stats.q90(values)
    # discriminating: floor and round disagree at this length
    assert round(0.90 * 15) != math.floor(0.90 * 15)
    short = [float(i) for i in range(15)]
    assert drv._quantile(short, 0.90) == a9_stats.q90(short) == 13.0


# ---------------- P: a top-level-array manifest is still preserving -------


@pytest.mark.timeout(180)
@pytest.mark.parametrize(
    "raw",
    [b"[1, 2]", b'"attempts"', b"17"],
    ids=["top_level_array", "top_level_string", "top_level_number"],
)
def test_a_manifest_whose_TOP_LEVEL_is_not_an_object_is_the_preserving_refusal(tmp_path, raw):
    """``json.loads(...)["attempts"]`` on a list raises ``TypeError`` ("list
    indices must be integers"), on a string a ``TypeError`` too — neither was
    in the catch tuple, so the ONE refusal whose whole job is to preserve the
    manifest's bytes crashed unsealed instead of preserving them."""
    cfg, ov = _mini_env(tmp_path)
    cfg.out_dir.mkdir(parents=True, exist_ok=True)
    manifest = cfg.out_dir / "manifest.json"
    manifest.write_bytes(raw)

    assert drv.run(cfg, ov) == 1
    assert manifest.read_bytes() == raw, "the malformed manifest was overwritten"

    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:parameter_identity"
    assert verdict["preserved_path"] == str(manifest)
    assert set(verdict) == _REFUSAL_VERDICT_SCHEMA


# ---------------- Q: the drift stream must name a real stream -------------


def test_a_drift_stream_typo_refuses_before_any_generation(tmp_path, monkeypatch):
    """``DriftSpec.stream`` is matched by NAME inside the seam, so a typo does
    not fail — it makes the drift layer a no-op on every slot. H₁ then measures
    the null, POW collapses to roughly FF_gate, and the run seals
    VALID_BUT_VACUOUS: a quiet scientific outcome produced by a spelling
    mistake, and one §7.3 says confirms §1.4 — exactly the finding A9 exists to
    test for."""
    cfg, ov = _mini_env(tmp_path)
    made: list = []
    monkeypatch.setattr(drv, "make_corpus", lambda *a, **k: made.append(k) or None)
    monkeypatch.setattr(drv, "DRIFT_STREAM", "a_nul")

    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "parameter_identity"
    assert "a_nul" in str(exc.value)
    assert made == []


def test_the_registered_drift_stream_is_a_real_stream():
    assert drv.DRIFT_STREAM in A7_STREAMS
    drv.assert_drift_stream_exists()  # does not raise


# ---------------- R: the tau-hat diagnostic is de-dusted too --------------


def test_the_tau_hat_diagnostic_is_dedusted_like_the_derivation(monkeypatch):
    """Same float-dust class as F22-A: report-only, but it is the SAME quantity
    read off the same artifact, so it must be quantized the same way or the
    spread diagnostic disagrees with the τ it is a spread AROUND."""
    dusty = 323 / 1920 - 131 / 1920
    assert math.ceil(dusty * 1000) / 1000 == 0.101  # the defect

    corpus = _one_ineligible_corpus()
    monkeypatch.setattr(drv, "stratified_cluster_bootstrap", lambda *a, **k: [0.0])
    monkeypatch.setattr(drv, "q90", lambda boots: dusty)

    out = drv.collect_h0_family(
        [1],
        binding_cell=1.0,
        tau=0.5,
        run=drv.serial_task_runner(lambda r, *, cell, drift: corpus),
        b_resamples=10,
        tau_hat_corpora=1,
    )
    assert out["tau_hats"] == [0.100]


# ---------------- T: an unreadable geometry file is sealed ----------------


def test_a_geometry_path_that_exists_but_cannot_be_read_refuses_as_geometry_sha(tmp_path):
    """``exists()`` answers a stat, not a read: a directory at that path, a
    dangling symlink, a permission-denied file and an I/O error all reach
    ``sha256_file``. The generic internal-error wrapper would seal it, but
    ``geometry_sha`` is the precondition the operator has to fix."""
    cfg, ov = _mini_env(tmp_path)
    unreadable = tmp_path / "geometry_as_a_directory"
    unreadable.mkdir()
    cfg = dataclasses.replace(cfg, geometry=unreadable)

    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._preflight(cfg, ov)
    assert exc.value.precondition == "geometry_sha"
    assert "not readable" in str(exc.value)


# ---------------- S: disclosure docstrings --------------------------------


def test_the_derivation_loop_documents_its_single_bootstrap_stream():
    """S1. One continuing stream from the single §4.3 bootstrap seed, consumed
    in the registered grid order — NOT per-cell independence and NOT CRN across
    cells, neither of which was ever registered."""
    src = inspect.getsource(drv._run_families)
    assert "ONE continuing bootstrap stream" in src
    assert "winner's-curse" in src


def test_the_seam_documents_the_dup_first_slot_fall_through():
    """F22-L. The duplicate zone can only return a PRIOR success, so a
    trajectory's first slot has zero realized dup probability. ~1e-4 absolute
    against the 0.00538 centre, and identical across cells and parities — so no
    comparison is affected, only the marginal."""
    from sibyl.research.rsi_experiment.a9_seam import _C4NuisanceDriftGenerator

    doc = _C4NuisanceDriftGenerator.__doc__ or ""
    assert "first slot" in doc.lower()
    assert "0.00538" in doc
    assert "1e-4" in doc


# ---------------- U: the verdict names EVERY fired sub-condition ----------


def test_the_full_run_verdict_lists_every_fired_sub_condition(tmp_path):
    """§7.4: which sub-condition fired is itself informative, and more than one
    can fire at once — a headline ``deciding_quantity`` alone would silently
    drop the rest."""
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    fired = verdict["fired_sub_conditions"]
    assert isinstance(fired, list)
    assert set(fired) <= {"validity_band", "empty_window", "ff_gate"}

    recomputed = drv._deciding_quantity(
        verdict["verdict"],
        tau_min=verdict["tau_min"],
        ff_gate=verdict["ff_gate"],
        pow_=verdict["pow"],
    )
    assert fired == recomputed["fired"]
    if verdict["verdict"] == "INVALID":
        assert fired, "an INVALID verdict must name at least one fired sub-condition"


# ==========================================================================
# Amendment 1 (2026-09-05) — parallel generation, worker-aware feasibility
# ==========================================================================
#
# The amendment document itself lives on another branch (PR #2114), so every
# test here drives a FIXTURE through the `amendment_dir` override rather than
# the real file. `test_the_amendment_fixtures_match_the_real_documents_shape`
# pins the fixture's shape against the registration's own §9 convention, which
# is the thing the real document is written to satisfy.

_AMENDMENT_SIGNED = """# A9 Amendment 1 — parallel corpus generation

**Status: REGISTERED — operator-signed (§5), in force at the merge of PR #2114.**

## §2 What changes

Corpus generation MAY be distributed across `W` worker processes.

## §5 Sign-off surface

```
STATUS: REGISTERED — operator-signed
signed_by: dro (operator)
signed_at: 2026-09-05 (merge of PR #2114)
```
"""

_AMENDMENT_UNSIGNED = """# A9 Amendment 1 — parallel corpus generation

**Status: DRAFT — awaiting operator signature (merge-as-signature).**

## §2 What changes

Corpus generation MAY be distributed across `W` worker processes.

## §5 Sign-off surface

```
STATUS: DRAFT — unsigned. Signature is effected by the operator-authorized
merge of this document's PR.
signed_by: (pending)
```
"""

#: The anchoring trap: the marker appears, but only in the FRONT MATTER, ahead
#: of the sign-off section. A bare containment test reads this as signed.
_AMENDMENT_MARKER_BEFORE_SECTION = """# A9 Amendment 1 — parallel corpus generation

This document will read "REGISTERED — operator-signed" once the operator has
signed it. It is not signed yet.

## §5 Sign-off surface

```
STATUS: DRAFT — unsigned.
```
"""


def _write_amendment(tmp_path: Path, body: str, *, name: str | None = None) -> Path:
    """Plant an amendment fixture and return the directory to point
    ``amendment_dir`` at."""
    directory = tmp_path / "amendment-prereg"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / (name or drv.AMENDMENT_1_NAMES[0])).write_text(body, encoding="utf-8")
    return directory


def _fixed_clock(step: float = 1.0):
    """A deterministic monotonic clock: one tick per call.

    The sacrificial-corpus probe measures ``clock() - clock()``, and that number
    is sealed into ``c4_seam_verification.json``. A wall clock therefore makes
    two runs of the same study differ in a byte that has nothing to do with the
    study, which would defeat the whole point of a byte-identity comparison.
    """
    counter = {"t": 0.0}

    def tick() -> float:
        counter["t"] += step
        return counter["t"]

    return tick


def _pin_concurrency(monkeypatch, n: int) -> None:
    """Make a declared W host-independent.

    ``available_concurrency`` is a real measurement of the machine, so a test
    that declares W=16 on a 10-core laptop — or W=2 on a single-core CI runner —
    would otherwise be exercising Amendment 1 §2.1's shortfall clause by
    accident, and would pass or fail on the box rather than on the code. Every
    test that declares W > 1 pins this; the shortfall itself is tested by
    pinning it DELIBERATELY low.
    """
    monkeypatch.setattr(drv, "available_concurrency", lambda: n)


def _parallel_env(tmp_path: Path, out: str, **over):
    """A miniature but REAL run environment sized for the parallel tests.

    Smaller than ``_e2e_env`` (this test runs the whole study three times and
    spawns interpreters), but still ``n_rounds=2`` so the monotone prong is
    evaluable, and still every family non-empty so each generator configuration
    crosses a process boundary.
    """
    defaults = {
        "k_pairs": 2,
        "h_blocks": 2,
        "slots_per_block": 2,
        "n_rounds": 2,
        "b_resamples": 50,
        "r0": 3,
        "r1": 3,
        "r1_prime": 2,
        "tau_hat_corpora": 1,
        "n_perm": 20,
        "clock": _fixed_clock(),
    }
    defaults.update(over)
    cfg, ov = _mini_env(tmp_path, **defaults)
    return dataclasses.replace(cfg, out_dir=tmp_path / out), ov


# ---------------- the CLI surface ----------------------------------------


def test_workers_defaults_to_one_and_a_bad_value_refuses_to_launch():
    """``--workers`` defaults to the pre-amendment behaviour, and a value that
    is not an integer >= 1 is a refusal to LAUNCH (exit 1), never argparse's
    exit 2 — which is A9's non-adoption verdict code."""
    ap = drv.build_parser()
    assert ap.parse_args([]).workers == 1
    assert ap.parse_args(["--workers", "16"]).workers == 16
    for bad in ("0", "-1", "two", "1.5"):
        with pytest.raises(SystemExit) as exc:
            ap.parse_args(["--workers", bad])
        assert exc.value.code == 1, bad


def test_the_off_contract_modes_have_distinct_exit_codes():
    """3 and 4 are both outside §6.2's 0/1/2, and distinct from each other: a
    log grep must be able to tell a feasibility probe from a baseline
    recording, and neither from a verdict."""
    assert drv.FEASIBILITY_ONLY_EXIT == 3
    assert drv.IDENTITY_BASELINE_EXIT == 4
    assert {3, 4}.isdisjoint(set(drv._EXIT_CODES.values()))


def test_the_run_config_defaults_are_the_pre_amendment_regime():
    cfg = drv._RunConfig(out_dir=Path("/tmp/out"), geometry=Path("/tmp/g.npz"))
    assert cfg.workers == 1
    assert cfg.record_identity_baseline is False
    assert cfg.identity_baseline is None


# ---------------- §7.5: W is not a parameter ------------------------------


def test_the_parameter_set_is_blind_to_the_worker_count_and_to_the_amendment():
    """Amendment 1 §3: "the parameter set gains no key; a pre-amendment attempt
    and a post-amendment attempt share the same ``param_sha``".

    So the registered 24 h stays in the parameter file even when the attempt
    gated on 336 h — the REGIME is recorded in the manifest instead. Moving the
    literal would make every prior attempt in a lineage parameter-nonidentical
    and refuse the very re-run the amendment authorizes.
    """
    ps = drv.parameter_set(drv._TestOverrides())
    blob = json.dumps(ps)
    assert "workers" not in blob
    assert ps["feasibility_ceiling_hours"] == drv.FEASIBILITY_CEILING_HOURS == 24.0
    assert drv.AMENDMENT_1_CEILING_HOURS == 336.0
    assert "336" not in blob
    # and nothing worker-shaped can reach it: parameter_set takes ONLY overrides
    assert list(inspect.signature(drv.parameter_set).parameters) == ["ov"]


# ---------------- resolving the amendment ---------------------------------


def test_an_absent_amendment_is_the_quiet_pre_amendment_state(tmp_path):
    state = drv.resolve_amendment_1(
        dataclasses.replace(drv._TestOverrides(), amendment_dir=tmp_path / "nothing-here")
    )
    assert state.in_force is False
    assert state.name is None and state.sha256 is None
    assert "no Amendment 1 document" in state.detail


def test_an_unsigned_draft_is_present_but_not_in_force(tmp_path):
    directory = _write_amendment(tmp_path, _AMENDMENT_UNSIGNED, name=drv.AMENDMENT_1_NAMES[1])
    state = drv.resolve_amendment_1(
        dataclasses.replace(drv._TestOverrides(), amendment_dir=directory)
    )
    assert state.name == drv.AMENDMENT_1_NAMES[1]
    assert state.in_force is False
    assert state.sha256 is not None, "a present document is still provenance"
    assert "UNSIGNED" in state.detail


def test_a_marker_only_BEFORE_the_sign_off_section_is_NOT_signed(tmp_path):
    """The registration's §9 anchoring discipline, applied to §5: a bare
    containment test would read front matter, a quoted marker, or a narrative
    paragraph as an operator signature."""
    directory = _write_amendment(tmp_path, _AMENDMENT_MARKER_BEFORE_SECTION)
    body = (directory / drv.AMENDMENT_1_NAMES[0]).read_text()
    assert drv.AMENDMENT_1_SIGNATURE_MARKER in body, "the containment test would accept this"
    state = drv.resolve_amendment_1(
        dataclasses.replace(drv._TestOverrides(), amendment_dir=directory)
    )
    assert state.in_force is False


def test_a_signed_amendment_is_in_force_under_either_filename(tmp_path):
    """At the merge that effects the signature the ``DRAFT-`` prefix may or may
    not drop, and a driver that knew only one name would silently keep applying
    the pre-amendment regime after the operator had signed."""
    for name in drv.AMENDMENT_1_NAMES:
        directory = _write_amendment(tmp_path / name, _AMENDMENT_SIGNED, name=name)
        state = drv.resolve_amendment_1(
            dataclasses.replace(drv._TestOverrides(), amendment_dir=directory)
        )
        assert state.in_force is True, name
        assert state.name == name


def test_the_signed_filename_wins_over_a_stale_draft(tmp_path):
    """Both names present: the signed one is consulted, so a stale DRAFT left
    beside it cannot un-sign the amendment."""
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED, name=drv.AMENDMENT_1_NAMES[0])
    (directory / drv.AMENDMENT_1_NAMES[1]).write_text(_AMENDMENT_UNSIGNED, encoding="utf-8")
    state = drv.resolve_amendment_1(
        dataclasses.replace(drv._TestOverrides(), amendment_dir=directory)
    )
    assert state.in_force is True
    assert state.name == drv.AMENDMENT_1_NAMES[0]


def test_a_present_but_unreadable_amendment_refuses_rather_than_reading_unsigned(tmp_path):
    """Absence is the quiet state; unreadable PRESENCE is a broken instrument.
    Reading it as unsigned would let a corrupt file downgrade a signed
    amendment to W=1 without saying so."""
    directory = tmp_path / "amendment-prereg"
    directory.mkdir()
    (directory / drv.AMENDMENT_1_NAMES[0]).write_bytes(b"\xff\xfe not utf-8 \x00")
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.resolve_amendment_1(dataclasses.replace(drv._TestOverrides(), amendment_dir=directory))
    assert exc.value.precondition == "operator_signature"


def test_the_amendment_fixture_shape_matches_the_registrations_own_convention():
    """The fixtures are not free-form: they mirror the marker and the anchored
    sign-off heading the REAL registration uses, which is what the real
    amendment document is written to satisfy."""
    assert drv.AMENDMENT_1_SIGNATURE_MARKER == drv.PREREG_SIGNATURE_MARKER
    assert drv.AMENDMENT_1_SIGNATURE_SECTION.startswith("## §")
    assert drv.AMENDMENT_1_SIGNATURE_SECTION in _AMENDMENT_SIGNED
    signed_at = _AMENDMENT_SIGNED.rfind(drv.AMENDMENT_1_SIGNATURE_SECTION)
    assert drv.AMENDMENT_1_SIGNATURE_MARKER in _AMENDMENT_SIGNED[signed_at:]
    assert drv.AMENDMENT_1_SIGNATURE_MARKER not in _AMENDMENT_UNSIGNED


# ---------------- the worker declaration gate -----------------------------


def _apply_env(tmp_path: Path, body: str | None, workers: int, **cfg_over):
    directory = None if body is None else _write_amendment(tmp_path, body)
    ov = dataclasses.replace(drv._TestOverrides(), amendment_dir=directory or (tmp_path / "none"))
    cfg = drv._RunConfig(
        out_dir=tmp_path / "out", geometry=tmp_path / "g.npz", workers=workers, **cfg_over
    )
    st = drv._Preflight(workers=workers)
    return cfg, ov, st


@pytest.mark.parametrize(
    "body",
    [None, _AMENDMENT_UNSIGNED, _AMENDMENT_MARKER_BEFORE_SECTION],
    ids=["absent", "unsigned", "marker-before-section"],
)
def test_workers_above_one_refuses_without_a_signed_amendment(tmp_path, monkeypatch, body):
    """LOUD, not silent. An operator who declared 16 workers and quietly got 1
    would discover it from the wall clock, days into a fourteen-day study."""
    _pin_concurrency(monkeypatch, 8)
    cfg, ov, st = _apply_env(tmp_path, body, workers=2)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._apply_amendment_1(cfg, ov, st)
    assert exc.value.precondition == "worker_declaration"
    assert "requires Amendment 1" in str(exc.value)


@pytest.mark.parametrize("body", [None, _AMENDMENT_UNSIGNED], ids=["absent", "unsigned"])
def test_without_the_amendment_W_is_one_and_the_registered_gate_stands(tmp_path, body):
    cfg, ov, st = _apply_env(tmp_path, body, workers=1)
    drv._apply_amendment_1(cfg, ov, st)
    assert st.workers == 1
    assert st.ceiling_hours == drv.FEASIBILITY_CEILING_HOURS == 24.0
    assert drv.gating_corpus_count(ov, amendment_in_force=st.amendment.in_force) == 3202


def test_a_signed_amendment_admits_W_and_raises_the_ceiling(tmp_path, monkeypatch):
    _pin_concurrency(monkeypatch, 64)
    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=16)
    drv._apply_amendment_1(cfg, ov, st)
    assert st.amendment.in_force
    assert st.workers == 16
    assert st.ceiling_hours == 336.0
    assert drv.gating_corpus_count(ov, amendment_in_force=True) == 3204


def test_a_W_above_the_poolable_corpus_count_refuses(tmp_path, monkeypatch):
    """Amendment 1 §2.1: the derivation's three cells are ONE serial island, so
    at most ``N_gen - S`` corpora are poolable. A W above that would make the
    §2.2 projection describe a run that cannot be provisioned."""
    _pin_concurrency(monkeypatch, 100_000)
    n_gen = 3204
    boundary = n_gen - drv.AMENDMENT_1_SERIAL_ISLAND_CORPORA
    assert boundary == 3201

    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=boundary)
    drv._apply_amendment_1(cfg, ov, st)  # the boundary itself is allowed
    assert st.workers == boundary

    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=boundary + 1)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._apply_amendment_1(cfg, ov, st)
    assert exc.value.precondition == "worker_declaration"
    assert "poolable" in str(exc.value)


def test_recording_the_baseline_cannot_itself_run_in_parallel(tmp_path, monkeypatch):
    """The baseline IS the W=1 side of the comparison; recording it under
    parallelism would compare the parallel path against itself."""
    _pin_concurrency(monkeypatch, 8)
    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=2, record_identity_baseline=True)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._apply_amendment_1(cfg, ov, st)
    assert exc.value.precondition == "worker_declaration"


@pytest.mark.timeout(300)
def test_a_parallel_launch_refuses_BEFORE_the_generating_precondition(tmp_path):
    """The whole run, end to end: --workers 2 with no amendment seals a refusal,
    exits 1, and has generated NOTHING — the refusal lands in the
    ``operator_signature`` precondition, which runs before the sacrificial
    corpus that ``seam_round_trip_sacrificial`` generates."""
    cfg, ov = _mini_env(tmp_path, amendment_dir=tmp_path / "no-amendment")
    cfg = dataclasses.replace(cfg, workers=2)
    rc = drv.run(cfg, ov)
    assert rc == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["verdict"] == "STRUCTURAL_REFUSAL"
    assert verdict["deciding_quantity"] == "precondition:worker_declaration"
    assert verdict["preconditions_run"] == ["parameter_identity", "operator_signature"]
    assert not (cfg.out_dir / "corpora").exists(), "a refused launch generated a corpus"
    # the attempt record still says what was ASKED for, which is the number an
    # operator reading the lineage needs
    attempt = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]
    assert attempt["metadata"]["workers"] == 2
    assert attempt["metadata"]["amendment"] is None


# ---------------- the worker-aware projection -----------------------------


def test_the_unamended_projection_is_the_pre_amendment_formula_exactly():
    """The defaults reduce to ``probe_seconds x n_corpora / 3600`` — which is
    what makes a W=1 attempt byte-identical to a pre-amendment one."""
    rec = drv.feasibility_record(probe_seconds=10.0, n_corpora=3202, n_corpora_actual=3204)
    assert rec["projected_hours"] == 32020 / 3600.0
    assert rec["ceiling_hours"] == 24.0
    assert (rec["workers"], rec["serial_island_corpora"], rec["contingency"]) == (1, 0, 1.0)
    assert rec["amendment"] is None


def test_the_amended_projection_divides_only_the_poolable_corpora(tmp_path, monkeypatch):
    """Amendment 1 §2.2/§2.3, all three moves at once: the 3,204 count, the
    1.10 contingency, and the UNDIVIDED serial island.

    The null test is the last assertion: a projection that divided the whole
    count by W — pricing the derivation island as parallel — would come out
    SMALLER, i.e. would refuse later. Under-projection is the one direction a
    feasibility gate must never fail in.
    """
    _pin_concurrency(monkeypatch, 64)
    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=16)
    drv._apply_amendment_1(cfg, ov, st)
    st.seam = {"probe_seconds": 4417.5}  # gmk's own measured t_corpus
    drv._pre_feasibility_probe(cfg, ov, st)

    f = st.feasibility
    assert f["n_corpora_worst_case"] == 3204
    assert f["n_corpora_actual_worst_case"] == 3204
    assert f["workers"] == 16
    assert f["serial_island_corpora"] == 3
    assert f["contingency"] == 1.10
    assert f["ceiling_hours"] == 336.0
    assert f["amendment"] == drv.AMENDMENT_1_NAMES[0]

    study = ((3204 - 3) / 16 + 3) * 1.10 * 4417.5 / 3600.0
    probe = 6 * 1.10 * 4417.5 / 3600.0
    assert f["study_projected_hours"] == pytest.approx(study)
    assert f["identity_probe_corpora"] == 6
    assert f["identity_probe_projected_hours"] == pytest.approx(probe)
    assert f["projected_hours"] == pytest.approx(study + probe)
    assert f["projected_hours"] < 336.0, "the amendment's own arithmetic must clear its ceiling"

    naive = 3204 * 1.10 * 4417.5 / 16 / 3600.0
    assert f["study_projected_hours"] > naive


def test_the_amended_gate_still_refuses_a_study_that_does_not_fit(tmp_path):
    """The ceiling raise can only convert a refusal into a run — it cannot
    disarm the gate. At W=1 on gmk's measured corpus the registered study is
    still ~4,300 h and still refuses."""
    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=1)
    drv._apply_amendment_1(cfg, ov, st)
    st.seam = {"probe_seconds": 4417.5}
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._pre_feasibility_probe(cfg, ov, st)
    assert exc.value.precondition == "feasibility_probe"
    assert "336.0 h ceiling" in str(exc.value)
    assert drv.AMENDMENT_1_NAMES[0] in str(exc.value)


def test_the_serial_island_is_the_registered_grid_not_a_literal():
    """S is DERIVED from the nuisance grid, so a grid change cannot leave the
    projection quietly pricing three cells that no longer exist."""
    assert drv.AMENDMENT_1_SERIAL_ISLAND_CORPORA == len(drv.NUISANCE_CELLS) == 3
    assert drv.REGISTERED_WORST_CASE_CORPORA == 3202
    ov = drv._TestOverrides()
    assert drv.worst_case_corpus_count(ov) == drv.REGISTERED_WORST_CASE_CORPORA
    assert (
        drv.actual_worst_case_corpus_count(ov)
        == drv.REGISTERED_WORST_CASE_CORPORA + len(drv.NUISANCE_CELLS) - 1
        == 3204
    )


# ---------------- the runner: order, failure, isolation -------------------


class _FakeFuture:
    """The two methods :func:`parallel_task_runner` uses, and nothing else."""

    def __init__(self, executor, fn, task):
        self._executor, self._fn, self._task = executor, fn, task
        self.done = False
        self._value = None
        self._exc: BaseException | None = None

    def _settle(self):
        self._executor.settled.append(self._task.index)
        try:
            self._value = self._fn(self._task)
        except BaseException as exc:  # noqa: BLE001 — a future stores its exception
            self._exc = exc
        self.done = True

    def result(self):
        if not self.done:
            self._executor.on_first_read(self)
        if self._exc is not None:
            raise self._exc
        return self._value

    def cancel(self):
        if self.done:
            return False
        self._executor.cancelled.append(self._task.index)
        return True


class _FakeExecutor:
    """A pool substitute with a controllable completion order.

    ``mode="reverse"`` settles EVERY pending task in reverse submission order
    the first time any result is read — so if the runner reassembled by
    completion it would return the family backwards. ``mode="lazy"`` settles a
    task only when its own future is read, which leaves the tail genuinely
    pending and therefore genuinely cancellable.
    """

    def __init__(self, mode: str):
        self.mode = mode
        self.pending: list[_FakeFuture] = []
        self.submitted: list[int] = []
        self.settled: list[int] = []
        self.cancelled: list[int] = []

    def submit(self, fn, task):
        fut = _FakeFuture(self, fn, task)
        self.pending.append(fut)
        self.submitted.append(task.index)
        return fut

    def on_first_read(self, fut):
        if self.mode == "lazy":
            fut._settle()
            return
        for pending in reversed(self.pending):
            if not pending.done:
                pending._settle()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_pool(monkeypatch, mode: str, *, corpus_for) -> _FakeExecutor:
    """Wire a fake pool in, with an in-process ``make_corpus``. The submitted
    callable is still the REAL :func:`_worker_task`, so the task's own
    generate → reduce → seam-round-trip path is exercised."""
    executor = _FakeExecutor(mode)
    ctx = drv._WorkerContext(
        k_pairs=1, h_blocks=2, slots_per_block=20, n_rounds=1, geom=None, base_batch=None
    )
    monkeypatch.setattr(drv, "make_corpus", corpus_for)
    monkeypatch.setattr(drv, "_WORKER_CONTEXT", ctx)
    monkeypatch.setattr(drv, "_new_executor", lambda workers, ctx_: executor)
    return executor


def test_the_parallel_runner_reassembles_by_position_not_by_completion(monkeypatch):
    """Amendment 1 §2.1's second serial-island clause: "family records are
    reassembled in index order before any paired statistic (the discordant-pair
    zip is positional)".

    The null is the last assertion — completion really WAS reversed, so a
    runner built on ``as_completed`` would have returned this family backwards.
    """
    corpus = _one_ineligible_corpus()
    executor = _fake_pool(monkeypatch, "reverse", corpus_for=lambda **kw: corpus)
    ctx = drv._WorkerContext(1, 2, 20, 1, None, None)

    out = drv.collect_h0_family(
        range(1, 6), binding_cell=1.0, tau=0.5, run=drv.parallel_task_runner(ctx, 4)
    )
    assert [rec["index"] for rec in out["binding"]] == [1, 2, 3, 4, 5]
    assert executor.settled == [5, 4, 3, 2, 1], "the completion order was not actually reversed"


def test_the_discordant_zip_sees_both_doses_in_index_order(monkeypatch):
    """The re-dose case, which is where an ordering bug would actually bite: H0
    submits each index TWICE (binding, then 1.0x), so the reassembly is keyed by
    submission POSITION — an index-keyed dict would collide and silently drop
    half the family."""
    corpus = _one_ineligible_corpus()
    _fake_pool(monkeypatch, "reverse", corpus_for=lambda **kw: corpus)
    ctx = drv._WorkerContext(1, 2, 20, 1, None, None)

    out = drv.collect_h0_family(
        range(1, 5), binding_cell=2.0, tau=0.5, run=drv.parallel_task_runner(ctx, 4)
    )
    assert [rec["index"] for rec in out["binding"]] == [1, 2, 3, 4]
    assert [rec["index"] for rec in out["one_x"]] == [1, 2, 3, 4]
    assert [rec["cell"] for rec in out["binding"]] == [2.0] * 4
    assert [rec["cell"] for rec in out["one_x"]] == [1.0] * 4
    assert out["n_binding"] == out["n_one_x"] == 4


def test_a_runner_that_returns_records_out_of_order_REFUSES():
    """The null test for the reassembly assertion itself. Without it an
    out-of-order family produces a discordant-pair count that is not the
    registered statistic — silently, because every value involved is a
    plausible rate."""
    corpus = _one_ineligible_corpus()
    serial = drv.serial_task_runner(lambda r, *, cell, drift: corpus)

    def scrambled(tasks):
        return list(reversed(serial(tasks)))

    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.collect_h0_family(range(1, 4), binding_cell=1.0, tau=0.5, run=scrambled)
    assert exc.value.precondition == "family_reassembly"
    assert "index order" in str(exc.value)

    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.collect_drift_family(
            range(2001, 2004),
            tau=0.5,
            drift=drv.DriftSpec(kind="parity_asymmetric", stream="a_null", delta=0.1),
            family="h1",
            run=scrambled,
        )
    assert exc.value.precondition == "family_reassembly"


def test_the_lowest_index_failure_wins_and_the_remainder_is_cancelled(monkeypatch):
    """Serial semantics under parallelism: the refusal that gets sealed is the
    one a W=1 run would have hit FIRST, not whichever worker happened to fail
    first. Awaiting by completion would make the sealed refusal message depend
    on scheduling."""
    corpus = _one_ineligible_corpus()

    def flaky(**kw):
        if kw["index"] in (2, 4):
            raise drv.StructuralRefusal(
                f"corpus r={kw['index']} cell={kw['cell']}: instrument refusal — injected",
                precondition="corpus_generation",
            )
        return corpus

    executor = _fake_pool(monkeypatch, "lazy", corpus_for=flaky)
    ctx = drv._WorkerContext(1, 2, 20, 1, None, None)

    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.collect_h0_family(
            range(1, 6), binding_cell=1.0, tau=0.5, run=drv.parallel_task_runner(ctx, 4)
        )
    assert "r=2" in str(exc.value) and "r=4" not in str(exc.value)
    assert exc.value.precondition == "corpus_generation"
    assert executor.settled == [1, 2], "work continued past the deciding failure"
    assert executor.cancelled == [3, 4, 5]


def test_a_worker_refusal_is_BYTE_FOR_BYTE_the_refusal_a_serial_run_would_seal(monkeypatch):
    """The parallel path must not merely refuse — it must refuse with the SAME
    precondition and the SAME text, or a sealed ``verdict.json`` would say
    something different depending on how the study was executed."""
    corpus = _one_ineligible_corpus()

    def flaky(**kw):
        if kw["index"] == 3:
            raise drv.StructuralRefusal(
                f"corpus r={kw['index']} cell={kw['cell']}: instrument refusal — A9DriftRefusal",
                precondition="corpus_generation",
            )
        return corpus

    tasks = [drv._CorpusTask(index=r, cell=1.0, family="h0", tau=0.5) for r in range(1, 5)]

    monkeypatch.setattr(drv, "make_corpus", flaky)
    serial = drv.serial_task_runner(
        lambda r, *, cell, drift: drv.make_corpus(index=r, cell=cell, drift=drift)
    )
    with pytest.raises(drv.StructuralRefusal) as serial_exc:
        drv.run_task_batch(tasks, serial)

    executor = _fake_pool(monkeypatch, "lazy", corpus_for=flaky)
    ctx = drv._WorkerContext(1, 2, 20, 1, None, None)
    with pytest.raises(drv.StructuralRefusal) as parallel_exc:
        drv.run_task_batch(tasks, drv.parallel_task_runner(ctx, 2))

    assert str(parallel_exc.value) == str(serial_exc.value)
    assert parallel_exc.value.precondition == serial_exc.value.precondition == "corpus_generation"
    assert executor.cancelled == [4]


def test_a_broken_pool_becomes_a_sealed_corpus_generation_refusal(monkeypatch):
    """A dead pool, an unpicklable payload, an OOM-killed child: the POOL is
    part of the instrument, and an instrument failure is a refusal, never a
    bare traceback that merely happens to exit 1.

    Driven through ``parallel_task_runner`` rather than ``run_task_batch``,
    because that is where the wrap now lives — see
    ``test_a_serial_family_failure_still_seals_as_internal_error`` for why it
    must not live in the shared path.
    """

    def broken(workers, ctx):
        raise RuntimeError("A process in the process pool was terminated abruptly")

    monkeypatch.setattr(drv, "_new_executor", broken)
    ctx = drv._WorkerContext(1, 2, 20, 1, None, None)
    tasks = [drv._CorpusTask(index=1, cell=1.0, family="h0", tau=0.5)]
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.run_task_batch(tasks, drv.parallel_task_runner(ctx, 2))
    assert exc.value.precondition == "corpus_generation"
    assert "terminated abruptly" in str(exc.value)
    # the message must not call a failure "parallel" when the same wrapper text
    # would be read by an operator diagnosing any corpus-generation failure
    assert "parallel" not in str(exc.value)


def test_the_parallel_environment_restores_what_it_mutated(monkeypatch):
    """The parent's ``sys.path`` and ``OMP_NUM_THREADS`` are mutated so spawned
    children inherit them, and both are restored — a driver that is also
    imported by a test suite must not leak either."""
    monkeypatch.delenv("OMP_NUM_THREADS", raising=False)
    scripts_dir = str(Path(drv.__file__).resolve().parent)
    before = list(sys.path)

    with drv._parallel_environment():
        assert os.environ["OMP_NUM_THREADS"] == "1"
        assert scripts_dir in sys.path

    assert "OMP_NUM_THREADS" not in os.environ
    assert sys.path == before

    monkeypatch.setenv("OMP_NUM_THREADS", "8")
    with drv._parallel_environment():
        assert os.environ["OMP_NUM_THREADS"] == "1"
    assert os.environ["OMP_NUM_THREADS"] == "8", "a pre-existing value was not restored"


def test_a_serial_run_never_builds_a_pool(monkeypatch, tmp_path):
    """W=1 is the ORIGINAL path, not a one-worker special case of the parallel
    one — so no executor is ever constructed, and nothing touches sys.path."""
    monkeypatch.setattr(
        drv, "_new_executor", lambda *a, **k: pytest.fail("W=1 built a process pool")
    )
    cfg, ov = _mini_env(tmp_path)
    assert cfg.workers == 1
    drv.run(cfg, ov)


# ---------------- the byte-identity gate ----------------------------------


def test_corpus_digest_ignores_the_timestamp_and_nothing_else():
    """``ts`` is wall-clock and is the ONLY field that legitimately differs
    between two generations of the same corpus. A digest that ignored anything
    else would pass a run whose bytes really had moved."""
    corpus = _one_ineligible_corpus()
    base = drv.corpus_digest(corpus)

    for row in corpus.rows:
        row["ts"] = "2099-01-01T00:00:00+00:00"
    assert drv.corpus_digest(corpus) == base, "ts must not enter the digest"

    corpus.rows[0]["status"] = "duplicate"
    assert drv.corpus_digest(corpus) != base, "a status change must move the digest"


def test_the_digest_is_order_free_and_shares_ONE_sort_key_with_the_snapshot():
    """``make_corpus`` writes its snapshot in :func:`_row_sort_key` order and
    the digest hashes in it, so the gate cannot drift from the thing it
    certifies by the two growing separate sort keys."""
    corpus = _one_ineligible_corpus()
    base = drv.corpus_digest(corpus)
    shuffled = A7Corpus(list(reversed(corpus.rows)), k_pairs=1, h_blocks=2, slots_per_block=20)
    assert drv.corpus_digest(shuffled) == base
    src = inspect.getsource(drv.make_corpus)
    assert "key=_row_sort_key" in src


def test_the_identity_probe_plan_covers_the_serial_island_and_every_family():
    """Amendment 1 §2.1 names the derivation block explicitly: it is the one
    part of the plan that must NOT be parallelized, so the property being proven
    there is that it still produces identical bytes when the process driving it
    is also driving a pool."""
    serial, poolable = drv.identity_probe_plan(drv._TestOverrides())
    assert [t.cell for t in serial] == list(drv.NUISANCE_CELLS)
    assert {t.index for t in serial} == {drv.DERIVATION_INDEX}
    # what the island's digests prove is REPRODUCIBILITY (it is generated
    # serially in the baseline and serially again in the gate), never survival
    # of parallelism — §2.1 forbids pooling it, so there is no such claim
    assert len(serial) == drv.AMENDMENT_1_SERIAL_ISLAND_CORPORA
    assert [t.family for t in poolable] == ["h0", "h1", "h1_prime"]
    assert [t.index for t in poolable] == [drv.H0_START, drv.H1_START, drv.H1_PRIME_START]
    assert [t.drift and t.drift.kind for t in poolable] == [
        None,
        "parity_asymmetric",
        "parity_symmetric",
    ]
    assert all(t.digest for t in serial + poolable), "a probe corpus must be digested"
    # and an ANALYSIS-family task never pays the hash
    assert drv._CorpusTask(index=1, cell=1.0, family="h0", tau=0.1).digest is False


@pytest.mark.timeout(600)
def test_recording_the_baseline_seals_the_digests_and_exits_off_contract(tmp_path):
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED)
    cfg, ov = _parallel_env(tmp_path, "base", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, record_identity_baseline=True)

    rc = drv.run(cfg, ov)
    assert rc == drv.IDENTITY_BASELINE_EXIT == 4
    assert not (cfg.out_dir / "verdict.json").exists(), "a baseline run is not a verdict"

    payload = json.loads((cfg.out_dir / drv.IDENTITY_BASELINE_FILE_NAME).read_text())
    assert payload["recorded_at_workers"] == 1
    assert payload["param_sha"] == drv.parameter_set_sha(drv.parameter_set(ov))
    assert len(payload["probe"]) == 6
    assert [r["serial_island"] for r in payload["probe"]] == [True] * 3 + [False] * 3
    assert all(len(r["digest"]) == 64 for r in payload["probe"])
    # every probe corpus is distinct: a plan that generated one corpus six times
    # would compare it against itself and prove nothing
    assert len({r["digest"] for r in payload["probe"]}) == 6

    attempt = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]
    assert attempt["metadata"]["mode"] == "identity_baseline"
    assert attempt["metadata"]["identity_attestation"]["result"] == "recorded"
    # The probe regenerates r=0 at all three cells and must NOT persist them:
    # §4.3's retained derivation ledgers belong to the real run, and a probe
    # artifact sealed into `persisted_corpora` would be evidence of a
    # derivation that never happened. The sacrificial r=1001 IS persisted —
    # the seam-round-trip precondition owns it and runs in every mode.
    persisted = sorted(p.name for p in (cfg.out_dir / "corpora").iterdir())
    assert persisted == [f"r{drv.SACRIFICIAL_INDEX}_cell1.0x"]
    assert not any(name.startswith(f"r{drv.DERIVATION_INDEX}_") for name in persisted)


@pytest.mark.timeout(600)
def test_a_parallel_run_refuses_without_a_recorded_baseline(tmp_path, monkeypatch):
    """Amendment 1 §2.1's acceptance test is a LAUNCH GATE: a parallel run may
    not begin until its output has been shown identical to a serial one."""
    _pin_concurrency(monkeypatch, 4)
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED)
    cfg, ov = _parallel_env(tmp_path, "w2", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, workers=2)

    rc = drv.run(cfg, ov)
    assert rc == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "--record-identity-baseline" in verdict["detail"]


@pytest.mark.timeout(900)
def test_the_identity_gate_refuses_a_tampered_digest(tmp_path, monkeypatch):
    """The null test for the gate: if the recorded W=1 digest and the freshly
    measured W>1 one disagree, the run must refuse — not warn. A parallel run
    whose corpora differed from the serial ones would otherwise produce a
    complete, plausible, fully-sealed set of §6.3 artifacts describing a study
    nobody registered."""
    _pin_concurrency(monkeypatch, 4)
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED)
    base_cfg, base_ov = _parallel_env(tmp_path, "base", amendment_dir=directory)
    assert drv.run(dataclasses.replace(base_cfg, record_identity_baseline=True), base_ov) == 4

    baseline = base_cfg.out_dir / drv.IDENTITY_BASELINE_FILE_NAME
    payload = json.loads(baseline.read_text())
    # tamper with the LAST row: a poolable one, so the mismatch is produced by
    # the pool rather than by the serial island
    payload["probe"][-1]["digest"] = "0" * 64
    baseline.write_text(json.dumps(payload), encoding="utf-8")

    cfg, ov = _parallel_env(tmp_path, "w2", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, workers=2, identity_baseline=baseline)
    rc = drv.run(cfg, ov)

    assert rc == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "digest" in verdict["detail"] and "0000000000" in verdict["detail"]
    assert "h1_prime" in verdict["detail"]

    # GLM F26: the sealed REFUSAL manifest must record how many worker
    # processes actually returned work — a success-only field sealed a false
    # 0 here, masking that the pool DID engage before the gate refused.
    manifest = json.loads((cfg.out_dir / "manifest.json").read_text())
    assert manifest["attempts"][-1]["metadata"]["worker_pids_observed"] >= 2


@pytest.mark.timeout(600)
def test_a_baseline_recorded_for_a_different_study_refuses(tmp_path, monkeypatch):
    """A digest is only comparable within one parameter set and one geometry."""
    _pin_concurrency(monkeypatch, 4)
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED)
    base_cfg, base_ov = _parallel_env(tmp_path, "base", amendment_dir=directory)
    assert drv.run(dataclasses.replace(base_cfg, record_identity_baseline=True), base_ov) == 4

    baseline = base_cfg.out_dir / drv.IDENTITY_BASELINE_FILE_NAME
    payload = json.loads(baseline.read_text())
    payload["param_sha"] = "deadbeef" * 8
    baseline.write_text(json.dumps(payload), encoding="utf-8")

    cfg, ov = _parallel_env(tmp_path, "w2", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, workers=2, identity_baseline=baseline)
    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "different study" in verdict["detail"]


def test_the_derivation_cells_are_never_handed_to_the_task_runner(tmp_path, monkeypatch):
    """Amendment 1 §2.1's first serial-island clause, enforced structurally: the
    task runner is the ONLY thing that can ever be parallel, so proving the
    derivation never reaches it proves it can never be parallelized — at any W,
    now or after a later refactor."""
    real = drv._family_runner
    seen: list[int] = []

    def guard(cfg_, ov_, st_):
        inner = real(cfg_, ov_, st_)

        def run(tasks):
            indices = [t.index for t in tasks]
            assert drv.DERIVATION_INDEX not in indices, "the derivation block was pooled"
            seen.extend(indices)
            return inner(tasks)

        return run

    monkeypatch.setattr(drv, "_family_runner", guard)
    cfg, ov = _mini_env(tmp_path)
    drv.run(cfg, ov)
    assert seen, "no family was collected at all — the guard proved nothing"
    assert drv.DERIVATION_INDEX not in seen
    assert drv.SACRIFICIAL_INDEX not in seen


# ---------------- the acceptance test: W=2 == W=1, byte for byte ----------

#: Everything §6.3 seals except the manifest. The manifest legitimately differs
#: between a serial and a parallel attempt — it RECORDS the regime (workers,
#: worker_pids_observed, ceiling, amendment) and the elapsed wall clock — which is
#: exactly why the artifacts of record are the ones compared byte for byte.
_BYTE_IDENTICAL_ARTIFACTS = tuple(
    name for name in drv.ARTIFACT_NAMES if name != drv.MANIFEST_FILE_NAME
)


@pytest.mark.timeout(1800)
def test_a_parallel_run_seals_BYTE_IDENTICAL_artifacts_to_a_serial_one(tmp_path, monkeypatch):
    """Amendment 1 §2.1's acceptance test, at miniature scale and end to end.

    This is the load-bearing test of the whole amendment. Its claim — "a corpus
    generated at seed r under W = 16 is byte-identical to the same corpus under
    W = 1" — is the ONLY thing that makes ``W`` an execution property rather
    than a statistical parameter, and therefore the only thing that keeps a
    parallel run inside the registered study.

    Three real runs, no stubs beyond the usual ``_mini_env`` scale seam: the
    W=1 baseline recording, a full W=1 study, and a full W=2 study whose
    generation really does cross a process boundary (asserted via
    ``worker_pids_observed``). Every §6.3 artifact except the manifest is compared
    as RAW BYTES.

    The clock is the one thing pinned rather than measured: the sacrificial
    probe seals ``clock() - clock()`` into ``c4_seam_verification.json``, so a
    wall clock would make two runs of the same study differ in a byte that has
    nothing to do with the study.
    """
    _pin_concurrency(monkeypatch, 4)
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED)

    # ---- phase A: record the W=1 identity baseline -----------------------
    base_cfg, base_ov = _parallel_env(tmp_path, "base", amendment_dir=directory)
    assert drv.run(dataclasses.replace(base_cfg, record_identity_baseline=True), base_ov) == 4
    baseline = base_cfg.out_dir / drv.IDENTITY_BASELINE_FILE_NAME

    # ---- phase B: the serial study --------------------------------------
    w1_cfg, w1_ov = _parallel_env(tmp_path, "w1", amendment_dir=directory)
    rc1 = drv.run(w1_cfg, w1_ov)
    assert rc1 in (0, 2), f"the serial run did not reach a verdict (rc={rc1})"

    # ---- phase C: the same study, parallel ------------------------------
    w2_cfg, w2_ov = _parallel_env(tmp_path, "w2", amendment_dir=directory)
    w2_cfg = dataclasses.replace(w2_cfg, workers=2, identity_baseline=baseline)
    rc2 = drv.run(w2_cfg, w2_ov)
    assert rc2 == rc1, "the parallel run reached a DIFFERENT verdict"

    # ---- the acceptance criterion ---------------------------------------
    for name in _BYTE_IDENTICAL_ARTIFACTS:
        serial_bytes = (w1_cfg.out_dir / name).read_bytes()
        parallel_bytes = (w2_cfg.out_dir / name).read_bytes()
        assert serial_bytes == parallel_bytes, f"{name} is not byte-identical at W=2"

    # the test is not vacuous: the parallel run really did use more than one
    # process, and really did gate on the byte-identity probe
    w2_attempt = json.loads((w2_cfg.out_dir / "manifest.json").read_text())["attempts"][-1]
    w1_attempt = json.loads((w1_cfg.out_dir / "manifest.json").read_text())["attempts"][-1]
    assert w2_attempt["metadata"]["workers"] == 2
    assert w2_attempt["metadata"]["worker_pids_observed"] >= 2, "no second process ever ran"
    assert w1_attempt["metadata"]["workers"] == 1
    assert w1_attempt["metadata"]["worker_pids_observed"] == 1
    attestation = w2_attempt["metadata"]["identity_attestation"]
    assert attestation["result"] == "match" and attestation["n_probe_corpora"] == 6
    assert w1_attempt["metadata"]["identity_attestation"] is None

    # §7.5: W moved neither the parameter set nor its sha
    assert w2_attempt["param_sha"] == w1_attempt["param_sha"]
    assert (w1_cfg.out_dir / drv.PARAMETER_FILE_NAME).read_bytes() == (
        w2_cfg.out_dir / drv.PARAMETER_FILE_NAME
    ).read_bytes()

    # and the amendment regime is on the record in both, honestly
    for attempt in (w1_attempt, w2_attempt):
        assert attempt["metadata"]["ceiling_hours"] == 336.0
        assert attempt["metadata"]["amendment"] == drv.AMENDMENT_1_NAMES[0]
        assert attempt["metadata"]["amendment_state"]["signed"] is True
        assert attempt["metadata"]["wall_seconds_elapsed"] >= 0.0


@pytest.mark.timeout(600)
def test_an_unamended_run_records_the_pre_amendment_regime(tmp_path):
    """The other half of the merge-before-signature claim: with no amendment in
    the tree the manifest records W=1, the 24 h ceiling and a null amendment —
    and the feasibility record carries the registered 3,202, undivided."""
    cfg, ov = _mini_env(tmp_path, amendment_dir=tmp_path / "no-amendment")
    drv.run(cfg, ov)
    metadata = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]["metadata"]
    assert metadata["workers"] == 1
    assert metadata["worker_pids_observed"] == 1
    assert metadata["ceiling_hours"] == 24.0
    assert metadata["amendment"] is None
    assert metadata["amendment_state"]["signed"] is False
    assert metadata["identity_attestation"] is None
    feasibility = metadata["feasibility"]
    assert feasibility["workers"] == 1
    assert feasibility["serial_island_corpora"] == 0
    assert feasibility["contingency"] == 1.0
    assert feasibility["ceiling_hours"] == 24.0
    assert feasibility["n_corpora_worst_case"] == drv.worst_case_corpus_count(ov)


# ---------------- review follow-ups: shortfall, fencing, semantics ---------


def test_available_concurrency_is_at_least_one_and_prefers_affinity():
    """The projection divides by this number, so 0 is not a smaller answer — it
    is a crash. Affinity is preferred where it exists because a cgroup- or
    ``taskset``-restricted host reports its real budget there and its core count
    everywhere else."""
    assert drv.available_concurrency() >= 1
    src = inspect.getsource(drv.available_concurrency)
    assert (
        src.index("sched_getaffinity") < src.index("process_cpu_count") < src.index("cpu_count()")
    )


def test_a_worker_shortfall_RE_PROJECTS_and_refuses_when_that_breaches(
    tmp_path, monkeypatch, capsys
):
    """Amendment 1 §2.1's shortfall clause: ``W`` is a DECLARATION, and a host
    that cannot provision it does not make the declaration true.

    ``t_corpus`` here is gmk's own measured 4,417.5 s, which clears the 336 h
    ceiling at W=16 (274 h) and misses it by a factor of three at W=4 (1,084 h).
    So the refusal is produced ENTIRELY by the re-projection — a driver that
    projected at the declared W would have launched a fourteen-day study that
    takes forty-five days.
    """
    monkeypatch.setattr(drv, "available_concurrency", lambda: 4)
    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=16)
    drv._apply_amendment_1(cfg, ov, st)

    assert st.workers_declared == 16
    assert st.workers_available == 4
    assert st.workers == 4, "the effective W is the min of declared and available"
    assert "WORKER SHORTFALL" in capsys.readouterr().err

    st.seam = {"probe_seconds": 4417.5}
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._pre_feasibility_probe(cfg, ov, st)
    assert exc.value.precondition == "feasibility_probe"
    detail = str(exc.value)
    assert "RE-PROJECTION" in detail
    assert "EFFECTIVE W=4" in detail and "declared W=16" in detail

    # the null: at the DECLARED W the very same probe clears the ceiling, so the
    # refusal is the shortfall's doing and nothing else's
    cleared = drv.feasibility_record(
        probe_seconds=4417.5,
        n_corpora=3204,
        n_corpora_actual=3204,
        workers=16,
        workers_declared=16,
        serial_island=3,
        contingency=1.10,
        ceiling_hours=336.0,
    )
    assert cleared["projected_hours"] < 336.0


def test_a_shortfall_that_still_clears_the_ceiling_runs_at_the_effective_W(tmp_path, monkeypatch):
    """A downgrade is not automatically a refusal — it is a refusal only if the
    re-projection breaches. When it clears, the run proceeds at the effective W
    and all three numbers ride the record."""
    monkeypatch.setattr(drv, "available_concurrency", lambda: 4)
    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=16)
    drv._apply_amendment_1(cfg, ov, st)
    st.seam = {"probe_seconds": 100.0}
    drv._pre_feasibility_probe(cfg, ov, st)

    f = st.feasibility
    assert f["workers"] == 4 and f["workers_declared"] == 16 and f["workers_available"] == 4
    assert f["study_projected_hours"] == pytest.approx(((3204 - 3) / 4 + 3) * 1.10 * 100.0 / 3600.0)
    assert f["projected_hours"] == pytest.approx(
        f["study_projected_hours"] + 6 * 1.10 * 100.0 / 3600.0
    )
    assert f["projected_hours"] < 336.0


def test_no_shortfall_leaves_the_declared_W_untouched(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(drv, "available_concurrency", lambda: 64)
    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=16)
    drv._apply_amendment_1(cfg, ov, st)
    assert (st.workers, st.workers_declared, st.workers_available) == (16, 16, 64)
    assert "WORKER SHORTFALL" not in capsys.readouterr().err


def test_an_identity_baseline_under_the_sealed_root_refuses_and_CREATES_NOTHING(tmp_path):
    """§4.4's writing half, for the third operator-supplied path.

    ``_identity_baseline_outcome`` does ``mkdir(parents=True)`` and writes, so a
    baseline pointed under the sealed root would CREATE
    ``data/research/rsi_run4_a7`` — and every later launch would then refuse at
    ``sealed_corpus_isolation``, which cannot tell a real sealed corpus from a
    directory this driver made. One bad flag would brick the study.
    """
    sealed_root = tmp_path / "fleet"
    cfg, ov = _mini_env(tmp_path, sealed_corpus_root=sealed_root)
    inside = sealed_root / drv.SEALED_CORPUS_REL / "baseline.json"
    cfg = dataclasses.replace(
        cfg, workers=1, record_identity_baseline=True, identity_baseline=inside
    )
    before = _tree_bytes(tmp_path)

    rc = drv.run(cfg, ov)

    assert rc == 1
    assert not (sealed_root / drv.SEALED_CORPUS_REL).exists(), "the sealed root was created"
    assert not cfg.out_dir.exists(), "path isolation must write nothing at all"
    assert _tree_bytes(tmp_path) == before


def test_validate_paths_covers_every_operator_supplied_path():
    """A structural pin rather than three separate cases: the isolation check
    must enumerate every path the operator can aim at the filesystem, and the
    set of those paths is a property of ``_RunConfig``."""
    src = inspect.getsource(drv.validate_paths)
    for label in ("out_dir", "geometry", "identity_baseline", "identity_baseline_dir"):
        assert f'"{label}"' in src, label
    path_fields = {f.name for f in dataclasses.fields(drv._RunConfig) if "Path" in str(f.type)}
    assert path_fields == {
        "out_dir",
        "geometry",
        "identity_baseline",
        # Amendment 3 §4's custody directory is the FOURTH path an operator can
        # aim at the filesystem, and it belongs here for the same reason
        # `identity_baseline` does: the recorder does `mkdir(parents=True)` on
        # it, so one pointed under the sealed root would CREATE
        # `data/research/rsi_run4_a7` and brick every later launch.
        "identity_baseline_dir",
    }


def test_the_amendment_state_default_does_not_CLAIM_a_search_that_never_RAN(tmp_path):
    """``parameter_identity`` fires before ``operator_signature``, so a refusal
    there seals a manifest whose amendment block was never resolved. The default
    detail must say that, not "no document found" — an artifact of record
    claiming the driver looked and found nothing, when it never looked, is a
    false statement in the one place a reader trusts."""
    assert "not resolved" in drv._AmendmentState().detail
    assert "no Amendment 1 document" not in drv._AmendmentState().detail

    # the live path: a parameter-drift refusal, which fires in the FIRST
    # precondition and therefore never reaches the amendment resolver
    cfg, ov = _mini_env(tmp_path, r0=2)
    drv.run(cfg, ov)
    drifted = dataclasses.replace(ov, r0=3)
    assert drv.run(cfg, drifted) == 1

    attempts = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"]
    metadata = attempts[-1]["metadata"]
    assert metadata["refusal"]["precondition"] == "parameter_identity"
    assert metadata["amendment_state"]["detail"] == drv._AmendmentState().detail
    assert "no Amendment 1 document" not in json.dumps(metadata["amendment_state"])


@pytest.mark.timeout(600)
def test_a_baseline_recorded_under_parallelism_is_refused_on_read(tmp_path, monkeypatch):
    """``recorded_at_workers`` was written and never checked. A baseline
    recorded at W>1 is not a W=1 reference: it would compare the parallel path
    against itself and pass by construction."""
    _pin_concurrency(monkeypatch, 4)
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED)
    base_cfg, base_ov = _parallel_env(tmp_path, "base", amendment_dir=directory)
    assert drv.run(dataclasses.replace(base_cfg, record_identity_baseline=True), base_ov) == 4

    baseline = base_cfg.out_dir / drv.IDENTITY_BASELINE_FILE_NAME
    payload = json.loads(baseline.read_text())
    payload["recorded_at_workers"] = 8
    baseline.write_text(json.dumps(payload), encoding="utf-8")

    cfg, ov = _parallel_env(tmp_path, "w2", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, workers=2, identity_baseline=baseline)
    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "recorded_at_workers=8" in verdict["detail"]


@pytest.mark.timeout(300)
def test_a_missing_baseline_refuses_BEFORE_the_sacrificial_corpus(tmp_path, monkeypatch):
    """The cheap half of the gate is hoisted into ``operator_signature``: a
    missing or wrong-study baseline is answerable from a file read, and must not
    cost the ~74-minute sacrificial corpus that
    ``seam_round_trip_sacrificial`` spends."""
    _pin_concurrency(monkeypatch, 4)
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED)
    cfg, ov = _parallel_env(tmp_path, "w2", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, workers=2)

    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert verdict["preconditions_run"] == ["parameter_identity", "operator_signature"]
    assert not (cfg.out_dir / "corpora").exists(), "a corpus was spent on a missing file"


@pytest.mark.timeout(600)
def test_a_wrong_study_baseline_also_refuses_before_any_generation(tmp_path, monkeypatch):
    """The same hoist for the header check: ``param_sha`` is known in the first
    precondition, so a baseline from a different parameter set is caught there.
    (``geometry_sha256`` is not yet hashed at that point and is compared later,
    in the gate.)"""
    _pin_concurrency(monkeypatch, 4)
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED)
    base_cfg, base_ov = _parallel_env(tmp_path, "base", amendment_dir=directory)
    assert drv.run(dataclasses.replace(base_cfg, record_identity_baseline=True), base_ov) == 4

    baseline = base_cfg.out_dir / drv.IDENTITY_BASELINE_FILE_NAME
    payload = json.loads(baseline.read_text())
    payload["param_sha"] = "deadbeef" * 8
    baseline.write_text(json.dumps(payload), encoding="utf-8")

    cfg, ov = _parallel_env(tmp_path, "w2", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, workers=2, identity_baseline=baseline)
    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["preconditions_run"] == ["parameter_identity", "operator_signature"]
    assert not (cfg.out_dir / "corpora").exists()


def test_incoherent_flag_combinations_refuse_to_launch(capsys):
    """Each of these has a coherent-looking reading in which one flag is simply
    ignored. An operator who typed both is entitled to be told the run is not
    doing what the command line says — as a refusal to LAUNCH (exit 1), never
    argparse's exit 2."""
    for argv in (
        ["--feasibility-only", "--record-identity-baseline"],
        ["--identity-baseline", "/tmp/b.json"],
        ["--identity-baseline", "/tmp/b.json", "--workers", "1"],
    ):
        with pytest.raises(SystemExit) as exc:
            drv.main(argv)
        assert exc.value.code == 1, argv
        assert "REFUSING TO LAUNCH" in capsys.readouterr().err

    # and the coherent combinations still parse
    ap = drv.build_parser()
    assert ap.parse_args(["--identity-baseline", "/tmp/b.json", "--workers", "4"]).workers == 4
    assert ap.parse_args(
        ["--identity-baseline", "/tmp/b.json", "--record-identity-baseline"]
    ).record_identity_baseline


def test_a_structural_refusal_survives_pickling_with_its_precondition():
    """The parallel path carries refusals across a process boundary by pickle,
    and ``precondition`` is a plain attribute rather than an ``args`` member —
    it survives only because ``BaseException.__reduce__`` carries ``__dict__``.
    That is CPython's contract, not this driver's, so it is pinned here: if it
    ever changed, every worker refusal would silently seal as
    ``precondition="unknown"``."""
    import pickle

    original = drv.StructuralRefusal(
        "corpus r=7 cell=2.0: instrument refusal — A9DriftRefusal",
        precondition="corpus_generation",
        preserved_path="/tmp/manifest.json",
    )
    restored = pickle.loads(pickle.dumps(original))
    assert isinstance(restored, drv.StructuralRefusal)
    assert str(restored) == str(original)
    assert restored.precondition == "corpus_generation"
    assert restored.preserved_path == "/tmp/manifest.json"


# ==========================================================================
# Panel F25 — the launch deadlock, the unpaid probe, and inert gating
# ==========================================================================


def _registered_scale_env(tmp_path: Path, out: str, directory: Path, **over):
    """Miniature GEOMETRY, registered SCALE, and gmk's measured corpus cost.

    The §6.1.6 projection reads ``r0``/``r1``/``r1_prime`` and the probe's
    elapsed seconds — nothing else — so this env projects exactly as the real
    study does (~4,300 h at W=1) while generating corpora that take
    milliseconds. That is what makes the deadlock testable at all: my earlier
    tests ran at miniature scale, where the projection clears, and hid it.
    """
    defaults = {
        "r0": 1000,
        "r1": 1000,
        "r1_prime": 200,
        "clock": _fixed_clock(step=4417.5),
        "amendment_dir": directory,
    }
    defaults.update(over)
    return _parallel_env(tmp_path, out, **defaults)


@pytest.mark.timeout(900)
def test_recording_a_baseline_COMPLETES_at_registered_scale(tmp_path, monkeypatch):
    """The F25 CRITICAL, and its null in the same test.

    Baseline mode is forced to W=1; the W=1 study projection at registered scale
    always breaches the ceiling; and W>1 cannot launch without a baseline. So
    gating baseline mode on the study projection made the one mode that must
    precede every parallel launch impossible to complete.

    The paired assertion is the null: the SAME overrides under
    ``--feasibility-only`` really do refuse, so this test proves the skip is
    load-bearing rather than that the projection happens to clear.
    """
    _pin_concurrency(monkeypatch, 4)
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED)

    # the null: at these overrides the STUDY projection refuses
    probe_cfg, probe_ov = _registered_scale_env(tmp_path, "probe", directory)
    assert drv.run(dataclasses.replace(probe_cfg, feasibility_only=True), probe_ov) == 1
    refusal = json.loads((probe_cfg.out_dir / "verdict.json").read_text())
    assert refusal["deciding_quantity"] == "precondition:feasibility_probe"

    # and baseline mode nevertheless completes
    cfg, ov = _registered_scale_env(tmp_path, "base", directory)
    assert drv.run(dataclasses.replace(cfg, record_identity_baseline=True), ov) == 4

    payload = json.loads((cfg.out_dir / drv.IDENTITY_BASELINE_FILE_NAME).read_text())
    assert len(payload["probe"]) == 6
    assert payload["cost"]["corpora_generated"] == 6
    assert payload["cost"]["preconditions_skipped"] == ["feasibility_probe"]
    assert "gates STUDIES" in payload["cost"]["why_skipped"]

    metadata = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]["metadata"]
    assert metadata["preconditions_skipped"] == ["feasibility_probe"]
    assert "feasibility_probe" not in metadata["preconditions_run"]
    # every OTHER precondition still ran — a baseline is only ever recorded on a
    # verified instrument, sacrificial seam round-trip included
    assert metadata["preconditions_run"] == [
        name for name in drv.PRECONDITION_ORDER if name != "feasibility_probe"
    ]


@pytest.mark.timeout(600)
def test_feasibility_only_does_not_demand_a_baseline_first(tmp_path, monkeypatch):
    """``--feasibility-only`` never opens a pool and never reaches the gate, so
    requiring a 7.4 h baseline before a 74-minute go/no-go probe would invert
    the point of having a probe."""
    _pin_concurrency(monkeypatch, 4)
    directory = _write_amendment(tmp_path, _AMENDMENT_SIGNED)
    cfg, ov = _parallel_env(tmp_path, "probe", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, workers=2, feasibility_only=True)
    assert not (cfg.out_dir / drv.IDENTITY_BASELINE_FILE_NAME).exists()

    rc = drv.run(cfg, ov)

    assert rc == drv.FEASIBILITY_ONLY_EXIT == 3
    assert not (cfg.out_dir / "verdict.json").exists()
    metadata = json.loads((cfg.out_dir / "manifest.json").read_text())["attempts"][-1]["metadata"]
    assert metadata["mode"] == "feasibility_only"
    # the probe still PRICES the gate it did not run, because a go/no-go answer
    # that omitted the gate's corpora would be answering a different question
    assert metadata["feasibility"]["identity_probe_corpora"] == 6


def test_baseline_mode_requires_the_amendment_in_force(tmp_path, monkeypatch):
    """It is Amendment 1 §2.1 machinery — it records the W=1 side of a gate only
    a parallel run consults. An unsigned tree must not acquire a new
    corpus-generating mode."""
    _pin_concurrency(monkeypatch, 4)
    cfg, ov, st = _apply_env(tmp_path, None, workers=1, record_identity_baseline=True)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._apply_amendment_1(cfg, ov, st)
    assert exc.value.precondition == "worker_declaration"
    assert "does not acquire" in str(exc.value)


def test_a_declared_W_that_degrades_to_ONE_worker_refuses(tmp_path, monkeypatch):
    """The identity gate only runs at W>1, so a declared W>1 that silently
    degraded to serial would bypass a launch precondition because of the size of
    the machine. The command line keeps one meaning."""
    _pin_concurrency(monkeypatch, 1)
    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=4)
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv._apply_amendment_1(cfg, ov, st)
    assert exc.value.precondition == "worker_declaration"
    assert "cannot honour --workers 4" in str(exc.value)
    assert "1 effective worker" in str(exc.value)

    # and an HONEST serial declaration on the same host is fine
    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=1)
    drv._apply_amendment_1(cfg, ov, st)
    assert st.workers == 1


def test_the_identity_probe_is_PRICED_and_both_terms_are_disclosed():
    """The gate's own corpora are wall clock the registered §2.2 formula does
    not price, and under-projection is the forbidden direction.

    They are added as a SEPARATE term rather than folded into ``N_gen``, so the
    registered formula is still computed as registered and both numbers stay
    legible. The boundary is inclusive: the refusal is strictly ``>``.
    """
    common = dict(
        probe_seconds=3600.0,
        n_corpora=10,
        n_corpora_actual=10,
        workers=2,
        workers_declared=2,
        serial_island=3,
        contingency=1.0,
        probe_corpora=6,
    )
    study = ((10 - 3) / 2 + 3) * 1.0  # 6.5 h
    probe = 6 * 1.0  # 6.0 h, priced fully SERIAL — stricter than registered

    rec = drv.feasibility_record(**common, ceiling_hours=study + probe)
    assert rec["study_projected_hours"] == pytest.approx(study)
    assert rec["identity_probe_projected_hours"] == pytest.approx(probe)
    assert rec["projected_hours"] == pytest.approx(study + probe)
    assert rec["identity_probe_corpora"] == 6

    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.feasibility_record(**common, ceiling_hours=study + probe - 1e-9)
    assert "identity-probe corpora" in str(exc.value)

    # the null: WITHOUT the probe term the same study clears a ceiling it must
    # not clear — the probe term is doing the refusing, not the study term
    unpriced = drv.feasibility_record(**{**common, "probe_corpora": 0}, ceiling_hours=study)
    assert unpriced["projected_hours"] == pytest.approx(study)
    assert unpriced["identity_probe_projected_hours"] == 0.0


def test_a_serial_run_prices_no_probe_because_it_runs_none(tmp_path, monkeypatch):
    """The gate runs iff the attempt is parallel, so its corpora are priced iff
    they will actually be spent."""
    _pin_concurrency(monkeypatch, 64)
    cfg, ov, st = _apply_env(tmp_path, _AMENDMENT_SIGNED, workers=1)
    drv._apply_amendment_1(cfg, ov, st)
    st.seam = {"probe_seconds": 1.0}
    drv._pre_feasibility_probe(cfg, ov, st)
    assert st.feasibility["identity_probe_corpora"] == 0
    assert st.feasibility["identity_probe_projected_hours"] == 0.0
    assert st.feasibility["projected_hours"] == st.feasibility["study_projected_hours"]


@pytest.mark.timeout(300)
def test_a_serial_family_failure_still_seals_as_internal_error(tmp_path, monkeypatch):
    """Amendment 1's machinery must be INERT when it is not gating.

    Pre-amendment, an unexpected exception inside a family reached ``run()``'s
    wrapper and sealed as ``internal_error``. If the shared batch helper wrapped
    every exception as a ``corpus_generation`` refusal, a W=1 run — the
    regression baseline — would have quietly acquired a different refusal
    taxonomy than the study it is supposed to reproduce.
    """
    cfg, ov = _mini_env(tmp_path, amendment_dir=tmp_path / "no-amendment")
    assert cfg.workers == 1

    real = drv.make_corpus

    def boom(**kwargs):
        if kwargs["index"] in drv.analysis_families(ov)["h0"]:
            raise ValueError("an unmodeled defect on the family path")
        return real(**kwargs)

    monkeypatch.setattr(drv, "make_corpus", boom)
    assert drv.run(cfg, ov) == 1

    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:internal_error"
    assert "ValueError" in verdict["detail"]
    assert "corpus_generation" not in verdict["deciding_quantity"]


def test_a_worker_BaseException_is_sealed_rather_than_escaping(monkeypatch):
    """CPython's ``_process_worker`` catches ``BaseException`` in the child and
    ships it back, so a worker ``SystemExit`` is re-raised out of
    ``fut.result()`` — off the ``Exception`` tree, and under an ``except
    Exception`` wrap it would escape unsealed and exit 1 with no
    ``verdict.json``."""

    def suicidal(**kwargs):
        raise SystemExit(3)

    _fake_pool(monkeypatch, "lazy", corpus_for=suicidal)
    ctx = drv._WorkerContext(1, 2, 20, 1, None, None)
    tasks = [drv._CorpusTask(index=1, cell=1.0, family="h0", tau=0.5)]

    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.run_task_batch(tasks, drv.parallel_task_runner(ctx, 2))
    assert exc.value.precondition == "corpus_generation"
    assert "SystemExit" in str(exc.value)


def test_a_main_process_interrupt_still_propagates(monkeypatch):
    """The fix-F precedent: an operator's Ctrl-C is not a scientific outcome,
    and §7.5's no-partial-resume rule leaves nothing to seal. Sealing every
    BaseException would have swallowed it."""

    def interrupted(**kwargs):
        raise KeyboardInterrupt

    _fake_pool(monkeypatch, "lazy", corpus_for=interrupted)
    ctx = drv._WorkerContext(1, 2, 20, 1, None, None)
    tasks = [drv._CorpusTask(index=1, cell=1.0, family="h0", tau=0.5)]

    with pytest.raises(KeyboardInterrupt):
        drv.run_task_batch(tasks, drv.parallel_task_runner(ctx, 2))


def test_worker_pids_never_leave_the_runner_inside_a_record(monkeypatch):
    """The pid has to ride the record to cross a process boundary at all, but no
    §6.3 writer should be one new key away from leaking an execution detail into
    an artifact of record. After the runner, a record simply has no pid."""
    corpus = _one_ineligible_corpus()
    tasks = [drv._CorpusTask(index=r, cell=1.0, family="h0", tau=0.5) for r in (1, 2)]

    # the reducer DOES stamp it — otherwise this test would pass vacuously
    assert "worker_pid" in drv.reduce_task(tasks[0], corpus)

    seen: set[int] = set()
    serial = drv.serial_task_runner(lambda r, *, cell, drift: corpus, observed_pids=seen)
    for rec in serial(tasks):
        assert "worker_pid" not in rec
    assert seen == {os.getpid()}

    _fake_pool(monkeypatch, "reverse", corpus_for=lambda **kw: corpus)
    pooled: set[int] = set()
    parallel = drv.parallel_task_runner(
        drv._WorkerContext(1, 2, 20, 1, None, None), 2, observed_pids=pooled
    )
    for rec in parallel(tasks):
        assert "worker_pid" not in rec
    assert pooled


def test_swapping_the_two_DOSES_within_a_pair_refuses(monkeypatch):
    """Index order alone is not enough. H0 submits each index twice, so a family
    whose binding and 1.0x records were swapped WITHIN each pair still has every
    index ascending — and every discordant pair inverted."""
    corpus = _one_ineligible_corpus()
    serial = drv.serial_task_runner(lambda r, *, cell, drift: corpus)

    def swapped(tasks):
        out = list(serial(tasks))
        for i in range(0, len(out) - 1, 2):
            out[i], out[i + 1] = out[i + 1], out[i]
        return out

    # the null: the indices really are still in ascending order
    tasks = [
        drv._CorpusTask(index=r, cell=c, family="h0", tau=0.5)
        for r in (1, 2, 3)
        for c in (2.0, 1.0)
    ]
    assert [rec["index"] for rec in swapped(tasks)] == [1, 1, 2, 2, 3, 3]

    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.collect_h0_family(range(1, 4), binding_cell=2.0, tau=0.5, run=swapped)
    assert exc.value.precondition == "family_reassembly"


def test_available_concurrency_reads_the_affinity_mask(monkeypatch):
    """Driven through each branch rather than asserted against the source, so
    the test would fail if the fallbacks were reordered or a branch dropped."""
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {0, 1, 2}, raising=False)
    assert drv.available_concurrency() == 3

    def denied(pid):
        raise OSError("affinity unavailable")

    monkeypatch.setattr(os, "sched_getaffinity", denied, raising=False)
    monkeypatch.setattr(os, "process_cpu_count", lambda: 7, raising=False)
    assert drv.available_concurrency() == 7

    monkeypatch.delattr(os, "sched_getaffinity", raising=False)
    monkeypatch.setattr(os, "process_cpu_count", lambda: None, raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 5)
    assert drv.available_concurrency() == 5

    monkeypatch.setattr(os, "cpu_count", lambda: None)
    assert drv.available_concurrency() == 1, "a projection divided by zero is not smaller"


def test_feasibility_record_refuses_an_undeclared_parallel_W():
    """(GLM F26) workers_declared is a load-bearing disclosure field: defaulting
    it to the EFFECTIVE W at W>1 would erase a shortfall from the record."""
    with pytest.raises(ValueError, match="workers_declared is required"):
        drv.feasibility_record(probe_seconds=10.0, n_corpora=3204, n_corpora_actual=3204, workers=4)
    # W=1 stays unambiguous: declared defaults to 1 truthfully
    rec = drv.feasibility_record(probe_seconds=10.0, n_corpora=3202, n_corpora_actual=3204)
    assert rec["workers_declared"] == 1


def test_identity_baseline_under_feasibility_only_refuses(tmp_path, capsys):
    """(GLM F26) --identity-baseline is never read by --feasibility-only; a flag
    the run ignores must refuse, not vanish."""
    with pytest.raises(SystemExit) as exc:
        drv.main(
            [
                "--out-dir",
                str(tmp_path / "out"),
                "--geometry",
                str(tmp_path / "geom.npz"),
                "--feasibility-only",
                "--workers",
                "4",
                "--identity-baseline",
                str(tmp_path / "b.json"),
            ]
        )
    assert exc.value.code == 1
    assert "never read under --feasibility-only" in capsys.readouterr().err


# ==========================================================================
# Amendment 3 (2026-09-07) — the §2.1 gate compares STORED ROWS
# ==========================================================================
#
# The whole of this block exercises the REAL call sites: the artifact is built
# by `drv.run` in `--record-identity-baseline` mode and the gate is exercised by
# `drv.run` at W=2. Nothing here calls `identity_gate_stored_rows` directly,
# because the thing under test is a LAUNCH PRECONDITION and half of what could
# break it is the wiring (which regime is selected, when the manifest is read,
# what is generated before what is verified) rather than the comparison itself.
#
# The Amendment 3 document lands in `docs/preregistration/` UNSIGNED, so every
# test here drives a FIXTURE through the `amendment_dir` override.
# `test_the_real_amendment_3_signature_state_matches_its_front_matter` is the
# one test that reads the real file, and it is the only thing standing between
# a doc-shape regression and a driver that reads a DRAFT as signed.

#: The amendment DOCUMENT. It carries no signature and cannot be made to carry
#: one: under the detached-sidecar scheme nothing in this text is read to decide
#: whether the amendment is in force — the document is read only to be hashed
#: and named. The §7/§8/§9 prose is here so the fixture is shaped like the file
#: that ships, and so that prose ABOUT signing is demonstrably inert.
_A3_DOC = """# A9/C4 Amendment 3 — the §2.1 gate compares stored rows

**Status: DRAFT — unsigned.** Neither signature surface is in this document.
Both are detached JSON sidecars under `docs/preregistration/signatures/`.

## §2 Registered row-field allowlist

The comparison subject is the registered 22-field content allowlist.

## §7 How this amendment is signed

The operator writes the sign-off sidecar, which names this document's own
sha256; the §6 re-record then runs and prints a manifest sha; the operator
writes the addendum sidecar naming that sha. Nothing written into THIS file
signs anything.

## §8 Sign-off surface — detached

The nine registered questions. The sidecar's `questions` map answers them.

- A9-A3-Q1 (replace the §2.1 comparison subject): PENDING
- A9-A3-Q9 (the custody regime): PENDING

## §9 Addendum surface — detached

The addendum sidecar names the recorded baseline's manifest sha256.
"""

#: The same document with the RETIRED prose marker planted in it, four ways.
#: Under the six-round prose convention each of these was — or was one parser
#: bug away from being — a live false-sign. Under the sidecar scheme they are
#: all just text, and `test_a3_the_retired_marker_string_in_the_md_signs_nothing`
#: is the direct regression for F33-F37.
_A3_RETIRED_MARKER = "REGISTERED — operator-signed"

_A3_MARKER_IN_PROSE = (
    _A3_DOC
    + f"""
## §10 Notes

This document will read "{_A3_RETIRED_MARKER}" once the operator has signed it.
"""
)

_A3_MARKER_IN_A_FENCE = (
    _A3_DOC
    + f"""
## §10 Notes

```
STATUS: {_A3_RETIRED_MARKER}
IDENTITY_BASELINE_MANIFEST_SHA256: {"a" * 64}
```
"""
)

_A3_MARKER_IN_A_BLOCKQUOTE = (
    _A3_DOC
    + f"""
## §10 Notes

> STATUS: {_A3_RETIRED_MARKER}
> signed_by: dro (operator)
"""
)

_A3_MARKER_AS_A_BARE_STATUS_LINE = (
    _A3_DOC
    + f"""
## §10 Notes

STATUS: {_A3_RETIRED_MARKER}
signed_by: dro (operator)
signed_at: 2026-09-07
"""
)

#: The document as it looked under the retired convention: full `## §8` and
#: `## §9` surfaces carrying signed STATUS blocks, a manifest sha, and nine
#: CONFIRMED Q-lines. This EXACT text used to resolve the amendment in force
#: with a signed addendum; it must now mean nothing at all.
_A3_FULL_PROSE_SIGNATURE = f"""# A9/C4 Amendment 3 — the §2.1 gate compares stored rows

**Status: REGISTERED — operator-signed.**

## §8 Sign-off surface

```
STATUS: {_A3_RETIRED_MARKER}. Signature effected by the merge of PR #9999.
A9-A3-Q1 (replace the §2.1 comparison subject): CONFIRMED — operator word "go"
signed_by: dro (operator)
signed_at: 2026-09-07 (merge of PR #9999)
```

## §9 Addendum — identity baseline manifest

```
STATUS: {_A3_RETIRED_MARKER}. Signature effected by the merge of PR #9998.
IDENTITY_BASELINE_MANIFEST_SHA256: {"b" * 64}
signed_by: dro (operator)
signed_at: 2026-09-07 (merge of PR #9998)
```
"""

#: A document with NO section headings at all. A valid sidecar must sign it,
#: which is how this suite shows that no Markdown STRUCTURE is required either.
_A3_NO_HEADINGS = "amendment 3 — the §2.1 gate compares stored rows\n"


# ---------------- the detached signature sidecars -------------------------
#
# Every path, key and literal below is written out LONGHAND rather than read
# off the driver. A helper that derived the sidecar path from
# `drv._amendment_sidecar_path`, or the key set from `drv.SIGNOFF_SIDECAR_KEYS`,
# would agree with a broken driver by construction — it would move whenever the
# driver moved and could never witness the move.
# `test_a3_the_sidecar_fixtures_match_the_drivers_registered_shape` is the one
# place the two are compared, and it is what fails if they diverge.

_A3_SIDECAR_DIR = "signatures"
_A3_SIDECAR_SUFFIX = {"signoff": ".signoff.json", "addendum": ".addendum.json"}
_A3_QUESTION_IDS: tuple[str, ...] = tuple(f"A9-A3-Q{n}" for n in range(1, 10))
_A3_MANIFEST_KEY = "identity_baseline_manifest_sha256"


def _a3_doc_path(directory: Path, name: str | None = None) -> Path:
    return directory / (name or drv.AMENDMENT_3_NAMES[0])


def _a3_doc_sha(directory: Path, name: str | None = None) -> str:
    """sha256 of the amendment's BYTES — what the sidecar must name."""
    return hashlib.sha256(_a3_doc_path(directory, name).read_bytes()).hexdigest()


def _a3_sidecar_path(directory: Path, surface: str, *, name: str | None = None) -> Path:
    doc = name or drv.AMENDMENT_3_NAMES[0]
    stem = doc[: -len(".md")] if doc.endswith(".md") else doc
    return directory / _A3_SIDECAR_DIR / f"{stem}{_A3_SIDECAR_SUFFIX[surface]}"


def _a3_payload(
    directory: Path,
    surface: str,
    *,
    name: str | None = None,
    manifest_sha: str = "c" * 64,
    **over,
) -> dict:
    """A VALID sidecar payload for ``surface``, bound to the planted bytes."""
    payload: dict = {
        "format": "a9-preregistration-signature",
        "format_version": 1,
        "surface": surface,
        "amendment": name or drv.AMENDMENT_3_NAMES[0],
        "amendment_sha256": _a3_doc_sha(directory, name),
        "questions": dict.fromkeys(_A3_QUESTION_IDS, "CONFIRMED"),
        "operator_word": "go — compare the stored rows, not the digests",
        "signed_by": "dro (operator)",
        "signed_at": "2026-09-08",
    }
    if surface == "addendum":
        payload[_A3_MANIFEST_KEY] = manifest_sha
    payload.update(over)
    return payload


def _write_a3_sidecar(
    directory: Path,
    surface: str,
    payload: dict | None = None,
    *,
    name: str | None = None,
    raw: bytes | None = None,
) -> Path:
    """Write one sidecar. ``raw`` writes bytes verbatim (malformed-JSON legs)."""
    path = _a3_sidecar_path(directory, surface, name=name)
    path.parent.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        path.write_bytes(raw)
    else:
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _sign_a3(directory: Path, *, name: str | None = None, **over) -> Path:
    """File the SIGN-OFF sidecar for the planted amendment (surface (i))."""
    return _write_a3_sidecar(
        directory, "signoff", _a3_payload(directory, "signoff", name=name, **over), name=name
    )


def _sign_addendum(directory: Path, manifest_sha: str, *, name: str | None = None, **over) -> Path:
    """File the ADDENDUM sidecar naming ``manifest_sha`` (surface (ii))."""
    return _write_a3_sidecar(
        directory,
        "addendum",
        _a3_payload(directory, "addendum", name=name, manifest_sha=manifest_sha, **over),
        name=name,
    )


def _plant(
    tmp_path: Path,
    *,
    a1: str = _AMENDMENT_SIGNED,
    a3: str | None = None,
    a3_name=None,
    signoff: bool = False,
    addendum_sha: str | None = None,
):
    """Both amendment documents in the ONE ``amendment_dir`` the driver reads,
    plus — when asked — Amendment 3's detached signature sidecars.

    Amendment 1 defaults to SIGNED because Amendment 3 amends an Amendment 1
    provision and the driver refuses it in the pre-amendment regime — so an A1
    that is merely absent would make every A3 test a test of that refusal.

    ``signoff``/``addendum_sha`` are the ONLY way a test puts Amendment 3 in
    force: the document text cannot do it. The sidecars are written AFTER the
    document, so they bind whatever bytes were planted.
    """
    directory = _write_amendment(tmp_path, a1)
    if a3 is not None:
        _a3_doc_path(directory, a3_name).write_text(a3, encoding="utf-8")
    if signoff:
        _sign_a3(directory, name=a3_name)
    if addendum_sha is not None:
        _sign_addendum(directory, addendum_sha, name=a3_name)
    return directory


# ---------------- custody artifact helpers --------------------------------


def _unlock(directory: Path) -> None:
    """Undo the recorder's 0o555/0o444 seal so a test can tamper. Every test
    that does this re-seals before launching, because the gate refuses a
    writable artifact and would otherwise answer with the WRONG mechanism."""
    directory.chmod(0o755)
    for path in directory.iterdir():
        path.chmod(0o644)


def _seal(directory: Path, manifest: dict) -> str:
    """Write the manifest through the driver's own sealer and restore the
    read-only custody mode. Returns the sha the §9 addendum must name."""
    _unlock(directory)
    sha = drv.write_sealed(directory / drv.IDENTITY_BASELINE_MANIFEST_NAME, manifest)
    for path in directory.iterdir():
        path.chmod(0o444)
    directory.chmod(0o555)
    return sha


def _read_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _write_rows(path: Path, rows: list[dict]) -> None:
    # `make_corpus`'s own snapshot encoding: default separators, insertion
    # order, one row per line (:1971). A re-serialization in any OTHER encoding
    # would move the file sha for a reason that has nothing to do with content.
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _rewrite_corpus(directory: Path, name: str, mutate) -> None:
    _unlock(directory)
    path = directory / name
    rows = _read_rows(path)
    mutate(rows)
    _write_rows(path, rows)


def _rebuild_manifest(directory: Path, base: dict, ov) -> dict:
    """Rebuild the manifest with the driver's OWN builder, which re-reads every
    file in ``directory`` through the strict loader and the registered
    canonicalizer. A hand-written manifest would agree with a corrupted
    directory by construction; this one cannot."""
    slots = drv._identity_probe_slots(ov)
    for slot, entry in zip(slots, base["corpora"], strict=True):
        slot["file"] = entry["file"]
    return drv._identity_baseline_manifest(
        directory,
        ov,
        slots=slots,
        param_sha=base["param_sha"],
        geometry_sha256=base["geometry_sha256"],
        frozen_surface_sha256=base["frozen_surface_sha256"],
        driver_sha256_start=base["driver_sha256_start"],
        driver_sha256_end=base["driver_sha256_end"],
        a9_module_shas_start=base["a9_module_shas_start"],
        a9_module_shas_end=base["a9_module_shas_end"],
        amendment_1_sha256=base["amendment_1_sha256"],
        amendment_3_sha256_at_recording=base["amendment_3_sha256_at_recording"],
        recorded_at=base["recorded_at"],
    )


def _rehash_custody(directory: Path, manifest: dict) -> dict:
    """Patch ONLY each file's custody sha256, leaving ``row_count`` and
    ``content_sha256`` as recorded.

    Needed because the production builder REFUSES on a corpus that no longer
    loads — which is itself the finding for the loader-visible half of the
    mutation matrix: the recorder could not have sealed such a corpus, so those
    legs have to be staged by hand at the one field the tamper invalidates.
    """
    for entry in manifest["corpora"]:
        entry["sha256"] = hashlib.sha256((directory / entry["file"]).read_bytes()).hexdigest()
    return manifest


class _Baseline(NamedTuple):
    dir: Path
    manifest: dict
    sha: str
    ov: object
    out_dir: Path


@pytest.fixture(scope="module")
def a3_baseline(tmp_path_factory):
    """ONE real ``--record-identity-baseline`` run, shared by the whole block.

    Recording is the expensive half and is the same real code path every time,
    so it runs once; every test that tampers takes a private ``copytree`` of it
    (``a3_custody``) and the shared artifact is never mutated.
    """
    root = tmp_path_factory.mktemp("a3_baseline")
    directory = _plant(root, a3=_A3_DOC, signoff=True)
    cfg, ov = _parallel_env(root, "rec", amendment_dir=directory)
    custody = root / "custody" / "baseline"
    cfg = dataclasses.replace(cfg, record_identity_baseline=True, identity_baseline_dir=custody)
    assert drv.run(cfg, ov) == drv.IDENTITY_BASELINE_EXIT
    raw = (custody / drv.IDENTITY_BASELINE_MANIFEST_NAME).read_bytes()
    yield _Baseline(
        dir=custody,
        manifest=json.loads(raw),
        sha=hashlib.sha256(raw).hexdigest(),
        ov=ov,
        out_dir=cfg.out_dir,
    )
    _unlock(custody)


@pytest.fixture
def a3_custody(tmp_path, a3_baseline):
    """A private, writable-on-teardown copy of the recorded baseline."""
    made: list[Path] = []

    def copy(name: str = "baseline") -> Path:
        dest = tmp_path / "custody" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(a3_baseline.dir, dest)
        made.append(dest)
        return dest

    yield copy
    for path in made:
        if path.exists():
            _unlock(path)


def _launch_w2(tmp_path, directory, baseline_dir, monkeypatch, *, out="w2", workers=2, **over):
    """A real W>1 launch through ``drv.run``. Returns (rc, verdict, metadata)."""
    _pin_concurrency(monkeypatch, 4)
    cfg, ov = _parallel_env(tmp_path, out, amendment_dir=directory)
    cfg = dataclasses.replace(cfg, workers=workers, identity_baseline_dir=baseline_dir, **over)
    rc = drv.run(cfg, ov)
    verdict_path = cfg.out_dir / "verdict.json"
    verdict = json.loads(verdict_path.read_text()) if verdict_path.exists() else None
    attempts = json.loads((cfg.out_dir / drv.MANIFEST_FILE_NAME).read_text())["attempts"]
    return rc, verdict, attempts[-1]["metadata"]


def _forbid_regeneration(monkeypatch) -> None:
    """v2 §9.2's tripwire, and the ONLY sound evidence that a refusal happened
    before anything was generated.

    "``out_dir/corpora`` holds only r1001" proves nothing here: the identity
    probe writes to ``corpora`` in NO mode — the gate's serial half is built
    with ``persist=False`` and the pooled half hands its workers
    ``persist_dir=None`` — so that assertion is true whether the probe ran zero
    times or six. Precedent: ``test_a_serial_run_never_builds_a_pool``.
    """
    monkeypatch.setattr(
        drv,
        "_run_identity_probe_records",
        lambda *a, **k: pytest.fail("the gate regenerated before verifying the artifact"),
    )


# ---------------- resolving Amendment 3's two detached sidecars -----------
#
# Amendment 3's signature is a detached JSON sidecar that names the amendment's
# own sha256. Six review rounds under the retired prose convention found four
# successive Markdown-parser holes and then their root cause -- a substring
# search over a text slice, so any occurrence anywhere signed the document --
# and a seventh hole no parser fix could have reached: the document's sha was
# RECORDED and never CHECKED, so an operator could sign the sign-off surface and
# the text could then be edited without a refusal.
#
# Every test below drives the REAL resolver, `drv.resolve_amendment_3`. None
# calls `_load_signature_sidecar` directly: half of what can break a signature
# is the wiring (which surface is read when, what happens when one is absent and
# the other is not), and a helper-level test cannot see any of it.


def _resolve_a3(directory: Path, tmp_path: Path):
    """Resolve at the real resolver, against a planted amendment directory."""
    _cfg, ov = _mini_env(tmp_path, amendment_dir=directory)
    return drv.resolve_amendment_3(ov)


def test_a3_absent_is_the_quiet_pre_amendment_state(tmp_path):
    directory = _plant(tmp_path)
    state = _resolve_a3(directory, tmp_path)
    assert state.in_force is False
    assert state.addendum_signed is False
    assert state.addendum_manifest_sha256 is None
    assert "no Amendment 3 document" in state.doc.detail


def test_a3_a_document_with_no_sidecar_is_present_but_NOT_in_force(tmp_path):
    """Ruling rule 1. Absence of a sidecar is the pre-signature state and the
    ONLY quiet outcome — the document is present, hashed and named, and inert."""
    directory = _plant(tmp_path, a3=_A3_DOC)
    state = _resolve_a3(directory, tmp_path)
    assert state.in_force is False
    assert state.doc.name == drv.AMENDMENT_3_NAMES[0]
    assert state.doc.sha256 == _a3_doc_sha(directory), "a present document is still provenance"
    assert "no sign-off sidecar" in state.doc.detail
    assert str(_a3_sidecar_path(directory, "signoff")) in state.doc.detail
    assert state.addendum_signed is False


def test_a3_a_valid_sign_off_sidecar_puts_the_amendment_in_force(tmp_path):
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    state = _resolve_a3(directory, tmp_path)
    assert state.in_force is True
    assert state.doc.signed is True
    assert state.doc.sha256 == _a3_doc_sha(directory)
    assert "operator-signed" in state.doc.detail
    assert str(_a3_sidecar_path(directory, "signoff")) in state.doc.detail
    assert _a3_doc_sha(directory) in state.doc.detail, "the detail must name what was bound"
    # the middle state: recording is licensed, no launch is
    assert state.addendum_signed is False
    assert "no addendum sidecar" in state.addendum_detail


def test_a3_a_valid_addendum_sidecar_names_the_manifest_sha(tmp_path):
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True, addendum_sha="d" * 64)
    state = _resolve_a3(directory, tmp_path)
    assert state.in_force is True
    assert state.addendum_signed is True
    assert state.addendum_manifest_sha256 == "d" * 64
    assert state.record()["addendum_manifest_sha256"] == "d" * 64
    assert "d" * 64 in state.addendum_detail


# ---------------- the binding: a signature names the bytes it signed ------


def test_a3_appending_one_byte_to_a_signed_document_REFUSES_naming_BOTH_shas(tmp_path):
    """**The headline.** The seventh hole, and the one no Markdown fix reached.

    Under the retired convention `_AmendmentState.sha256` was recorded and never
    compared, so an operator could sign the document and its text could then be
    edited — the field allowlist, the compare rule, the custody regime — and the
    driver would record a different sha without refusing. A signature that does
    not bind to what was signed is not a signature.

    One byte is appended, which is the smallest edit that changes nothing a
    reader would notice and everything the signature covers.
    """
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    signed_sha = _a3_doc_sha(directory)
    assert _resolve_a3(directory, tmp_path).in_force is True, "the fixture must start IN FORCE"

    path = _a3_doc_path(directory)
    path.write_bytes(path.read_bytes() + b"\n")
    edited_sha = _a3_doc_sha(directory)
    assert edited_sha != signed_sha, "the fixture edit did not move the sha"

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    detail = str(exc.value)
    assert signed_sha in detail, f"the refusal does not name the SIGNED sha: {detail}"
    assert edited_sha in detail, f"the refusal does not name the ACTUAL sha: {detail}"
    assert "edited after signing" in detail, detail


def test_a3_an_edit_that_preserves_length_still_breaks_the_binding(tmp_path):
    """A byte SWAP, not an append: nothing about the file's size or shape moves,
    and a length check or an mtime check would see nothing. Only the hash does."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    path = _a3_doc_path(directory)
    raw = path.read_bytes()
    path.write_bytes(raw.replace(b"22-field", b"23-field"))
    assert len(path.read_bytes()) == len(raw), "the fixture changed the length"

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    assert "edited after signing" in str(exc.value)


def test_a3_the_addendum_binds_the_document_bytes_independently(tmp_path):
    """Both surfaces carry the binding. An addendum whose `amendment_sha256`
    names other bytes is not a signature over THIS document, even beside a
    perfectly valid sign-off."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, "d" * 64, amendment_sha256="0" * 64)

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    detail = str(exc.value)
    assert "addendum" in detail and "0" * 64 in detail
    assert _a3_doc_sha(directory) in detail


# ---------------- the regression the whole mechanism exists for -----------

_A3_MARKER_IN_THE_DOCUMENT = {
    "in prose": _A3_MARKER_IN_PROSE,
    "in a fenced block at column zero": _A3_MARKER_IN_A_FENCE,
    "in a blockquote": _A3_MARKER_IN_A_BLOCKQUOTE,
    "as a bare column-zero STATUS line": _A3_MARKER_AS_A_BARE_STATUS_LINE,
    "as full prose §8 and §9 surfaces": _A3_FULL_PROSE_SIGNATURE,
}


@pytest.mark.parametrize("where", sorted(_A3_MARKER_IN_THE_DOCUMENT))
def test_a3_the_retired_marker_string_in_the_md_signs_NOTHING(tmp_path, where):
    """**The direct regression for F33-F37, and the reason the mechanism moved.**

    Four consecutive rounds each found a live false-sign in a Markdown parser
    under this signature: an `rfind` substring search, a line-anchored regex, a
    one-boolean fence toggle, and a CommonMark-close scanner whose missing end
    bound ran the sign-off slice to EOF. Each fix was right about the case it was
    shown and wrong about the next, because deciding "is this line a heading?" in
    full Markdown is a parser, and a parser is the wrong thing to put under a
    signature.

    So the question is retired rather than answered once more: the marker string
    appearing ANYWHERE in the .md — including the complete `## §8`/`## §9` STATUS
    blocks that used to sign it under the old convention — must mean nothing.

    This asserts the SECURITY PROPERTY, not a mechanism: whatever the document
    says, an amendment with no sidecar is NOT in force. A mechanism assertion
    ("the slice was bounded here") is exactly what made three of the four
    previous fixes look correct while the next attack walked through.
    """
    body = _A3_MARKER_IN_THE_DOCUMENT[where]
    assert _A3_RETIRED_MARKER in body, "fixture lost its marker"
    directory = _plant(tmp_path, a3=body)

    state = _resolve_a3(directory, tmp_path)

    assert state.in_force is False, f"the marker {where} signed the amendment"
    assert state.doc.signed is False, where
    assert state.addendum_signed is False, where
    assert state.addendum_manifest_sha256 is None, where
    assert "no sign-off sidecar" in state.doc.detail, where


def test_a3_a_document_whose_text_says_DRAFT_is_signed_by_a_valid_sidecar(tmp_path):
    """The other direction, and a REGISTERED GAP rather than an oversight: the
    sidecar binds the exact bytes, so what those bytes SAY about their own status
    is not consulted. The operator signed this document, front matter included."""
    assert "Status: DRAFT" in _A3_DOC, "fixture lost the DRAFT front matter"
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    assert _resolve_a3(directory, tmp_path).in_force is True


def test_a3_signed_at_is_REQUIRED_PRESENT_but_its_content_is_not_validated(tmp_path):
    """The one registered GAP in the scheme, pinned rather than left to prose.

    ``signed_at`` must be present — the key set is exact, and the corruption
    matrix's ``a missing signed_at`` leg is the refusing half — but its CONTENT
    is deliberately unchecked: the ruling registers no format for it, and it is
    provenance for a reader rather than part of the binding. So a sidecar dated
    "whenever" still signs. A reader who assumed otherwise would be trusting a
    check that does not exist, which is why this is a test and not a comment.
    """
    directory = _plant(tmp_path, a3=_A3_DOC)
    _sign_a3(directory, signed_at="whenever")
    assert _resolve_a3(directory, tmp_path).in_force is True


def test_a3_a_document_with_no_headings_at_all_is_signed_by_a_valid_sidecar(tmp_path):
    """No Markdown STRUCTURE is required either: the resolver reads the document
    only to hash and name it. A missing `## §8` used to be a refusal."""
    directory = _plant(tmp_path, a3=_A3_NO_HEADINGS, signoff=True)
    state = _resolve_a3(directory, tmp_path)
    assert state.in_force is True
    assert state.doc.sha256 == _a3_doc_sha(directory)


# ---------------- every fail-closed rule, at the resolver -----------------


def _drop(key):
    def mutate(payload: dict) -> None:
        payload.pop(key)

    return mutate


def _set(key, value):
    def mutate(payload: dict) -> None:
        payload[key] = value

    return mutate


def _answer(question, value):
    def mutate(payload: dict) -> None:
        payload["questions"][question] = value

    return mutate


def _unanswer(question):
    def mutate(payload: dict) -> None:
        payload["questions"].pop(question)

    return mutate


#: label -> (mutation of a VALID sign-off payload, substring the refusal must
#: name). Every entry is a way a sidecar can be wrong; the value pins that the
#: operator is TOLD which way, because these messages are their only diagnostic.
_A3_SIDECAR_CORRUPTIONS: dict[str, tuple] = {
    # rule 3 — the key set is exact
    "a missing key": (_drop("operator_word"), "missing ['operator_word']"),
    "a missing questions map": (_drop("questions"), "missing ['questions']"),
    "a missing signed_at": (_drop("signed_at"), "missing ['signed_at']"),
    "an unregistered extra key": (
        _set("approved_by", "a reviewer"),
        "unregistered ['approved_by']",
    ),
    # rule 4 — format, version and surface are the registered constants
    "a foreign format": (_set("format", "a9-signature"), "'format' is 'a9-signature'"),
    "a future format_version": (_set("format_version", 2), "'format_version' is 2"),
    "a JSON true for format_version": (
        _set("format_version", True),
        "'format_version' is True",
    ),
    "a stringly-typed format_version": (
        _set("format_version", "1"),
        "'format_version' is '1'",
    ),
    "the other surface's name": (_set("surface", "addendum"), "'surface' is 'addendum'"),
    # rule 5 — the sidecar must name the document being resolved
    "another amendment's name": (
        _set("amendment", "2026-09-05-a9-amendment-1-parallel-generation.md"),
        "'amendment' is '2026-09-05-a9-amendment-1-parallel-generation.md'",
    ),
    # rule 6 — the binding
    "a sha over other bytes": (_set("amendment_sha256", "0" * 64), "edited after signing"),
    # rule 7 — every registered question, and only those, answered CONFIRMED
    "a questions list": (_set("questions", ["A9-A3-Q1"]), "'questions' is a list"),
    "a questions string": (_set("questions", "CONFIRMED"), "'questions' is a str"),
    "an empty questions map": (_set("questions", {}), "missing ['A9-A3-Q1'"),
    "a PENDING question": (
        _answer("A9-A3-Q4", "PENDING"),
        "question A9-A3-Q4 answers 'PENDING'",
    ),
    "a lowercase confirmation": (
        _answer("A9-A3-Q1", "confirmed"),
        "question A9-A3-Q1 answers 'confirmed'",
    ),
    "a truthy non-answer": (_answer("A9-A3-Q9", True), "question A9-A3-Q9 answers True"),
    "an unanswered question": (_unanswer("A9-A3-Q7"), "missing ['A9-A3-Q7']"),
    "an unregistered question": (
        _answer("A9-A3-Q10", "CONFIRMED"),
        "unregistered ['A9-A3-Q10']",
    ),
    # rule 8 — the operator's own word IS the signature
    "an empty operator word": (_set("operator_word", ""), "'operator_word' is ''"),
    "a whitespace operator word": (_set("operator_word", "   "), "'operator_word' is '   '"),
    "a null operator word": (_set("operator_word", None), "'operator_word' is None"),
    "a listy operator word": (_set("operator_word", ["go"]), "'operator_word' is ['go']"),
    "an empty signer": (_set("signed_by", ""), "'signed_by' is ''"),
}


@pytest.mark.parametrize("label", sorted(_A3_SIDECAR_CORRUPTIONS))
def test_a3_a_corrupt_sign_off_sidecar_REFUSES_and_names_what_is_wrong(tmp_path, label):
    """Ruling rules 2-8, each at the real resolver.

    Present-but-invalid is never read as unsigned: that would silently downgrade
    a broken signature to the pre-amendment regime and tell the operator nothing.
    """
    mutate, expected = _A3_SIDECAR_CORRUPTIONS[label]
    directory = _plant(tmp_path, a3=_A3_DOC)
    payload = _a3_payload(directory, "signoff")
    mutate(payload)
    _write_a3_sidecar(directory, "signoff", payload)

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature", label
    detail = str(exc.value)
    assert expected in detail, f"{label}: {detail}"
    assert str(_a3_sidecar_path(directory, "signoff")) in detail, label


def test_a3_NOT_ONE_corrupt_sidecar_can_ever_resolve_the_amendment_IN_FORCE(tmp_path):
    """**The security property, swept over the whole matrix.**

    The per-case test above pins a MECHANISM (which message names which fault),
    and a mechanism assertion can pass against a broken implementation — a
    resolver that raised the right message and then, on some other path, returned
    a signed state would satisfy every one of them. This asserts the only thing
    that actually matters: an amendment that has not been validly signed is never
    in force, by any route, for any corruption.
    """
    for index, (label, (mutate, _expected)) in enumerate(sorted(_A3_SIDECAR_CORRUPTIONS.items())):
        box = tmp_path / f"case{index:02d}"
        box.mkdir()
        directory = _plant(box, a3=_A3_DOC)
        payload = _a3_payload(directory, "signoff")
        mutate(payload)
        _write_a3_sidecar(directory, "signoff", payload)
        try:
            state = _resolve_a3(directory, box)
        except drv.StructuralRefusal as exc:
            assert exc.precondition == "operator_signature", label
            continue
        pytest.fail(f"{label}: resolved quietly to in_force={state.in_force} instead of refusing")


_A3_UNPARSEABLE = {
    "truncated JSON": b'{"format": "a9-preregistration-signature"',
    "an empty file": b"",
    "a JSON array": b'["REGISTERED"]',
    "a JSON string": b'"REGISTERED"',
    "a JSON null": b"null",
    "a bare number": b"1",
    "not UTF-8": b"\xff\xfe{}",
    "Markdown, not JSON": b"STATUS: REGISTERED - operator-signed\n",
}


@pytest.mark.parametrize("label", sorted(_A3_UNPARSEABLE))
def test_a3_a_sidecar_that_is_not_a_JSON_OBJECT_refuses(tmp_path, label):
    """Ruling rule 2. A signature that is present and unreadable is never read as
    absent — that is the direction in which a broken file silently licenses the
    pre-amendment regime and nobody is told."""
    directory = _plant(tmp_path, a3=_A3_DOC)
    _write_a3_sidecar(directory, "signoff", raw=_A3_UNPARSEABLE[label])

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature", label
    detail = str(exc.value)
    assert ("not parseable JSON" in detail) or ("not a JSON object" in detail), detail


@pytest.mark.parametrize("surface", ["signoff", "addendum"])
def test_a3_a_dangling_symlink_at_a_sidecar_path_REFUSES(tmp_path, surface):
    """The F33 fix, on the sidecar paths. `Path.exists()` FOLLOWS symlinks, so a
    dangling link answers False and would be read as "no signature yet" —
    present-but-unreadable silently downgraded to absent. Presence must be
    lexical (`os.path.lexists`)."""
    directory = _plant(tmp_path, a3=_A3_DOC)
    path = _a3_sidecar_path(directory, surface)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(directory / "no-such-signature.json", path)
    assert not path.exists(), "the fixture link resolves, so it tests nothing"
    assert os.path.lexists(path)

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature", surface
    assert "not readable" in str(exc.value), surface


def test_a3_a_directory_at_a_sidecar_path_refuses(tmp_path):
    """Present, lexically there, and unreadable as bytes."""
    directory = _plant(tmp_path, a3=_A3_DOC)
    _a3_sidecar_path(directory, "signoff").mkdir(parents=True)

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    assert "not readable" in str(exc.value)


# ---------------- rule 9: the addendum requires the sign-off --------------


def test_a3_an_addendum_sidecar_without_a_sign_off_sidecar_REFUSES(tmp_path):
    """Ruling rule 9. Resolving this quietly — "addendum signed, amendment not in
    force" — would be inert only until the sign-off arrived, at which point a
    pre-existing addendum would silently become live. The registered order is
    sign-off, then the re-record, then the addendum naming its manifest sha."""
    directory = _plant(tmp_path, a3=_A3_DOC, addendum_sha="a" * 64)
    assert not os.path.lexists(_a3_sidecar_path(directory, "signoff"))

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    detail = str(exc.value)
    assert "NO sign-off sidecar" in detail, detail
    assert "cannot precede the signature" in detail, detail


def test_a3_an_invalid_sign_off_refuses_BEFORE_the_addendum_ordering_rule(tmp_path):
    """A docstring claim, verified rather than trusted: with a present-but-invalid
    sign-off beside a valid addendum, the sign-off's own validation raises first —
    so the operator is told their signature is malformed, not that their addendum
    is out of order."""
    directory = _plant(tmp_path, a3=_A3_DOC, addendum_sha="a" * 64)
    _write_a3_sidecar(directory, "signoff", _a3_payload(directory, "signoff", operator_word=""))

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    detail = str(exc.value)
    assert "'operator_word' is ''" in detail, detail
    assert "NO sign-off sidecar" not in detail, detail


_A3_BAD_MANIFEST_SHAS = {
    "uppercase hex": "A" * 64,
    "63 hex": "a" * 63,
    "65 hex": "a" * 65,
    "a trailing newline": "a" * 64 + "\n",
    "leading whitespace": " " + "a" * 64,
    "non-hex characters": "z" * 64,
    "an integer": 1234,
    "null": None,
    "the empty string": "",
}


@pytest.mark.parametrize("label", sorted(_A3_BAD_MANIFEST_SHAS))
def test_a3_an_addendum_manifest_sha_must_be_64_LOWERCASE_hex(tmp_path, label):
    """Ruling rule 10. The addendum's whole content is the identity of the
    recording it authenticates, so a value that is not a sha256 authenticates
    nothing. `fullmatch`, not `search`: a 64-hex run INSIDE a longer string is
    not a sha, and the trailing-newline leg is what a `search` would accept."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _write_a3_sidecar(
        directory,
        "addendum",
        _a3_payload(directory, "addendum", **{_A3_MANIFEST_KEY: _A3_BAD_MANIFEST_SHAS[label]}),
    )

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature", label
    assert _A3_MANIFEST_KEY in str(exc.value), label
    assert "64 lowercase hex" in str(exc.value), label


def test_a3_a_corrupt_ADDENDUM_sidecar_refuses_on_its_own_key_set(tmp_path):
    """The addendum carries the sign-off's nine keys PLUS the manifest sha, and
    the two key sets are checked against the surface being read — so a sign-off
    payload dropped at the addendum path is missing a key, not accepted."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    payload = _a3_payload(directory, "addendum")
    payload.pop(_A3_MANIFEST_KEY)
    _write_a3_sidecar(directory, "addendum", payload)

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    assert f"missing ['{_A3_MANIFEST_KEY}']" in str(exc.value)


# ---------------- where a sidecar must live to be a signature -------------


def test_a3_a_sidecar_beside_the_document_instead_of_in_signatures_signs_nothing(tmp_path):
    """The path is part of the mechanism: a signature is never mistaken for a
    registration document, and a file dropped in the wrong place is not one."""
    directory = _plant(tmp_path, a3=_A3_DOC)
    stray = directory / _a3_sidecar_path(directory, "signoff").name
    stray.write_text(json.dumps(_a3_payload(directory, "signoff")), encoding="utf-8")

    state = _resolve_a3(directory, tmp_path)

    assert state.in_force is False
    assert "no sign-off sidecar" in state.doc.detail


def test_a3_a_sidecar_written_for_the_OTHER_filename_is_not_adopted(tmp_path):
    """The sidecar name is derived from the document's own name, so a signature
    written for the DRAFT twin cannot be adopted by the signed file that
    supersedes it — the twin the resolver never reads."""
    directory = _plant(tmp_path, a3=_A3_DOC)
    (directory / drv.AMENDMENT_3_NAMES[1]).write_text(_A3_DOC, encoding="utf-8")
    _sign_a3(directory, name=drv.AMENDMENT_3_NAMES[1])

    state = _resolve_a3(directory, tmp_path)

    assert state.doc.name == drv.AMENDMENT_3_NAMES[0], "the resolver read the wrong document"
    assert state.in_force is False


def test_a3_is_signed_under_either_filename(tmp_path):
    """At the merge that drops the ``DRAFT-`` prefix the sidecar name moves with
    the document, and a driver that knew only one of them would keep applying the
    pre-amendment regime after the operator had signed."""
    for name in drv.AMENDMENT_3_NAMES:
        box = tmp_path / f"box-{name[:5]}"
        box.mkdir()
        directory = _plant(box, a3=_A3_DOC, a3_name=name, signoff=True)
        state = _resolve_a3(directory, box)
        assert state.in_force is True, name
        assert state.doc.name == name


def test_a3_the_signed_filename_wins_over_a_stale_draft(tmp_path):
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    (directory / drv.AMENDMENT_3_NAMES[1]).write_text(_A3_DOC, encoding="utf-8")
    _sign_a3(directory, name=drv.AMENDMENT_3_NAMES[1])
    state = _resolve_a3(directory, tmp_path)
    assert state.doc.name == drv.AMENDMENT_3_NAMES[0]
    assert state.in_force is True


def test_a3_a_present_but_unreadable_document_refuses_rather_than_reading_unsigned(tmp_path):
    directory = _plant(tmp_path)
    _a3_doc_path(directory).write_bytes(b"\xff\xfe not utf-8 \xff")
    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    assert "not readable" in str(exc.value)


# ---------------- the documents that actually ship ------------------------


def test_the_real_amendment_3_is_NOT_in_force_because_no_sidecar_exists():
    """The ONE test that reads the document that will actually ship.

    Amendment 3 is a pre-registration for a ~12-day study and it is UNSIGNED: it
    must stay inert, so that with it merged the driver behaves exactly as commit
    2690f293e does. Under the sidecar scheme inertness is a statement about the
    filesystem — no `signatures/` file exists — and it can no longer be undone by
    anything anyone writes into the .md.
    """
    directory = drv.repo_root() / "docs" / "preregistration"
    path = directory / drv.AMENDMENT_3_NAMES[0]
    assert path.exists(), f"the Amendment 3 document is not at {path}"

    state = drv.resolve_amendment_3(drv._TestOverrides(amendment_dir=directory))

    assert state.in_force is False, state.doc.detail
    assert state.addendum_signed is False
    assert state.addendum_manifest_sha256 is None
    assert state.doc.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert "no sign-off sidecar" in state.doc.detail
    for surface in ("signoff", "addendum"):
        sidecar = _a3_sidecar_path(directory, surface)
        assert not os.path.lexists(sidecar), f"a signature sidecar exists at {sidecar}"


def test_the_real_amendment_1_still_resolves_SIGNED_under_the_legacy_prose_path(tmp_path):
    """Amendments 1 and 2 are already merged and signed under the prose
    convention, and the sidecar work must not have changed their resolution. The
    real filed document, read from the real directory, still reads signed.

    The null test is the second leg: the same resolver run against a directory
    that does NOT hold the document reports the quiet absent state — so a green
    first leg cannot be a resolver that says "signed" to anything.
    """
    directory = drv.repo_root() / "docs" / "preregistration"
    assert (directory / drv.AMENDMENT_1_NAMES[0]).exists()

    state = drv.resolve_amendment_1(drv._TestOverrides(amendment_dir=directory))
    assert state.in_force is True, state.detail
    assert state.name == drv.AMENDMENT_1_NAMES[0]
    assert state.detail == "operator-signed"

    absent = drv.resolve_amendment_1(drv._TestOverrides(amendment_dir=tmp_path / "nothing"))
    assert absent.in_force is False


# ---------------- the fixtures, pinned against the driver -----------------


def test_a3_the_sidecar_fixtures_match_the_drivers_registered_shape(tmp_path):
    """The fixtures above are only evidence if they are shaped like the file an
    operator will actually write. Every literal in them is written out longhand
    precisely so this ONE test is where the two are compared: if the registered
    shape moves and the fixtures do not, this fails instead of the whole suite
    quietly re-testing a shape nobody registered.
    """
    assert _A3_SIDECAR_DIR == drv.AMENDMENT_3_SIGNATURE_DIR
    assert _A3_SIDECAR_SUFFIX == drv.SIGNATURE_SIDECAR_SUFFIXES
    assert set(_A3_SIDECAR_SUFFIX) == {drv.SIGNOFF_SURFACE, drv.ADDENDUM_SURFACE}
    assert _A3_QUESTION_IDS == drv.AMENDMENT_3_QUESTIONS
    assert _A3_MANIFEST_KEY == drv.SIGNATURE_MANIFEST_SHA_KEY

    directory = _plant(tmp_path, a3=_A3_DOC)
    for surface in _A3_SIDECAR_SUFFIX:
        assert _a3_sidecar_path(directory, surface) == drv._amendment_sidecar_path(
            _a3_doc_path(directory), surface
        )
    # the sidecar lives UNDER the document's directory, never beside it
    assert _a3_sidecar_path(directory, "signoff").parent == directory / "signatures"

    payload = {
        "format": "a9-preregistration-signature",
        "format_version": 1,
        "surface": "signoff",
        "amendment": drv.AMENDMENT_3_NAMES[0],
        "amendment_sha256": _a3_doc_sha(directory),
        "questions": dict.fromkeys(_A3_QUESTION_IDS, "CONFIRMED"),
        "operator_word": "go",
        "signed_by": "dro (operator)",
        "signed_at": "2026-09-08",
    }
    assert frozenset(payload) == drv.SIGNOFF_SIDECAR_KEYS
    assert frozenset(payload) | {_A3_MANIFEST_KEY} == drv.ADDENDUM_SIDECAR_KEYS
    assert payload["format"] == drv.SIGNATURE_SIDECAR_FORMAT
    assert payload["format_version"] == drv.SIGNATURE_SIDECAR_FORMAT_VERSION
    assert set(payload["questions"].values()) == {drv.SIGNATURE_CONFIRMED}

    # and the payload the helpers actually write is that payload
    built = _a3_payload(directory, "signoff", operator_word="go")
    assert built == payload, "the fixture builder drifted from the registered shape"
    addendum = _a3_payload(directory, "addendum", manifest_sha="e" * 64, operator_word="go")
    assert frozenset(addendum) == drv.ADDENDUM_SIDECAR_KEYS
    assert addendum.pop("surface") == drv.ADDENDUM_SURFACE
    assert addendum.pop(_A3_MANIFEST_KEY) == "e" * 64
    assert addendum == {k: v for k, v in payload.items() if k != "surface"}


def test_a3_the_drivers_trust_path_no_longer_carries_the_retired_PROSE_symbols():
    """Amendment 3 parses no Markdown, and this is the tripwire that keeps it
    that way: the prose-convention constants it used to read are GONE, so a
    future edit cannot quietly route the signature back through a text slice.

    `_sole_heading`, `_surface_signed` and `_STATUS_LINE_RE` deliberately remain
    — Amendments 1 and 2 are signed under the prose convention and their
    resolution must not change — so their continued presence is asserted too,
    beside the A1 tests that exercise them.
    """
    for retired in (
        "AMENDMENT_3_SIGNATURE_SECTION",
        "AMENDMENT_3_ADDENDUM_SECTION",
        "AMENDMENT_3_ADDENDUM_KEY",
        "_ADDENDUM_SHA_RE",
    ):
        assert not hasattr(drv, retired), f"{retired} is back — the prose path was re-opened"
    for legacy in ("_sole_heading", "_surface_signed", "_STATUS_LINE_RE", "_heading_occurrences"):
        assert hasattr(drv, legacy), f"{legacy} is the A1/A2 path and is still needed"
    assert "end_section" not in inspect.signature(drv._resolve_amendment).parameters
    assert list(inspect.signature(drv.resolve_amendment_3).parameters) == ["ov"]


# ---------------- the registered allowlist and its canonicalization -------

#: The two provenance names, written HERE as a literal and never read from the
#: driver. This is the whole point of v2 §9.1: `CONTENT_FIELDS` is the constant
#: the mutation matrix exists to police, so deriving the matrix from it would
#: make a birth-defect omission (a content field mis-filed as provenance) pass
#: the schema check, the union assertion, the static pin AND the matrix at once.
_PROVENANCE_NAMES_TEST_LOCAL = {"instrument_sha", "ts"}


def _real_row(tmp_path) -> dict:
    """One row from a corpus the REAL generator built through the frozen
    collector — the ground truth the allowlist is measured against."""
    cfg, ov = _mini_env(tmp_path)
    batch, geom = ov.geometry_loader(str(cfg.geometry))
    corpus = drv.make_corpus(
        index=drv.DERIVATION_INDEX, cell=1.0, drift=None, ov=ov, geom=geom, base_batch=batch
    )
    return dict(corpus.rows[0])


def test_a3_CONTENT_FIELDS_is_exactly_the_collectors_row_keys_minus_two_provenance_names(
    tmp_path,
):
    """The allowlist is derived from a LIVE row, not asserted against a literal
    the same author wrote in the same PR.

    Failure mode this exists for: `payload_hash` written into `PROVENANCE_FIELDS`
    instead of `CONTENT_FIELDS`. The 24-key union stays intact, so §2.3's schema
    check passes, a static tuple pin passes, and the golden vector passes —
    while the field silently stops being compared for ever.
    """
    row = _real_row(tmp_path)
    derived = set(row) - _PROVENANCE_NAMES_TEST_LOCAL
    assert len(derived) == 22, sorted(derived)
    assert derived == set(drv.CONTENT_FIELDS)
    assert set(drv.PROVENANCE_FIELDS) == _PROVENANCE_NAMES_TEST_LOCAL
    assert set(row) == set(drv._ROW_KEY_SET) == derived | _PROVENANCE_NAMES_TEST_LOCAL
    assert len(drv.CONTENT_FIELDS) == len(set(drv.CONTENT_FIELDS)) == 22
    # and the mutation matrix below is parametrized over THIS set, not over
    # `drv.CONTENT_FIELDS` — pinned here so a field can never be quietly
    # dropped from both the allowlist and its own test at once
    assert set(_A3_MUTATIONS) == derived


#: The golden vector's corpus: hand-built rows in the frozen collector's own
#: schema, at a scale small enough to write the expected first line by hand.
def _golden_corpus():
    return _grid_corpus(
        lambda *a: "gated_scored", k_pairs=1, h_blocks=2, slots_per_block=2, n_rounds=1
    )


#: EVERY one of the 22 registered key names, spelled out in the test source, in
#: the `sort_keys=True` order the canonicalizer emits. This literal is the only
#: place the field names are bound to reality at BIRTH rather than after commit:
#: a name dropped from `CONTENT_FIELDS` disappears from this line, and a name
#: added appears in it.
_A3_GOLDEN_FIRST_LINE = (
    b'{"arm":"A","block":0,"cell_permutation":null,"collection_index":0,'
    b'"distance_nats":null,"donor_index":null,"fed_history_hash":"0000000000000000",'
    b'"fed_token":"MRG3","fingerprint":null,"invalid_text":null,'
    b'"leg_d_bits":{"leg0":0.0,"leg1":0.0,"leg10":0.0,"leg2":0.0,"leg3":0.0,'
    b'"leg4":0.0,"leg5":0.0,"leg6":0.0,"leg7":0.0,"leg8":0.0,"leg9":0.0},'
    b'"model_id":"a9-c4-test","pair":0,'
    b'"params":{"nu":3.0,"scale_mult":1.0,"shift_sd":0.0},'
    b'"payload_hash":"0000000000000000","round":0,"schema_version":2,'
    b'"score_s_bits":0.0,"slot":0,"status":"gated_scored","stream":"a_null",'
    b'"world_block_id":"r0-u0-b0"}'
)


def test_a3_the_golden_vectors_first_line_is_the_hand_written_expected_bytes(tmp_path):
    """The canonicalization, pinned by a literal rather than by re-running the
    thing under test.

    Both sides of the §5.1 comparison go through ``canonical_content_bytes``, so
    a projection or serializer edit that dropped a field would move both sides
    identically and the compare would pass on 21 fields while claiming 22. The
    launch-time defence is the manifest's ``content_sha256`` (checked below);
    this is the CI defence, and it reddens before a live gate ever could.
    """
    corpus = _golden_corpus()
    # the hand-built golden rows really are the frozen collector's schema
    assert set(corpus.rows[0]) == set(_real_row(tmp_path))

    data = drv.canonical_content_bytes(corpus.rows, where="golden")
    lines = data.split(b"\n")
    assert lines[-1] == b"", "every canonical line is newline-terminated"
    assert len(lines) - 1 == len(corpus.rows)
    assert lines[0] == _A3_GOLDEN_FIRST_LINE
    for name in drv.CONTENT_FIELDS:
        assert f'"{name}":'.encode() in _A3_GOLDEN_FIRST_LINE, name
    for name in drv.PROVENANCE_FIELDS:
        assert f'"{name}":'.encode() not in _A3_GOLDEN_FIRST_LINE, name


def test_a3_the_canonicalizer_is_insensitive_to_provenance_and_to_order(tmp_path):
    """Provenance is what the gate must NOT see, and row arrival order is what
    a parallel run is allowed to change. Both are pinned in one place."""
    corpus = _golden_corpus()
    want = drv.canonical_content_bytes(corpus.rows, where="golden")

    shuffled = list(corpus.rows)
    random.Random(1234).shuffle(shuffled)
    relabelled = [
        {**row, "instrument_sha": "f" * 16, "ts": "1999-01-01T00:00:00+00:00"} for row in shuffled
    ]
    assert relabelled != corpus.rows
    assert drv.canonical_content_bytes(relabelled, where="golden") == want


def test_a3_a_25th_row_key_refuses_BEFORE_any_comparison():
    """§2.3 is fail-closed and has no denylist: a key added to the frozen
    collector is a refusal, never a silent inclusion (an unregistered quantity
    gating a launch) and never a silent exclusion (a gate blind to a real
    content change)."""
    rows = [dict(row) for row in _golden_corpus().rows]
    rows[0]["a_new_collector_field"] = 1
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.canonical_content_bytes(rows, where="baseline probe03.jsonl")
    assert exc.value.precondition == "byte_identity"
    assert "extra ['a_new_collector_field']" in str(exc.value)
    assert "baseline probe03.jsonl" in str(exc.value)


def test_a3_a_missing_content_key_refuses_naming_it():
    rows = [dict(row) for row in _golden_corpus().rows]
    del rows[0]["payload_hash"]
    with pytest.raises(drv.StructuralRefusal) as exc:
        drv.canonical_content_bytes(rows, where="fresh h0 r=1 cell=1.0")
    assert exc.value.precondition == "byte_identity"
    assert "missing ['payload_hash']" in str(exc.value)


def test_a3_a_non_finite_content_value_refuses_rather_than_serializing_NaN():
    """``allow_nan=False`` is stated explicitly. Python's default would emit a
    bare ``NaN`` token that no strict JSON reader accepts, and ``NaN != NaN``
    would then make a corpus fail to compare equal to ITSELF."""
    rows = [dict(row) for row in _golden_corpus().rows]
    rows[0]["distance_nats"] = float("nan")
    with pytest.raises(ValueError):
        drv.canonical_content_bytes(rows, where="golden")


# ---------------- the recorder --------------------------------------------


@pytest.mark.timeout(900)
def test_a3_recording_stores_the_six_probe_corpora_and_exits_off_contract(a3_baseline):
    """The §6 recorder, end to end, on the shared recording."""
    directory, manifest = a3_baseline.dir, a3_baseline.manifest
    names = sorted(path.name for path in directory.iterdir())
    assert names == [drv.IDENTITY_BASELINE_MANIFEST_NAME] + [
        f"probe0{i}_{stem}.jsonl"
        for i, stem in enumerate(
            [
                f"r{drv.DERIVATION_INDEX}_cell0.5",
                f"r{drv.DERIVATION_INDEX}_cell1.0",
                f"r{drv.DERIVATION_INDEX}_cell2.0",
                f"r{drv.H0_START}_cell1.0",
                f"r{drv.H1_START}_cell1.0",
                f"r{drv.H1_PRIME_START}_cell1.0",
            ]
        )
    ]

    # §4(d): sealed read-only, files and directory alike
    assert stat.S_IMODE(directory.stat().st_mode) == 0o555
    for path in directory.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o444, path

    assert manifest["format"] == drv.IDENTITY_BASELINE_FORMAT
    assert manifest["format_version"] == drv.IDENTITY_BASELINE_FORMAT_VERSION
    assert manifest["canonicalization_id"] == drv.CANONICALIZATION_ID
    assert manifest["content_fields"] == list(drv.CONTENT_FIELDS)
    assert manifest["provenance_fields"] == list(drv.PROVENANCE_FIELDS)
    assert manifest["recorded_at_workers"] == 1
    assert manifest["addendum_signed_at_recording"] is False
    assert manifest["driver_sha256_start"] == manifest["driver_sha256_end"] == drv._driver_sha()
    assert manifest["expected_rows_per_corpus"] == drv._expected_rows(a3_baseline.ov)
    assert [entry["position"] for entry in manifest["corpora"]] == list(range(6))
    assert [entry["serial_island"] for entry in manifest["corpora"]] == [True] * 3 + [False] * 3
    assert len({entry["content_sha256"] for entry in manifest["corpora"]}) == 6, (
        "six positions that share a content sha would be one corpus compared six times"
    )
    for entry in manifest["corpora"]:
        data = (directory / entry["file"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == entry["sha256"]
        assert entry["row_count"] == manifest["expected_rows_per_corpus"]

    # the staging sibling and the working stage are both gone
    assert not directory.with_name(directory.name + drv.IDENTITY_BASELINE_STAGING_SUFFIX).exists()
    assert not (a3_baseline.out_dir / drv.IDENTITY_PROBE_STAGE_DIR).exists()

    attempt = json.loads((a3_baseline.out_dir / drv.MANIFEST_FILE_NAME).read_text())["attempts"][-1]
    assert attempt["metadata"]["mode"] == "identity_baseline_rows"
    attestation = attempt["metadata"]["identity_attestation"]
    assert attestation["result"] == "recorded_rows"
    assert attestation["regime"] == "stored_rows"
    assert attestation["identity_probe_stage_removed"] is True
    assert attestation["baseline_manifest_sha256"] == a3_baseline.sha
    assert attempt["metadata"]["identity_gate_regime"] == "stored_rows"
    # §4.3's retained ledgers are the real run's; a probe artifact sealed as
    # derivation evidence would be evidence of a derivation that never happened
    persisted = sorted(p.name for p in (a3_baseline.out_dir / "corpora").iterdir())
    assert persisted == [f"r{drv.SACRIFICIAL_INDEX}_cell1.0x"]


def test_a3_no_raw_content_bytes_reaches_a_sealed_artifact(a3_baseline):
    """Canonical bytes are megabytes per corpus at registered scale and are
    popped in a ``finally`` on both the recorder's and the gate's path. Every
    sealed file is re-parsed here rather than grepped, so a nested occurrence
    cannot hide."""
    sealed = sorted(a3_baseline.out_dir.rglob("*.json"))
    assert {path.name for path in sealed} >= {
        drv.MANIFEST_FILE_NAME,
        drv.PARAMETER_FILE_NAME,
    }, "nothing was scanned — this test would pass on an empty out-dir"
    for path in sealed:
        blob = json.dumps(json.loads(path.read_text(encoding="utf-8")))
        assert "content_bytes" not in blob, path
    assert "content_bytes" not in json.dumps(a3_baseline.manifest)
    manifest_probe = a3_baseline.manifest["corpora"][0]
    assert set(manifest_probe) == {
        "position",
        *drv._PROBE_SLOT_FIELDS,
        "file",
        "sha256",
        "row_count",
        "content_sha256",
        "instrument_shas",
    }


@pytest.mark.timeout(600)
def test_a3_recording_into_an_existing_directory_refuses(tmp_path):
    """§4(c): a baseline is written ONCE. Overwriting one would destroy the
    artifact some prior launch was gated against."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    cfg, ov = _parallel_env(tmp_path, "rec", amendment_dir=directory)
    custody = tmp_path / "custody" / "baseline"
    custody.mkdir(parents=True)
    cfg = dataclasses.replace(cfg, record_identity_baseline=True, identity_baseline_dir=custody)

    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "already exists" in verdict["detail"]
    assert sorted(custody.iterdir()) == []


@pytest.mark.timeout(600)
def test_a3_recording_refuses_when_the_staging_sibling_already_exists(tmp_path):
    """A staging directory left by a SIGKILL'd recorder is not this driver's to
    delete — and silently reusing it would publish someone else's corpora."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    cfg, ov = _parallel_env(tmp_path, "rec", amendment_dir=directory)
    custody = tmp_path / "custody" / "baseline"
    staging = custody.with_name(custody.name + drv.IDENTITY_BASELINE_STAGING_SUFFIX)
    staging.mkdir(parents=True)
    cfg = dataclasses.replace(cfg, record_identity_baseline=True, identity_baseline_dir=custody)

    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "staging directory" in verdict["detail"]
    assert not custody.exists()


@pytest.mark.timeout(600)
def test_a3_recording_refuses_when_the_addendum_is_already_signed(tmp_path):
    """Ruling rule 11. An addendum names a manifest's sha256, so it cannot
    precede the manifest it names. Recording while an addendum sidecar exists
    would produce an artifact that signature does not authenticate — and the
    operator would have no way to see which of the two the gate then read."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True, addendum_sha="f" * 64)
    cfg, ov = _parallel_env(tmp_path, "rec", amendment_dir=directory)
    custody = tmp_path / "custody" / "baseline"
    cfg = dataclasses.replace(cfg, record_identity_baseline=True, identity_baseline_dir=custody)

    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:operator_signature"
    assert "addendum sidecar is ALREADY present and valid" in verdict["detail"]
    assert not custody.exists()


@pytest.mark.timeout(600)
def test_a3_recording_without_the_custody_flag_refuses(tmp_path):
    """§4(a): the custody location has no default. Six full corpora that must
    outlive the run are not something a driver may guess a home for."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    cfg, ov = _parallel_env(tmp_path, "rec", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, record_identity_baseline=True)

    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:operator_signature"
    assert "--identity-baseline-dir" in verdict["detail"]
    assert verdict["preconditions_run"] == ["parameter_identity", "operator_signature"]


def test_a3_the_mid_record_instrument_readers_are_UNCACHED(monkeypatch):
    """The §6 start/end equality check is meaningless unless the END read really
    re-hashes the files.

    ``_driver_sha`` and ``_a9_module_shas`` both memoize — deliberately: they
    describe the driver this PROCESS imported, and a process must not report two
    answers for one lifetime. Calling either twice therefore cannot witness a
    ``git pull`` landing under a 7.4 h recording (the 2026-09-05 19:11:57
    event). Pinned by POISONING the two caches: the cached readers must return
    the poison and the uncached ones must ignore it and go to disk. The driver
    file itself is never touched — an xdist sibling or a spawned pool worker
    could re-import it mid-test.
    """
    path = Path(drv.__file__).resolve()
    on_disk = hashlib.sha256(path.read_bytes()).hexdigest()
    assert drv._driver_sha_uncached() == on_disk
    assert drv._driver_sha() == on_disk
    assert drv._a9_module_shas_uncached() == drv._a9_module_shas()

    monkeypatch.setattr(drv, "_DRIVER_SHA", "0" * 64)
    monkeypatch.setattr(drv, "_A9_MODULE_SHAS", {"poisoned.py": "0" * 64})
    assert drv._driver_sha() == "0" * 64, "the cached reader stopped caching"
    assert drv._a9_module_shas() == {"poisoned.py": "0" * 64}
    assert drv._driver_sha_uncached() == on_disk, (
        "_driver_sha_uncached returned the cached value — a mid-record deploy "
        "would be invisible and half a baseline would seal under the wrong sha"
    )
    modules = drv._a9_module_shas_uncached()
    assert "poisoned.py" not in modules
    assert modules and all(len(sha) == 64 for sha in modules.values())


def test_a3_the_manifest_discloses_that_per_row_instrument_sha_cannot_witness_a_deploy(
    a3_baseline,
):
    """v2 §6. The per-row ``instrument_sha`` is the CACHED reader's value, so
    row-level uniformity is NOT evidence that no deploy landed mid-record — only
    the uncached start/end pair is. A reader of the artifact must not have to
    infer that, so the manifest says it."""
    note = a3_baseline.manifest["instrument_sha_provenance"]
    assert "CACHED" in note
    assert "cannot witness a mid-record deploy" in note
    assert "driver_sha256_start/end are uncached reads and can" in note


@pytest.mark.timeout(600)
def test_a3_a_driver_sha_that_moves_during_recording_refuses_to_seal(tmp_path, monkeypatch):
    """~7.4 h is long enough for a ``git pull`` to land under a running process;
    that happened on 2026-09-05 19:11:57. Half the corpora would then come from
    one instrument and half from another, and nothing downstream could tell
    which — so the recording is refused rather than sealed."""
    shas = iter(["a" * 64, "b" * 64])
    monkeypatch.setattr(drv, "_driver_sha_uncached", lambda: next(shas))
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    cfg, ov = _parallel_env(tmp_path, "rec", amendment_dir=directory)
    custody = tmp_path / "custody" / "baseline"
    cfg = dataclasses.replace(cfg, record_identity_baseline=True, identity_baseline_dir=custody)

    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    # the FIRST uncached read is compared against the rows' own stamp, so the
    # mid-record movement is caught before the end read is even taken
    assert "aaaaaaaaaaaaaaaa" in verdict["detail"]
    assert not custody.exists(), "a refused recording published a baseline"
    assert not custody.with_name(custody.name + drv.IDENTITY_BASELINE_STAGING_SUFFIX).exists()
    assert not (cfg.out_dir / drv.IDENTITY_PROBE_STAGE_DIR).exists(), (
        "the staging corpora survived a refusal — gigabytes nothing records and "
        "nothing reads, and the retry would then refuse on 'staging already exists'"
    )


@pytest.mark.timeout(600)
def test_a3_a_worker_parent_canonicalization_divergence_refuses_to_seal(tmp_path, monkeypatch):
    """The recorder re-loads every just-written snapshot through the strict
    loader and re-canonicalizes it in the PARENT, and refuses unless the bytes
    agree with what the generating worker computed.

    Deliberately a ``StructuralRefusal`` and not a bare ``assert``: ``-O`` strips
    asserts, and ``run``'s ``except Exception`` would seal an ``AssertionError``
    as ``internal_error`` — "the instrument broke" rather than "the instrument
    disagreed with itself", which is the finding.
    """
    real = drv.canonical_content_bytes
    calls = {"n": 0}

    def diverge(rows, *, where):
        data = real(rows, where=where)
        calls["n"] += 1
        # the parent's re-read is the SECOND canonicalization of position 0
        return data + b"{}\n" if calls["n"] == 2 else data

    monkeypatch.setattr(drv, "canonical_content_bytes", diverge)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    cfg, ov = _parallel_env(tmp_path, "rec", amendment_dir=directory)
    custody = tmp_path / "custody" / "baseline"
    cfg = dataclasses.replace(cfg, record_identity_baseline=True, identity_baseline_dir=custody)

    rc = drv.run(cfg, ov)
    assert rc == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:byte_identity", verdict["detail"]
    assert "the generating worker computed differs" in verdict["detail"]
    assert not custody.exists()


# ---------------- the launch gate: the passing path -----------------------


@pytest.mark.timeout(900)
def test_a3_a_faithfully_recorded_baseline_admits_a_parallel_launch(
    tmp_path, monkeypatch, capsys, a3_baseline, a3_custody
):
    """The gate's null test in the OTHER direction: an untouched baseline must
    let a W=2 run through, or every refusal below proves only that the gate
    refuses everything."""
    baseline = a3_custody()
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, a3_baseline.sha)

    rc, _verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc in (0, 2), "a passing gate must not refuse; 0/2 are the study's own verdict"
    attestation = metadata["identity_attestation"]
    assert attestation["result"] == "match"
    assert attestation["regime"] == "stored_rows"
    assert attestation["n_probe_corpora"] == 6
    assert attestation["baseline_manifest_sha256"] == a3_baseline.sha
    assert attestation["addendum_manifest_sha256"] == a3_baseline.sha
    assert attestation["stamp"]["blocking"] is False
    assert attestation["stamp"]["same_driver"] is True
    assert attestation["stamp"]["stored_instrument_sha_uniform"] is True
    assert len(attestation["probe"]) == 6
    assert metadata["identity_gate_regime"] == "stored_rows"
    assert metadata["amendment_3"] == drv.AMENDMENT_3_NAMES[0]
    assert metadata["amendment_3_state"]["addendum_signed"] is True
    assert metadata["worker_pids_observed"] >= 2
    assert "IDENTITY STAMP:" in capsys.readouterr().out
    # §4(e): the run-local verified copy is removed in a `finally`
    assert not (tmp_path / "w2" / drv.IDENTITY_VERIFIED_DIR).exists()


@pytest.mark.timeout(900)
def test_a3_relabelling_instrument_sha_on_every_stored_row_PASSES_and_the_stamp_reports_it(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """The defect Amendment 3 repairs, demonstrated.

    Attempt 4 refused on all six corpora because the deployed digest hashes
    ``instrument_sha`` — a stamp of the driver file's own bytes — so a deploy
    between recording and launch moved every digest with zero draws moved.
    Under Amendment 3 that same relabelling is invisible to the comparison and
    visible in the §5.2 stamp, which is registered NON-BLOCKING.
    """
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    for entry in manifest["corpora"]:
        _rewrite_corpus(baseline, entry["file"], _relabel_provenance)
    sha = _seal(baseline, _rebuild_manifest(baseline, manifest, a3_baseline.ov))
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    rc, _verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc in (0, 2)
    stamp = metadata["identity_attestation"]["stamp"]
    assert metadata["identity_attestation"]["result"] == "match"
    assert stamp["stored_instrument_shas"] == ["f" * 16]
    assert stamp["stored_instrument_sha_uniform"] is True
    assert stamp["blocking"] is False


def _relabel_provenance(rows: list[dict]) -> None:
    for row in rows:
        row["instrument_sha"] = "f" * 16
        # deliberately BACKWARDS in time: §5.3's wall-clock witness requires the
        # stored rows to be strictly older than the regenerated ones
        row["ts"] = "1999-01-01T00:00:00+00:00"


@pytest.mark.timeout(900)
def test_a3_a_different_driver_sha_in_the_manifest_is_reported_not_enforced(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """§5.2 is a FACT in the artifact, not a verdict. A driver that differs from
    the one that recorded is worth stating; it is not on its own evidence that a
    corpus moved, and the content comparison answers that question directly."""
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    manifest["driver_sha256_start"] = manifest["driver_sha256_end"] = "0" * 64
    sha = _seal(baseline, manifest)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    rc, _verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc in (0, 2)
    stamp = metadata["identity_attestation"]["stamp"]
    assert stamp["same_driver"] is False
    assert stamp["driver_sha256_baseline"] == "0" * 64
    assert stamp["driver_sha256_current"] == drv._driver_sha()
    assert stamp["blocking"] is False
    assert metadata["identity_attestation"]["result"] == "match"


@pytest.mark.timeout(900)
def test_a3_a_non_uniform_stored_instrument_sha_is_reported_not_enforced(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """The stamp's ``uniform=False`` branch. A baseline whose rows carry two
    driver stamps is worth SAYING — it is what a mid-record deploy looks like
    after the fact — but the recorder already refuses to seal one, so at launch
    time it is a report, not a second refusal."""
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))

    def relabel_one(rows: list[dict]) -> None:
        rows[0]["instrument_sha"] = "e" * 16
        for row in rows:
            row["ts"] = "1999-01-01T00:00:00+00:00"

    _rewrite_corpus(baseline, manifest["corpora"][0]["file"], relabel_one)
    sha = _seal(baseline, _rebuild_manifest(baseline, manifest, a3_baseline.ov))
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    rc, _verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc in (0, 2)
    stamp = metadata["identity_attestation"]["stamp"]
    assert stamp["stored_instrument_sha_uniform"] is False
    assert "e" * 16 in stamp["stored_instrument_shas"]
    assert len(stamp["stored_instrument_shas"]) == 2
    assert stamp["blocking"] is False


# ---------------- the 22-field mutation matrix ----------------------------


def _within_bucket(value: float) -> float:
    """Perturb a score WITHOUT leaving its ``fed_token`` margin bucket, so the
    strict loader still admits the row and the CONTENT comparison is what
    refuses. A cross-bucket move would be a loader refusal wearing a content
    refusal's clothes."""
    for candidate in (value + 1e-9, value - 1e-9, value + 1e-6, value - 1e-6):
        if candidate != value and margin_bucket(candidate) == margin_bucket(value):
            return candidate
    raise AssertionError(f"no within-bucket perturbation of {value!r}")


#: field -> (mutator, refusal class, a substring unique to the MECHANISM).
#:
#: Two classes, both fail-closed, and the split is a property of the frozen
#: instrument rather than a choice: `A7Corpus.load` re-derives the grid and
#: re-checks the row invariants, so eleven of the registered content fields
#: cannot be moved at all without the strict loader refusing FIRST — the
#: recorder could not even have sealed such a corpus (asserted per leg below).
#: The other eleven are invisible to the loader and are exactly what the
#: content comparison exists for.
#:
#: `precondition:byte_identity` alone would be no evidence: the loader, the
#: schema check, the file-sha verify, the row-count check, the canonicalization
#: binding and the compare all satisfy it. Every leg pins its own mechanism.
_A3_MUTATIONS: dict[str, tuple] = {
    # -- loader-visible: the strict A7 loader refuses before any comparison --
    "schema_version": (lambda v: v + 97, "loader", "line 1: row fails A7 conformance"),
    "stream": (lambda v: "not_a_stream", "loader", "line 1: row fails A7 conformance"),
    "round": (lambda v: v + 97, "loader", "rounds not contiguous from 0"),
    "pair": (lambda v: v + 1, "loader", "unit identity drift"),
    "arm": (lambda v: "F" if v == "A" else "A", "loader", "unit identity drift"),
    "collection_index": (lambda v: v + 1, "loader", "not the exact collection grid"),
    "block": (lambda v: v + 1, "loader", "not the exact collection grid"),
    "slot": (lambda v: v + 1, "loader", "not the exact collection grid"),
    "status": (lambda v: "not_a_terminal_status", "loader", "not A7-terminal"),
    "fed_token": (
        lambda v: TOKEN_RENDERINGS["m1"] if v != TOKEN_RENDERINGS["m1"] else TOKEN_RENDERINGS["m2"],
        "loader",
        "line 1: row fails A7 conformance",
    ),
    "world_block_id": (lambda v: "r99-u99-b99", "loader", "world identity drift"),
    # -- loader-invisible: the §5.1 content comparison is the ONLY thing that
    #    can catch these, which is precisely why they are registered content ---
    "params": (
        lambda v: {**v, "scale_mult": float(v["scale_mult"]) + 1.0},
        "compare",
        "field 'params'",
    ),
    "invalid_text": (lambda v: "TAMPERED", "compare", "field 'invalid_text'"),
    "fingerprint": (lambda v: "TAMPERED", "compare", "field 'fingerprint'"),
    "score_s_bits": (_within_bucket, "compare", "field 'score_s_bits'"),
    "leg_d_bits": (
        lambda v: {**v, sorted(v)[0]: float(v[sorted(v)[0]]) + 1.0},
        "compare",
        "field 'leg_d_bits'",
    ),
    "distance_nats": (lambda v: (v or 0.0) + 1.0, "compare", "field 'distance_nats'"),
    "donor_index": (lambda v: (v or 0) + 1, "compare", "field 'donor_index'"),
    "cell_permutation": (
        lambda v: list(reversed(v)) if isinstance(v, list) else [9, 9],
        "compare",
        "field 'cell_permutation'",
    ),
    "fed_history_hash": (lambda v: "TAMPERED", "compare", "field 'fed_history_hash'"),
    "payload_hash": (lambda v: "TAMPERED", "compare", "field 'payload_hash'"),
    "model_id": (lambda v: "some-other-model", "compare", "field 'model_id'"),
}


def _mutate_one_field(field: str, mutator) -> Callable[[list[dict]], None]:
    """Return a row-mutator that edits ONE row's ``field`` and asserts the value
    really moved.

    v2 §9.6: ``donor_index`` and ``cell_permutation`` are ``None`` off the
    ``a_null`` stream, ``payload_hash`` is ``None`` when ``params`` is, and
    ``invalid_text`` is ``None`` on every row of a clean corpus — so a leg that
    mutated ``None -> None`` would pass vacuously while testing nothing. The
    row is chosen for a non-``None`` value where one exists, and the pre/post
    inequality is asserted BEFORE the gate ever runs.
    """

    def mutate(rows: list[dict]) -> None:
        index = next((i for i, row in enumerate(rows) if row[field] is not None), 0)
        before = rows[index][field]
        after = mutator(before)
        assert json.dumps(before, sort_keys=True) != json.dumps(after, sort_keys=True), (
            f"the {field!r} leg mutated {before!r} to itself — a vacuous case"
        )
        rows[index][field] = after

    return mutate


@pytest.mark.timeout(900)
@pytest.mark.parametrize("field", sorted(_A3_MUTATIONS))
def test_a3_mutating_ONE_content_field_on_the_baseline_side_refuses_and_names_it(
    tmp_path, monkeypatch, a3_baseline, a3_custody, field
):
    """One registered content field moved on the stored side; the launch must
    refuse, and its detail must name the MECHANISM that caught it.

    Parametrized over the field set derived from a live row (see
    ``test_a3_CONTENT_FIELDS_is_exactly_the_collectors_row_keys_minus_two_provenance_names``),
    never over ``drv.CONTENT_FIELDS`` — that constant is the thing this matrix
    polices, and a matrix derived from it would silently shrink with it.
    """
    mutator, refusal_class, mechanism = _A3_MUTATIONS[field]
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    name = manifest["corpora"][0]["file"]
    _rewrite_corpus(baseline, name, _mutate_one_field(field, mutator))

    if refusal_class == "loader":
        # the production builder REFUSES to describe a corpus that no longer
        # loads — itself the finding: the recorder could never have sealed this
        with pytest.raises(drv.StructuralRefusal) as sealing:
            _rebuild_manifest(baseline, manifest, a3_baseline.ov)
        assert sealing.value.precondition == "byte_identity"
        sha = _seal(baseline, _rehash_custody(baseline, manifest))
    else:
        sha = _seal(baseline, _rebuild_manifest(baseline, manifest, a3_baseline.ov))

    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)
    rc, verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert mechanism in verdict["detail"], verdict["detail"]
    assert name in verdict["detail"]
    if refusal_class == "loader":
        assert "does not load through the strict A7 loader" in verdict["detail"]
        assert metadata["worker_pids_observed"] == 0, (
            "a corpus that will not parse was answered by generating six more"
        )
    else:
        assert "stored-row identity gate FAILED" in verdict["detail"]
        assert "row 0 " in verdict["detail"], "the refusal must name the row's grid key"


@pytest.mark.timeout(900)
def test_a3_the_same_content_mutation_on_BOTH_sides_PASSES(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """The matrix's control. A stored-side edit refuses because the two sides
    DISAGREE, not because the gate refuses any edited artifact — apply the same
    edit to the freshly generated side and the comparison passes."""
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    name = manifest["corpora"][0]["file"]
    _rewrite_corpus(baseline, name, _mutate_one_field("fed_history_hash", lambda v: "TAMPERED"))
    sha = _seal(baseline, _rebuild_manifest(baseline, manifest, a3_baseline.ov))

    _mutate_fresh(monkeypatch, cell=0.5, field="fed_history_hash", fn=lambda v: "TAMPERED")
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)
    rc, verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc in (0, 2), (verdict or {}).get("detail")
    assert metadata["identity_attestation"]["result"] == "match"


def _mutate_fresh(monkeypatch, *, cell: float, field: str, fn) -> None:
    """Edit the FRESHLY generated side of one serial-island position.

    v2 §9.5: this reaches positions 0-2 only. Those three really are the
    parent's own ``make_corpus`` (the serial island is generated in the calling
    process by construction), while positions 3-5 cross a real ``spawn``
    boundary with a by-name re-import, which no parent ``monkeypatch`` can
    follow. The pooled half's fresh direction is covered in-process by the
    ``_FakeExecutor`` seam instead; inventing a production env-var mutation hook
    to reach a real worker would be adding a defect surface to test with.
    """
    real = drv.make_corpus

    def wrapper(**kwargs):
        corpus = real(**kwargs)
        if kwargs["index"] == drv.DERIVATION_INDEX and kwargs["cell"] == cell:
            row = min(corpus.rows, key=drv._row_sort_key)
            row[field] = fn(row[field])
        return corpus

    monkeypatch.setattr(drv, "make_corpus", wrapper)


@pytest.mark.timeout(900)
@pytest.mark.parametrize("position,cell", [(0, 0.5), (1, 1.0), (2, 2.0)])
def test_a3_mutating_the_FRESH_side_of_a_serial_island_position_refuses(
    tmp_path, monkeypatch, a3_baseline, a3_custody, position, cell
):
    """The matrix's OTHER direction, at the three positions a parent
    monkeypatch can actually reach (see ``_mutate_fresh``'s docstring for the
    spawn boundary that bounds it).

    A gate that only ever compared the stored side against itself would pass
    every leg here, and every stored-side leg above.
    """
    baseline = a3_custody()
    _mutate_fresh(monkeypatch, cell=cell, field="fingerprint", fn=lambda v: "FRESHLY-TAMPERED")
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, a3_baseline.sha)

    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "stored-row identity gate FAILED" in verdict["detail"]
    assert "field 'fingerprint'" in verdict["detail"]
    assert "fresh='FRESHLY-TAMPERED'" in verdict["detail"]
    assert a3_baseline.manifest["corpora"][position]["file"] in verdict["detail"]


@pytest.mark.timeout(900)
def test_a3_every_one_of_the_six_positions_is_compared(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """Nothing above proves the gate compares more than the first position: a
    loop that broke after position 0, or that compared ``stored[0]`` against
    every fresh corpus, would pass every single-position test in this file.

    One artifact, six distinct mutations, one launch, and the refusal must name
    all six.
    """
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    for index, entry in enumerate(manifest["corpora"]):
        _rewrite_corpus(
            baseline,
            entry["file"],
            _mutate_one_field("fingerprint", lambda v, i=index: f"TAMPERED-{i}"),
        )
    sha = _seal(baseline, _rebuild_manifest(baseline, manifest, a3_baseline.ov))
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    for index, entry in enumerate(manifest["corpora"]):
        assert f"probe{index:02d}" in verdict["detail"], index
        assert entry["file"] in verdict["detail"], index
        assert f"TAMPERED-{index}" in verdict["detail"], index


# ---------------- artifact authentication, before anything is generated ---


@pytest.mark.timeout(900)
def test_a3_a_tampered_artifact_byte_refuses_BEFORE_any_regeneration(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """Order is verify → parse → generate. A tampered custody file is answered
    by a file read, never by six full corpus generations."""
    baseline = a3_custody()
    name = a3_baseline.manifest["corpora"][3]["file"]
    _unlock(baseline)
    data = bytearray((baseline / name).read_bytes())
    data[10] ^= 0x01
    (baseline / name).write_bytes(bytes(data))
    _seal(baseline, json.loads(json.dumps(a3_baseline.manifest)))
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, a3_baseline.sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "does not match the sha256" in verdict["detail"]
    assert name in verdict["detail"]
    assert metadata["worker_pids_observed"] == 0


@pytest.mark.timeout(900)
def test_a3_a_manifest_byte_tamper_that_parses_identically_still_refuses(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """The manifest is authenticated over its RAW FILE BYTES.

    An implementation that hashed ``json.dumps(parsed)`` instead would accept a
    trailing newline, a re-indent, or any other byte the parser happens to
    normalize away — and the addendum sidecar would then authenticate a file it
    does not name.
    """
    baseline = a3_custody()
    path = baseline / drv.IDENTITY_BASELINE_MANIFEST_NAME
    _unlock(baseline)
    raw = path.read_bytes()
    path.write_bytes(raw + b"\n")
    assert json.loads(path.read_bytes()) == json.loads(raw), "the tamper must parse identically"
    for child in baseline.iterdir():
        child.chmod(0o444)
    baseline.chmod(0o555)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, a3_baseline.sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "the signed addendum sidecar names" in verdict["detail"]
    assert verdict["preconditions_run"] == ["parameter_identity", "operator_signature"]
    assert metadata["worker_pids_observed"] == 0


#: Every manifest field the launch gate re-derives from THIS run, and a value
#: that disagrees with it. v2 §9.4: only one of these ~10 checks was covered by
#: the first plan, and a check nothing exercises is a check that can be deleted
#: by accident.
_A3_MANIFEST_DISAGREEMENTS = {
    "format": "some-other-format",
    "format_version": 99,
    "canonicalization_id": "a9-a3-content-v99",
    "content_fields": ["schema_version"],
    "provenance_fields": ["ts"],
    "param_sha": "deadbeef" * 8,
    "corpus_geometry": {"k_pairs": 9, "h_blocks": 9, "slots_per_block": 9, "n_rounds": 9},
    "geometry_sha256": "c0ffee" * 10 + "abcd",
    "expected_rows_per_corpus": 7,
    "recorded_at_workers": 8,
}


@pytest.mark.timeout(900)
@pytest.mark.parametrize("field", sorted(_A3_MANIFEST_DISAGREEMENTS))
def test_a3_a_manifest_field_that_disagrees_with_this_run_refuses(
    tmp_path, monkeypatch, a3_baseline, a3_custody, field
):
    """Stored rows are comparable only within one parameter set, one geometry,
    one canonicalization and one probe plan. The addendum is RE-SIGNED for the
    edited manifest each time, so the addendum check cannot be what fires and
    each leg really exercises its own field."""
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    manifest[field] = _A3_MANIFEST_DISAGREEMENTS[field]
    sha = _seal(baseline, manifest)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    if field == "recorded_at_workers":
        assert "recorded_at_workers=8" in verdict["detail"]
    else:
        assert f"{field} " in verdict["detail"], verdict["detail"]
        assert "does not describe this run" in verdict["detail"]
    assert metadata["worker_pids_observed"] == 0


@pytest.mark.timeout(900)
def test_a3_a_manifest_missing_a_required_field_refuses_naming_it(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """A partially-read manifest silently drops whichever check the absent field
    feeds — which is indistinguishable, from the artifact, from that check
    having passed."""
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    del manifest["frozen_surface_sha256"]
    sha = _seal(baseline, manifest)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "missing ['frozen_surface_sha256']" in verdict["detail"]


@pytest.mark.timeout(900)
def test_a3_a_truncated_corpora_list_refuses(tmp_path, monkeypatch, a3_baseline, a3_custody):
    """Five positions is not the registered probe plan, and a gate that simply
    compared what it was given would certify a launch on five sixths of the
    evidence."""
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    manifest["corpora"] = manifest["corpora"][:5]
    sha = _seal(baseline, manifest)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "len(corpora) 5 != 6" in verdict["detail"]


@pytest.mark.timeout(900)
def test_a3_a_manifest_row_count_that_disagrees_with_the_grid_refuses(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """The files are UNTOUCHED and the addendum is re-signed, so neither the
    loader nor the file-sha check nor the addendum check can fire — only the
    manifest's own row_count can. That is what makes this a test of that check
    rather than of ``precondition:byte_identity`` in general."""
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    manifest["corpora"][2]["row_count"] = manifest["expected_rows_per_corpus"] - 1
    sha = _seal(baseline, manifest)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert f"row_count={manifest['expected_rows_per_corpus'] - 1}" in verdict["detail"]
    assert "probe02" in verdict["detail"]


@pytest.mark.timeout(900)
def test_a3_a_content_sha256_that_disagrees_with_the_canonicalizer_refuses(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """The one check that binds THIS process's canonicalizer to the one that
    recorded, through the signed manifest.

    Without it, both sides of the comparison run through the CURRENT
    canonicalizer, so a projection edit that dropped a field would move both
    sides identically and the compare would pass on 21 fields while the manifest
    claimed 22. Costs one hash and forces a re-record on a canonicalization
    change — which is what registering ``canonicalization_id`` is for.
    """
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    manifest["corpora"][1]["content_sha256"] = "9" * 64
    sha = _seal(baseline, manifest)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "what moved is the CANONICALIZATION" in verdict["detail"]
    assert "probe01" in verdict["detail"]


@pytest.mark.timeout(900)
def test_a3_a_probe_slot_that_disagrees_with_the_plan_refuses(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """Slot identity is checked POSITIONALLY before anything is compared: a
    baseline recorded under a different probe plan is not positionally
    comparable with this run's, whatever its bytes say."""
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    for key in drv._PROBE_SLOT_FIELDS:
        manifest["corpora"][3][key], manifest["corpora"][4][key] = (
            manifest["corpora"][4][key],
            manifest["corpora"][3][key],
        )
    sha = _seal(baseline, manifest)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "probe slot family" in verdict["detail"]
    assert "'h1'" in verdict["detail"] and "'h0'" in verdict["detail"]


@pytest.mark.timeout(900)
def test_a3_swapped_probe_files_refuse_on_the_custody_sha(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    baseline = a3_custody()
    manifest = a3_baseline.manifest
    a, b = (baseline / manifest["corpora"][3]["file"], baseline / manifest["corpora"][4]["file"])
    _unlock(baseline)
    a_bytes, b_bytes = a.read_bytes(), b.read_bytes()
    a.write_bytes(b_bytes)
    b.write_bytes(a_bytes)
    _seal(baseline, json.loads(json.dumps(manifest)))
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, a3_baseline.sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "does not match the sha256" in verdict["detail"]


@pytest.mark.timeout(900)
@pytest.mark.parametrize(
    "case,mechanism",
    [
        ("duplicate", "not the exact collection grid"),
        ("truncate", "not the exact collection grid"),
        ("empty", "empty snapshot"),
    ],
)
def test_a3_a_stored_corpus_of_the_wrong_cardinality_refuses_at_the_loader(
    tmp_path, monkeypatch, a3_baseline, a3_custody, case, mechanism
):
    """The strict loader IS a gate layer — it is what makes a dropped,
    duplicated or foreign row a refusal rather than a shorter corpus. Never
    relax it, and never read the rows with a second hand-written parser."""
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    name = manifest["corpora"][2]["file"]

    def mutate(rows: list[dict]) -> None:
        if case == "duplicate":
            rows.append(dict(rows[0]))
        elif case == "truncate":
            rows.pop()
        else:
            rows.clear()

    _rewrite_corpus(baseline, name, mutate)
    with pytest.raises(drv.StructuralRefusal):
        _rebuild_manifest(baseline, manifest, a3_baseline.ov)
    sha = _seal(baseline, _rehash_custody(baseline, manifest))
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    rc, verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "does not load through the strict A7 loader" in verdict["detail"]
    assert mechanism in verdict["detail"]
    assert name in verdict["detail"]
    assert metadata["worker_pids_observed"] == 0


@pytest.mark.timeout(900)
def test_a3_a_writable_artifact_file_refuses(tmp_path, monkeypatch, a3_baseline, a3_custody):
    """§4(d). A sha proves what the bytes were when they were hashed; a file
    that can still be edited cannot certify what a launch was gated against."""
    baseline = a3_custody()
    name = a3_baseline.manifest["corpora"][0]["file"]
    baseline.chmod(0o755)
    (baseline / name).chmod(0o644)
    baseline.chmod(0o555)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, a3_baseline.sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "is WRITABLE" in verdict["detail"]
    assert name in verdict["detail"]


@pytest.mark.timeout(900)
def test_a3_a_corpora_entry_whose_file_is_a_path_refuses(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """Both consumers join ``file`` onto a directory — the custody path to hash
    it and the run-local verified directory to write it. A traversal there would
    aim a read or a write outside both, and would arrive at ``run``'s
    ``except Exception`` as ``internal_error``: "the instrument broke" rather
    than "this artifact is not one this driver can read"."""
    baseline = a3_custody()
    manifest = json.loads(json.dumps(a3_baseline.manifest))
    manifest["corpora"][0]["file"] = "../probe00.jsonl"
    sha = _seal(baseline, manifest)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, sha)

    _forbid_regeneration(monkeypatch)
    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "is not a bare filename" in verdict["detail"]


# ---------------- §5.3 anti-vacuity ---------------------------------------


@pytest.mark.timeout(900)
def test_a3_a_gate_that_reloads_the_stored_rows_fails_the_wall_clock_witness(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """The registered comparison is evidence only if the fresh side really was
    generated by this process, now.

    The obvious witness — "every fresh row's ``instrument_sha`` equals this
    driver's" — is TAUTOLOGICAL in the registered steady state: the stored rows
    carry that same sha after the re-record, so reloading them satisfies it, and
    for the three serial positions it is doubly vacuous. This test stages
    exactly that reload and requires the gate to catch it on ``ts`` instead.
    """
    baseline = a3_custody()
    stored = {
        entry["cell"]: baseline / entry["file"]
        for entry in a3_baseline.manifest["corpora"]
        if entry["serial_island"]
    }
    real = drv.make_corpus

    def reload_instead(**kwargs):
        path = stored.get(kwargs["cell"])
        if kwargs["index"] == drv.DERIVATION_INDEX and path is not None:
            return A7Corpus.load(
                str(path),
                k_pairs=kwargs["ov"].k_pairs,
                h_blocks=kwargs["ov"].h_blocks,
                slots_per_block=kwargs["ov"].slots_per_block,
                expected_rounds=kwargs["ov"].n_rounds,
            )
        return real(**kwargs)

    monkeypatch.setattr(drv, "make_corpus", reload_instead)
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, a3_baseline.sha)

    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "wall-clock witness" in verdict["detail"]
    assert "probe00" in verdict["detail"]


@pytest.mark.timeout(900)
def test_a3_the_process_witness_refuses_when_no_worker_returned_work(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """§5.3's second witness, and the one that makes the POOLED half mean
    something: the three pooled positions are the serial-vs-parallel half of
    §2.1's question, and if none of them crossed a process boundary the gate
    compared this process against itself and passed by construction."""
    baseline = a3_custody()
    real = drv.parallel_task_runner
    monkeypatch.setattr(
        drv,
        "parallel_task_runner",
        # a real pool that reports its pids into a set nobody reads: the exact
        # shape of a tally that stopped being wired up
        lambda ctx, workers, *, observed_pids=None: real(ctx, workers, observed_pids=set()),
    )
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, a3_baseline.sha)

    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "process witness" in verdict["detail"]


# ---------------- signature-state / flag coherence ------------------------


@pytest.mark.timeout(600)
def test_a3_a_launch_refuses_when_the_addendum_is_unsigned(tmp_path, monkeypatch, a3_custody):
    """The deliberate middle state: the sign-off sidecar licenses the RECORDER,
    not a launch. Refused in ``operator_signature``, before the sacrificial
    corpus."""
    baseline = a3_custody()
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)

    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:operator_signature"
    assert "addendum sidecar is absent" in verdict["detail"]
    assert verdict["preconditions_run"] == ["parameter_identity", "operator_signature"]
    assert not (tmp_path / "w2" / "corpora").exists()


@pytest.mark.timeout(600)
def test_a3_an_addendum_naming_a_different_manifest_sha_refuses(tmp_path, monkeypatch, a3_custody):
    """The addendum is the operator's authentication of WHICH recording gates
    this launch. A directory that does not match it is not that recording."""
    baseline = a3_custody()
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, "a" * 64)

    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:byte_identity"
    assert "the signed addendum sidecar names " + "a" * 64 in verdict["detail"]
    assert verdict["preconditions_run"] == ["parameter_identity", "operator_signature"]


@pytest.mark.timeout(600)
def test_a3_an_addendum_without_a_sign_off_does_not_license_a_launch(
    tmp_path, monkeypatch, a3_custody
):
    """Ruling rule 9, end to end rather than at the resolver.

    An addendum sidecar beside NO sign-off sidecar must refuse the launch. The
    quiet reading — "addendum signed, amendment not in force" — would be inert
    only until the sign-off arrived, at which point a pre-existing addendum would
    silently become live and the run would proceed on a baseline no operator ever
    signed off.

    The refusal arrives at resolution, so it names the actual defect rather than
    the derived one (``--identity-baseline-dir`` unlicensed). Both are
    `operator_signature` refusals at the same precondition.
    """
    baseline = a3_custody()
    directory = _plant(tmp_path, a3=_A3_DOC, addendum_sha="a" * 64)

    rc, verdict, metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)

    assert rc == 1
    assert verdict["deciding_quantity"] == "precondition:operator_signature"
    assert "NO sign-off sidecar" in verdict["detail"], verdict["detail"]
    assert verdict["preconditions_run"] == ["parameter_identity", "operator_signature"]
    assert metadata["identity_gate_regime"] == "digest"
    assert metadata["amendment_3"] is None


@pytest.mark.timeout(600)
def test_a3_signed_without_amendment_1_refuses(tmp_path):
    """Amendment 3 amends an Amendment 1 provision — it replaces the subject of
    a comparison that only exists under Amendment 1 — so it has no meaning in
    the pre-amendment regime and the driver will not invent one."""
    directory = _plant(tmp_path, a1=_AMENDMENT_UNSIGNED, a3=_A3_DOC, signoff=True)
    cfg, ov = _parallel_env(tmp_path, "w1", amendment_dir=directory)

    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:operator_signature"
    assert "Amendment 1 is not in force" in verdict["detail"]
    assert verdict["preconditions_run"] == ["parameter_identity", "operator_signature"]
    assert not (cfg.out_dir / "corpora").exists()


@pytest.mark.timeout(600)
def test_a3_unsigned_refuses_the_custody_flag_as_unlicensed(tmp_path, a3_custody):
    """An unsigned tree does not acquire a new comparison subject for the §2.1
    gate — nor a new operator flag."""
    baseline = a3_custody()
    directory = _plant(tmp_path, a3=_A3_DOC)
    cfg, ov = _parallel_env(tmp_path, "w1", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, identity_baseline_dir=baseline)

    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:operator_signature"
    assert "is not in force" in verdict["detail"]


@pytest.mark.timeout(600)
def test_a3_in_force_refuses_the_digest_baseline_flag(tmp_path, monkeypatch, a3_custody):
    """Exactly one subject is in force. Passing the digest file under Amendment 3
    leaves it to the signature state which flag was ignored."""
    baseline = a3_custody()
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    _sign_addendum(directory, "a" * 64)
    _pin_concurrency(monkeypatch, 4)
    cfg, ov = _parallel_env(tmp_path, "w2", amendment_dir=directory)
    cfg = dataclasses.replace(
        cfg,
        workers=2,
        identity_baseline_dir=baseline,
        identity_baseline=tmp_path / "digest.json",
    )

    assert drv.run(cfg, ov) == 1
    verdict = json.loads((cfg.out_dir / "verdict.json").read_text())
    assert verdict["deciding_quantity"] == "precondition:operator_signature"
    assert "--identity-baseline-dir" in verdict["detail"]


@pytest.mark.timeout(900)
def test_a3_feasibility_only_at_W16_needs_no_stored_baseline(tmp_path, monkeypatch):
    """``--feasibility-only`` never opens a pool and never reaches the gate, so
    demanding a 7.4 h stored-row baseline before a 74-minute go/no-go probe
    would invert the point of having a probe — and would silently remove the
    ability to price a W=16 projection, which Amendment 1 registers.

    Two legs, because W=16 is not provisionable at miniature scale (the plan has
    only 12 poolable corpora there, and a W the plan cannot provision is its own
    refusal). The second leg is the registered scale at the real W=16, which is
    the projection Amendment 1 registers and the one an operator actually prices.
    """
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)

    _pin_concurrency(monkeypatch, 8)
    cfg, ov = _parallel_env(tmp_path, "feas", amendment_dir=directory)
    cfg = dataclasses.replace(cfg, workers=8, feasibility_only=True)
    assert drv.run(cfg, ov) == drv.FEASIBILITY_ONLY_EXIT == 3
    metadata = json.loads((cfg.out_dir / drv.MANIFEST_FILE_NAME).read_text())["attempts"][-1][
        "metadata"
    ]
    assert metadata["mode"] == "feasibility_only"
    assert metadata["identity_gate_regime"] == "stored_rows"
    assert metadata["workers"] == 8
    assert metadata["feasibility"]["identity_probe_corpora"] == 6

    _pin_concurrency(monkeypatch, 16)
    big_cfg, big_ov = _registered_scale_env(tmp_path, "feas16", directory)
    big_cfg = dataclasses.replace(big_cfg, workers=16, feasibility_only=True)
    assert drv.run(big_cfg, big_ov) == drv.FEASIBILITY_ONLY_EXIT, (
        "the W=16 projection was pre-empted by an Amendment 3 baseline demand"
    )
    assert not (big_cfg.out_dir / "verdict.json").exists()
    big = json.loads((big_cfg.out_dir / drv.MANIFEST_FILE_NAME).read_text())["attempts"][-1][
        "metadata"
    ]
    assert big["workers"] == 16
    assert big["identity_gate_regime"] == "stored_rows"
    # the probe still PRICES the gate it did not run — Amendment 3 changed the
    # gate's SUBJECT, not its six-corpus cost
    assert big["feasibility"]["identity_probe_corpora"] == 6


def test_a3_the_three_new_flag_combinations_refuse_to_launch(capsys):
    """Each has a coherent-looking reading in which one flag is simply ignored.
    Every leg pins a substring unique to ITS combination, so a single catch-all
    error message could not satisfy all three."""
    common = ["--out-dir", "/tmp/a3-out", "--geometry", "/tmp/a3-geom.npz"]
    cases = [
        (
            [*common, "--identity-baseline-dir", "/tmp/a3", "--feasibility-only", "--workers", "4"],
            "never read under --feasibility-only",
        ),
        (
            [
                *common,
                "--identity-baseline-dir",
                "/tmp/a3",
                "--identity-baseline",
                "/tmp/b.json",
                # W>1 so the Amendment 1 "ignored at W=1" error cannot be what
                # fires — this leg must exercise the two-subjects rule itself
                "--workers",
                "4",
            ],
            "two DIFFERENT subjects",
        ),
        (
            [*common, "--identity-baseline-dir", "/tmp/a3", "--workers", "1"],
            "it would be silently ignored",
        ),
    ]
    for argv, mechanism in cases:
        with pytest.raises(SystemExit) as exc:
            drv.main(argv)
        assert exc.value.code == 1, argv
        err = capsys.readouterr().err
        assert "REFUSING TO LAUNCH" in err
        assert mechanism in err, argv

    # and the two coherent combinations still parse
    ap = drv.build_parser()
    assert ap.parse_args(["--identity-baseline-dir", "/tmp/a3", "--workers", "4"]).workers == 4
    assert ap.parse_args(
        ["--identity-baseline-dir", "/tmp/a3", "--record-identity-baseline"]
    ).record_identity_baseline


@pytest.mark.timeout(600)
def test_a3_a_custody_dir_inside_out_dir_refuses_and_CREATES_NOTHING(tmp_path):
    """§4(b), the writing half. Under ``out_dir`` the baseline would be
    published into a tree the run rewrites and removes."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    cfg, ov = _parallel_env(tmp_path, "rec", amendment_dir=directory)
    cfg = dataclasses.replace(
        cfg, record_identity_baseline=True, identity_baseline_dir=cfg.out_dir / "inside"
    )
    before = _tree_bytes(tmp_path)

    assert drv.run(cfg, ov) == 1
    assert not cfg.out_dir.exists(), "path isolation must write nothing at all"
    assert _tree_bytes(tmp_path) == before


@pytest.mark.timeout(600)
def test_a3_an_out_dir_inside_the_custody_dir_refuses(tmp_path):
    """And the other direction: a run's mutable artifacts inside a directory the
    recorder seals 0o555 and the gate refuses write bits on."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    cfg, ov = _parallel_env(tmp_path, "custody/inner/out", amendment_dir=directory)
    cfg = dataclasses.replace(
        cfg, record_identity_baseline=True, identity_baseline_dir=tmp_path / "custody"
    )

    assert drv.run(cfg, ov) == 1
    assert not cfg.out_dir.exists()


@pytest.mark.timeout(600)
def test_a3_a_custody_dir_under_the_sealed_root_refuses_and_CREATES_NOTHING(tmp_path):
    """§4.4's writing half for the FOURTH operator-supplied path: the recorder
    does ``mkdir(parents=True)``, so one pointed under the sealed root would
    CREATE ``data/research/rsi_run4_a7`` and every later launch would then
    refuse at ``sealed_corpus_isolation`` — one bad flag bricking the study."""
    sealed_root = tmp_path / "fleet"
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    cfg, ov = _parallel_env(
        tmp_path, "rec", amendment_dir=directory, sealed_corpus_root=sealed_root
    )
    cfg = dataclasses.replace(
        cfg,
        record_identity_baseline=True,
        identity_baseline_dir=sealed_root / drv.SEALED_CORPUS_REL / "baseline",
    )
    before = _tree_bytes(tmp_path)

    assert drv.run(cfg, ov) == 1
    assert not (sealed_root / drv.SEALED_CORPUS_REL).exists(), "the sealed root was created"
    assert not cfg.out_dir.exists()
    assert _tree_bytes(tmp_path) == before


# ---------------- the F29 invariant: unsigned changes NOTHING -------------


@pytest.mark.timeout(900)
def test_a3_unsigned_leaves_the_DIGEST_gate_exactly_as_deployed(tmp_path, monkeypatch):
    """**The invariant the whole amendment is subordinate to.** With Amendment 3
    absent or unsigned, the driver takes the digest path of commit 2690f293e.

    Both absent and present-but-unsigned are run here, because they are
    different code paths through ``_apply_amendment_3`` and only one of them was
    the failure F29 blocked a previous attempt for.
    """
    for label, a3 in (("absent", None), ("present, no sidecar", _A3_DOC)):
        box = tmp_path / label
        box.mkdir()
        directory = _plant(box, a3=a3)
        base_cfg, base_ov = _parallel_env(box, "base", amendment_dir=directory)
        assert (
            drv.run(dataclasses.replace(base_cfg, record_identity_baseline=True), base_ov) == 4
        ), label
        # the pre-Amendment-3 artifact, in the pre-Amendment-3 place
        baseline = base_cfg.out_dir / drv.IDENTITY_BASELINE_FILE_NAME
        payload = json.loads(baseline.read_text())
        assert payload["recorded_at_workers"] == 1
        assert len(payload["probe"]) == 6
        assert all(len(row["digest"]) == 64 for row in payload["probe"])
        assert not (box / "custody").exists()
        record = json.loads((base_cfg.out_dir / drv.MANIFEST_FILE_NAME).read_text())["attempts"][-1]
        assert record["metadata"]["mode"] == "identity_baseline", label
        assert record["metadata"]["identity_gate_regime"] == "digest", label
        assert record["metadata"]["amendment_3"] is None, label
        assert record["metadata"]["identity_attestation"]["result"] == "recorded", label

        _pin_concurrency(monkeypatch, 4)
        cfg, ov = _parallel_env(box, "w2", amendment_dir=directory)
        cfg = dataclasses.replace(cfg, workers=2, identity_baseline=baseline)
        rc = drv.run(cfg, ov)
        assert rc in (0, 2), label
        metadata = json.loads((cfg.out_dir / drv.MANIFEST_FILE_NAME).read_text())["attempts"][-1][
            "metadata"
        ]
        assert metadata["identity_gate_regime"] == "digest", label
        assert metadata["identity_attestation"]["result"] == "match", label
        assert "regime" not in metadata["identity_attestation"], label
        assert metadata["amendment_3_state"]["addendum_signed"] is False, label


# ==========================================================================
# The A1/A2 LEGACY prose path — still live, and now its only tests
# ==========================================================================
#
# Amendment 3 moved its signature to a detached sidecar, but `_sole_heading`,
# `_heading_occurrences`, `_STATUS_LINE_RE` and `_surface_signed` did not go
# away: Amendments 1 and 2 are already merged and signed under the prose
# convention, and their resolution must not change. So the hardening those four
# rounds bought is still load-bearing code, and it is exercised HERE, against
# Amendment 1, rather than lost with the Amendment 3 tests that used to be its
# only coverage.

_A1_S5 = "## §5 Sign-off surface"
_A1_BT = "`" * 3


def _a1_resolve(tmp_path: Path, body: str):
    directory = _write_amendment(tmp_path, f"# A9 Amendment 1\n\n{body}")
    return drv.resolve_amendment_1(
        dataclasses.replace(drv._TestOverrides(), amendment_dir=directory)
    )


_A1_FALSE_SIGN_ATTEMPTS = {
    "a fenced quotation of the sign-off heading at column zero": (
        f"{_A1_S5}\n{_A1_BT}\nSTATUS: DRAFT — unsigned\n{_A1_BT}\n\n"
        f"## §6 Notes\n{_A1_BT}\n{_A1_S5}\nSTATUS: MARKER_HERE\n{_A1_BT}\n"
    ),
    "an indented quotation of the whole surface": (
        f"{_A1_S5}\n\nAn example of a signed surface:\n\n"
        f"    {_A1_S5}\n    STATUS: MARKER_HERE\n\nSTATUS: DRAFT — unsigned\n"
    ),
    "a blockquoted quotation of the whole surface": (
        f"{_A1_S5}\n\n> {_A1_S5}\n> STATUS: MARKER_HERE\n\nSTATUS: DRAFT — unsigned\n"
    ),
    "a second column-zero STATUS line carrying the marker": (
        f"{_A1_S5}\n\nSTATUS: DRAFT — unsigned\n\nSTATUS: MARKER_HERE\n"
    ),
    "the marker in prose on the surface but not on its STATUS line": (
        f'{_A1_S5}\n\nThe operator will write "MARKER_HERE" here when they sign.\n\n'
        f"STATUS: DRAFT — unsigned\n"
    ),
    "the marker in a later section the slice runs through": (
        f"{_A1_S5}\n\nSTATUS: DRAFT — unsigned\n\n"
        f"## §6 What signing looks like\n\nMARKER_HERE, is what it will say.\n"
    ),
}


@pytest.mark.parametrize("label", sorted(_A1_FALSE_SIGN_ATTEMPTS))
def test_amendment_1_no_quotation_of_its_own_surface_can_false_sign(tmp_path, label):
    """The four rounds of hardening, on the path that still uses them.

    F37's root cause was ``MARKER in text[anchor:]`` — a substring search over a
    slice, so any occurrence anywhere signed it: in prose, in a fenced example,
    in a blockquoted illustration, or in a later section the slice reached. F36's
    was the heading scanner underneath it.

    This asserts the SECURITY PROPERTY rather than a mechanism, because asserting
    one specific mechanism is what made three successive fixes look correct while
    the next attack walked through: an unsigned document must never resolve
    SIGNED. Either outcome is acceptable — a refusal (a second column-zero
    heading or STATUS line is a malformed document) or a quiet unsigned (an
    indented or blockquoted quotation was never a heading at all).
    """
    body = _A1_FALSE_SIGN_ATTEMPTS[label].replace("MARKER_HERE", drv.AMENDMENT_1_SIGNATURE_MARKER)
    assert drv.AMENDMENT_1_SIGNATURE_MARKER in body, "fixture lost its marker"

    try:
        state = _a1_resolve(tmp_path, body)
    except drv.StructuralRefusal as exc:
        assert exc.precondition == "operator_signature", label
        return
    assert state.in_force is False, f"{label}: an unsigned §5 resolved as SIGNED"


def test_amendment_1_the_legacy_rules_still_admit_the_ORDINARY_documents(tmp_path):
    """The null test for the rules above: they must refuse malformed documents
    WITHOUT refusing well-formed ones, or they are just a brick.

    Without this leg every assertion in the parametrization above is satisfiable
    by a resolver that refuses everything.
    """
    signed = _a1_resolve(tmp_path / "signed", _AMENDMENT_SIGNED)
    assert signed.in_force is True
    assert signed.detail == "operator-signed"

    unsigned = _a1_resolve(tmp_path / "unsigned", _AMENDMENT_UNSIGNED)
    assert unsigned.in_force is False
    assert "UNSIGNED" in unsigned.detail

    no_surface = _a1_resolve(tmp_path / "bare", "## §2 What changes\n\nNothing.\n")
    assert no_surface.in_force is False
    assert "sign-off heading" in no_surface.detail


def _a3_write_raw_signoff(directory: Path, text: str) -> None:
    path = _a3_sidecar_path(directory, "signoff")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_a3_a_duplicated_sidecar_key_refuses_rather_than_taking_the_last(tmp_path):
    """F38, and a forged signature that reproduced end-to-end before this fix.

    `json.loads` silently keeps the LAST of any duplicated key. So a sidecar
    whose visible text reads `"operator_word": "TEMPLATE ONLY — NOT A SIGNATURE"`
    with every question PENDING, and which repeats those keys further down with
    CONFIRMED, resolved IN FORCE. It is the six Markdown rounds' defect in a new
    costume: THE FILE READS ONE WAY TO A PERSON AND ANOTHER TO THE MACHINE, in a
    scheme whose entire integrity rests on a human reading the sidecar before
    merging it.

    The realistic path is not an attacker. It is completing a template by
    APPENDING the real values instead of replacing the placeholders.
    """
    directory = _plant(tmp_path, a3=_A3_DOC)
    sha = _a3_doc_sha(directory)
    pending = json.dumps(dict.fromkeys(_A3_QUESTION_IDS, "PENDING"))
    confirmed = json.dumps(dict.fromkeys(_A3_QUESTION_IDS, "CONFIRMED"))
    forged = (
        "{\n"
        '  "format": "a9-preregistration-signature",\n'
        '  "format_version": 1,\n'
        '  "surface": "signoff",\n'
        f'  "amendment": "{drv.AMENDMENT_3_NAMES[0]}",\n'
        f'  "amendment_sha256": "{sha}",\n'
        f'  "questions": {pending},\n'
        '  "operator_word": "TEMPLATE ONLY — NOT A SIGNATURE",\n'
        '  "signed_by": "(unsigned template)",\n'
        '  "signed_at": "(unsigned)",\n'
        f'  "questions": {confirmed},\n'
        '  "operator_word": "go",\n'
        '  "signed_by": "dro (operator)"\n'
        "}\n"
    )
    _a3_write_raw_signoff(directory, forged)

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    detail = str(exc.value)
    assert "more than once" in detail, detail
    assert "questions" in detail or "operator_word" in detail, detail


def test_a3_a_duplicated_key_NESTED_in_questions_also_refuses(tmp_path):
    """The hook must reject duplicates at EVERY nesting level, not just the top.
    A repeated question id inside `questions` is the same read-two-ways defect
    one level down, and it decides whether a question was answered."""
    directory = _plant(tmp_path, a3=_A3_DOC)
    sha = _a3_doc_sha(directory)
    forged = (
        "{\n"
        '  "format": "a9-preregistration-signature",\n'
        '  "format_version": 1,\n'
        '  "surface": "signoff",\n'
        f'  "amendment": "{drv.AMENDMENT_3_NAMES[0]}",\n'
        f'  "amendment_sha256": "{sha}",\n'
        '  "questions": {'
        + ", ".join(f'"{q}": "CONFIRMED"' for q in _A3_QUESTION_IDS)
        + ', "A9-A3-Q1": "PENDING", "A9-A3-Q1": "CONFIRMED"},\n'
        '  "operator_word": "go",\n'
        '  "signed_by": "dro (operator)",\n'
        '  "signed_at": "2026-09-08"\n'
        "}\n"
    )
    _a3_write_raw_signoff(directory, forged)

    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    assert "A9-A3-Q1" in str(exc.value)


def test_a3_the_duplicate_key_guard_does_not_reject_an_ordinary_sidecar(tmp_path):
    """The null test for the guard above: a rule that refuses everything is not a
    guard, it is a brick. A well-formed sidecar — whose `questions` map legitimately
    repeats the same VALUE nine times under nine distinct keys — still resolves."""
    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True)
    state = _resolve_a3(directory, tmp_path)
    assert state.in_force is True and state.doc.signed is True


@pytest.mark.parametrize(
    "label,word",
    [
        ("zero-width space", "​"),
        ("zero-width non-joiner", "‌"),
        ("word joiner", "⁠"),
        ("BOM as a character", "﻿"),
        ("soft hyphen", "­"),
        ("mixed invisibles", "​⁠﻿"),
    ],
)
def test_a3_an_invisible_operator_word_refuses(tmp_path, label, word):
    """F39. The check was `value.strip()` — emptiness in CODE POINTS. A space and
    a bare newline refused, but a ZERO-WIDTH SPACE passed, so a sidecar could
    satisfy "the operator's own word is the signature" while displaying nothing
    at all beside the field. The arc's recurring defect once more: the file reads
    one way to a person and another to the machine."""
    directory = _plant(tmp_path, a3=_A3_DOC)
    _sign_a3(directory, operator_word=word)
    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    assert "VISIBLE" in str(exc.value), str(exc.value)


def test_a3_a_visible_operator_word_still_signs(tmp_path):
    """The null test: a rule that refuses every word is not a guard. Ordinary
    words — including ones padded with invisibles — still sign."""
    directory = _plant(tmp_path, a3=_A3_DOC)
    _sign_a3(directory, operator_word="​go​")
    assert _resolve_a3(directory, tmp_path).in_force is True


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_a3_a_non_json_constant_in_a_sidecar_refuses(tmp_path, literal):
    """F39. Python's json accepts NaN/Infinity; JSON does not. A sidecar this
    driver reads and a conforming validator rejects is a file that reads two
    ways — the same property the duplicate-key rule defends, one layer down."""
    directory = _plant(tmp_path, a3=_A3_DOC)
    payload = _a3_payload(directory, "signoff")
    text = json.dumps(payload).replace(f'"{payload["signed_at"]}"', literal, 1)
    assert literal in text, "fixture failed to inject the literal"
    path = _a3_sidecar_path(directory, "signoff")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    with pytest.raises(drv.StructuralRefusal) as exc:
        _resolve_a3(directory, tmp_path)
    assert exc.value.precondition == "operator_signature"
    assert "not parseable JSON" in str(exc.value) or "not JSON" in str(exc.value)


def test_a3_the_visible_word_rule_is_a_unicode_category_not_a_list():
    """F40 named a mutation no test caught: the F39 fix ENUMERATED about fifteen
    invisible code points and the tests pinned six, so shrinking the set to those
    six survived — and every future invisible code point would have had to be
    remembered by hand.

    The rule now asks Unicode instead of listing, and this pins the RULE rather
    than its members: every category that renders nothing is refused, including
    code points the retired list omitted entirely (U+00A0 NBSP was missing from
    it). A denylist regression fails here without anyone having to think of the
    right character first.
    """
    invisible = [
        "\u200b",  # Cf — zero-width space
        "\u2060",  # Cf — word joiner
        "\ufeff",  # Cf — BOM as a character
        "\u202e",  # Cf — right-to-left override
        "\u2066",  # Cf — first strong isolate
        "\u180e",  # Cf — Mongolian vowel separator
        "\u00ad",  # Cf — soft hyphen
        "\u00a0",  # Zs — NBSP, ABSENT from the retired enumerated set
        "\u2028",  # Zl — line separator
        "\u2029",  # Zp — paragraph separator
        "\u0001",  # Cc — control
    ]
    for char in invisible:
        assert not drv._has_visible_text(char), repr(char)
        assert unicodedata.category(char) in drv._INVISIBLE_CATEGORIES, repr(char)

    # the null side: a rule that refuses every word is not a guard
    for visible in ("go", "\u5b57", "\u200bgo\u200b", "  ok  ", "\u00e9"):
        assert drv._has_visible_text(visible), repr(visible)


def test_a3_a_duplicated_key_in_the_BASELINE_MANIFEST_refuses(
    tmp_path, monkeypatch, a3_baseline, a3_custody
):
    """F40. The sidecar parser refused duplicate keys; the baseline MANIFEST
    parser did not — and the operator reads that manifest before signing its
    sha256 into the addendum. A manifest that reads one way to a person and
    another to the driver defeats that review exactly as a duplicated sidecar key
    would, one artifact over. Same guard, same reason."""
    baseline = a3_custody()
    manifest_path = baseline / drv.IDENTITY_BASELINE_MANIFEST_NAME
    text = manifest_path.read_text(encoding="utf-8")
    doubled = text.rstrip().rstrip("}").rstrip().rstrip(",")
    doubled += ', "recorded_at_workers": 1, "recorded_at_workers": 8}'
    _unlock(baseline)
    manifest_path.write_text(doubled, encoding="utf-8")
    sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    for path in baseline.iterdir():
        path.chmod(0o444)
    baseline.chmod(0o555)

    directory = _plant(tmp_path, a3=_A3_DOC, signoff=True, addendum_sha=sha)
    rc, verdict, _metadata = _launch_w2(tmp_path, directory, baseline, monkeypatch)
    assert rc == 1
    assert "more than once" in verdict["detail"], verdict["detail"]
