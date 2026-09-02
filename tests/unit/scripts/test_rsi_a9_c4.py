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

import dataclasses
import importlib.util
import json
import math
import random
import sys
from pathlib import Path

import numpy as np
import pytest

from sibyl.monitoring.exit_contract import lint_launch_text
from sibyl.research.rsi_experiment.a7_collector import (
    A7_CORPUS_SCHEMA_VERSION,
    world_block_id,
)
from sibyl.research.rsi_experiment.a7_constants import TOKEN_RENDERINGS
from sibyl.research.rsi_experiment.a7_corpus import A7Corpus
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
    rec = drv.feasibility_record(probe_seconds=10.0, n_corpora=3202)
    assert rec["probe_seconds"] == 10.0
    assert rec["n_corpora_worst_case"] == 3202
    assert rec["projected_hours"] == pytest.approx(32020 / 3600.0)
    assert rec["ceiling_hours"] == 24.0


def test_feasibility_refuses_above_the_24h_ceiling():
    with pytest.raises(drv.StructuralRefusal, match="feasibility"):
        drv.feasibility_record(probe_seconds=30.0, n_corpora=3202)


# ---------------- §7.5 parameter set --------------------------------------


def test_parameter_set_excludes_the_binding_cell_and_is_byte_stable():
    from sibyl.research.rsi_experiment.a9_artifacts import parameter_set_sha

    ps = drv.parameter_set(drv._TestOverrides())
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

    out = drv.collect_h0_family(range(1, 4), binding_cell=2.0, tau=0.5, make=make)
    assert asked == [(1, 2.0), (1, 1.0), (2, 2.0), (2, 1.0), (3, 2.0), (3, 1.0)]
    assert out["n_binding"] == 3
    assert out["n_one_x"] == 3


def test_h0_family_skips_the_re_dose_when_the_binding_cell_is_1x():
    corpus = _one_ineligible_corpus()
    asked: list[tuple[int, float]] = []

    def make(r, *, cell, drift):
        asked.append((r, cell))
        return corpus

    out = drv.collect_h0_family(range(1, 4), binding_cell=1.0, tau=0.5, make=make)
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
        drv.collect_h0_family(range(1, 4), binding_cell=2.0, tau=0.5, make=make)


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
    assert rc == 0
    assert made == [drv.SACRIFICIAL_INDEX]
    assert not (cfg.out_dir / "c4_derivation.json").exists()
    manifest = json.loads((cfg.out_dir / "manifest.json").read_text())
    assert manifest["attempts"][-1]["metadata"]["mode"] == "feasibility_only"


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
