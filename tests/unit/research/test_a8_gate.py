"""A8 re-gate instrument — G1/G2/G3.

Pre-registration: ``docs/preregistration/2026-08-27-a8-regate-preregistration.md``.

These tests pin the two properties the A7 split-half lacked, which is why
that gate false-failed 37% of the time on a clean corpus:

1. the cluster is the resampling unit (whole worlds, never rows), and
2. G1 is an EQUIVALENCE test — a wide CI FAILS, it does not pass by
   default the way a significance test would.
"""

from __future__ import annotations

import pytest

from sibyl.research.rsi_experiment import a8_constants as consts
from sibyl.research.rsi_experiment.a8_gate import (
    PowerFloorError,
    check_g1,
    check_g2,
    check_g3,
    equivalence_pass_probability,
    paired_world_differential,
    registered_se,
    verify_registered_power,
    world_bootstrap_ci,
)

PERM = tuple(range(20))

#: an explicit, self-contained parameter set for exercising the MACHINERY.
#: The registered inputs deliberately refuse to yield a margin (see
#: ``test_registered_inputs_refuse_*``), so the tests cannot borrow them —
#: which is the point: the instrument must not be constructible by accident.
A8_CONSTANTS = {
    "delta_g1": 0.065,
    "delta_min": 0.065,
    "delta_max": 0.070,
    "reference_se": consts.REFERENCE_SE,
    "reference_b": 192,
    "b_worlds": 192,
    "expected_se": 0.0,
    "min_pass_probability": 0.85,
    "bias_budget": consts.BIAS_BUDGET,
    "transmission_point": consts.TRANSMISSION_POINT,
    "g2_band": 0.020,
    "block_slots": 20,
    "streams": ("f", "a_own", "a_null"),
}


def _row(world, stream, status, *, rnd=0, ci=0, **kw):
    d = {
        "world_block_id": world,
        "stream": stream,
        "status": status,
        "round": rnd,
        "collection_index": ci,
        "fed_history_hash": kw.get("fed_history_hash", f"h-{world}-{stream}"),
        "donor_index": kw.get("donor_index", 0),
        "model_id": kw.get("model_id", "m1"),
        "instrument_sha": kw.get("instrument_sha", "sha1"),
    }
    if stream == "a_null":
        d["cell_permutation"] = kw.get("cell_permutation", list(PERM))
    return d


def _world(world, *, f_inel=0, own_inel=0, null_inel=0, m=20, rnd=0):
    """One world: m slots x 3 streams, with the given ineligible counts."""
    rows = []
    for stream, n_inel in (("f", f_inel), ("a_own", own_inel), ("a_null", null_inel)):
        for i in range(m):
            status = "ineligible_tail_floor" if i < n_inel else "gated_scored"
            rows.append(_row(world, stream, status, rnd=rnd, ci=i))
    return rows


def _corpus(spec, *, m=20, rnd=0):
    rows = []
    for w, (f, o, n) in enumerate(spec):
        rows += _world(f"w{w}", f_inel=f, own_inel=o, null_inel=n, m=m, rnd=rnd)
    return rows


# ---------------------------------------------------------------- pairing


def test_paired_differential_is_within_world():
    rows = _corpus([(0, 2, 6), (0, 4, 4)], m=20)
    d, unpaired = paired_world_differential(rows, "a_null", "a_own")
    assert d == {"w0": pytest.approx(0.2), "w1": pytest.approx(0.0)}
    assert unpaired == []


def test_paired_differential_reports_unpaired_worlds_rather_than_dropping_them():
    """A silent drop is survivorship bias AND invalidates the registered power,
    which is scaled to a world count. Panel review flagged it CRITICAL."""
    rows = _corpus([(0, 2, 6)]) + [r for r in _world("w1") if r["stream"] != "a_null"]
    d, unpaired = paired_world_differential(rows, "a_null", "a_own")
    assert set(d) == {"w0"}
    assert unpaired == ["w1"], "the dropped world must be reported, not discarded"


def test_g1_refuses_a_corpus_with_unpaired_worlds():
    rows = _corpus([(0, 2, 6)] * 8) + [r for r in _world("wx") if r["stream"] != "a_null"]
    r = check_g1(rows, A8_CONSTANTS, expected_differential=0.2, n_boot=300, seed=3)
    assert not r.ok and r.measured["unpaired"] == 1.0


# ---------------------------------------- the registered inputs must REFUSE


def test_registered_inputs_refuse_while_transmission_is_unmeasured():
    with pytest.raises(consts.PendingMeasurementError, match="TRANSMISSION_UPPER_MULTIPLE"):
        consts.derive_registered_constants()


def test_bias_budget_is_derived_from_its_stated_fraction():
    """The defect three legs found: a constant whose comment could not
    regenerate it. Deriving the absolute budget from the declared fraction
    makes that drift unrepresentable."""
    assert consts.BIAS_BUDGET == consts.BIAS_BUDGET_FRACTION * consts.PRIMARY_SEPARATION
    assert consts.BIAS_BUDGET == pytest.approx(0.004931)


def test_reference_uncertainty_is_an_irreducible_floor():
    """No corpus size closes the gap, because A7's own SE does not shrink with
    the NEW corpus's B. This is why the design is infeasible as scoped."""
    ceiling = consts.BIAS_BUDGET / (consts.TRANSMISSION_POINT * 2.5)
    assert consts.irreducible_margin_floor() > ceiling


def test_registered_se_adds_the_reference_variance():
    one = registered_se(dict(A8_CONSTANTS) | {"expected_se": 0.0})
    two = registered_se(dict(A8_CONSTANTS) | {"expected_se": consts.REFERENCE_SE})
    assert two == pytest.approx(one * 2**0.5), "variances of a difference ADD"


# ------------------------------------------------------------- clustering


def test_bootstrap_resamples_whole_worlds_not_rows():
    """The A7 defect in one assertion.

    Worlds are internally homogeneous and differ wildly between each other
    (ICC ~ 1). Resampling ROWS would average the between-world variance
    away and report a tiny CI; resampling WORLDS must preserve it.
    """
    per_world = {f"w{i}": (0.0 if i % 2 == 0 else 1.0) for i in range(20)}
    lo, hi = world_bootstrap_ci(per_world, n_boot=2000, seed=1)
    assert hi - lo > 0.30, f"world-level CI collapsed to {hi - lo:.4f} — rows were resampled"


def test_bootstrap_is_deterministic_under_seed():
    per_world = {f"w{i}": i / 20 for i in range(20)}
    assert world_bootstrap_ci(per_world, n_boot=500, seed=7) == world_bootstrap_ci(
        per_world, n_boot=500, seed=7
    )


# ---------------------------------------------------------------- G1 TOST


def test_g1_passes_when_the_whole_ci_lies_inside_delta():
    rows = _corpus([(0, 2, 6)] * 40)  # every world identical -> zero-width CI
    r = check_g1(rows, A8_CONSTANTS, expected_differential=0.2, n_boot=500, seed=3)
    assert r.ok
    assert r.measured["shift"] == pytest.approx(0.0, abs=1e-9)


def test_g1_fails_a_wide_ci_even_when_the_point_estimate_is_perfect():
    """EQUIVALENCE, not significance.

    The point estimate equals the pre-registered value exactly, so a
    significance test would find 'no evidence of a difference' and pass.
    Equivalence must FAIL: the data cannot rule out a shift beyond delta.
    """
    rows = _corpus([(0, 0, 20), (0, 20, 0)] * 20)  # mean shift 0, enormous spread
    r = check_g1(rows, A8_CONSTANTS, expected_differential=0.0, n_boot=1000, seed=3)
    assert r.measured["shift"] == pytest.approx(0.0, abs=1e-9)
    assert not r.ok, "a CI wider than delta must fail an equivalence test"


def test_g1_fails_when_the_differential_moves_beyond_delta():
    delta = A8_CONSTANTS["delta_g1"]
    rows = _corpus([(0, 2, 6)] * 40)
    r = check_g1(rows, A8_CONSTANTS, expected_differential=0.2 - 2 * delta, n_boot=500, seed=3)
    assert not r.ok
    assert r.measured["shift"] == pytest.approx(2 * delta)


# ------------------------------------------------------ the power ratchet


def test_equivalence_pass_probability_matches_the_closed_form():
    # half-width = delta exactly -> the voided first signature -> ~0 power
    assert equivalence_pass_probability(delta=0.020, se=0.020 / 1.96) < 0.01
    # comfortably wider than the resolution -> high power
    assert equivalence_pass_probability(delta=0.080, se=0.0182) > 0.95


def test_registered_parameters_clear_the_power_floor():
    """The ratchet. Three signatures carried a delta/B pair that would
    false-fail a clean corpus; this refuses to let a fourth ship."""
    verify_registered_power(A8_CONSTANTS)


def test_power_floor_rejects_the_voided_first_signature():
    bad = dict(A8_CONSTANTS) | {"delta_g1": 0.020, "b_worlds": 612}
    with pytest.raises(PowerFloorError, match="power"):
        verify_registered_power(bad)


def test_power_floor_rejects_the_second_signature_too():
    bad = dict(A8_CONSTANTS) | {"delta_g1": 0.040, "b_worlds": 192}
    with pytest.raises(PowerFloorError):
        verify_registered_power(bad)


# --------------------------------------------------------------------- G2


def test_g2_passes_inside_the_band_and_fails_outside():
    band = A8_CONSTANTS["g2_band"]
    ok = check_g2(_corpus([(2, 0, 0)] * 40), A8_CONSTANTS, baseline_rate=0.10, n_boot=400, seed=5)
    assert ok.ok and ok.measured["rate"] == pytest.approx(0.10)
    off = check_g2(
        _corpus([(2, 0, 0)] * 40),
        A8_CONSTANTS,
        baseline_rate=0.10 - 2 * band,
        n_boot=400,
        seed=5,
    )
    assert not off.ok


# --------------------------------------------------------------------- G3


def _g3(rows, **over):
    consts = dict(A8_CONSTANTS) | {"b_worlds": 2} | over
    return {r.name: r for r in check_g3(rows, consts)}


def _g3_audited(rows, **over):
    consts = dict(A8_CONSTANTS) | {"b_worlds": 2} | over
    return {r.name: r for r in check_g3(rows, consts, chain_audit=lambda _r: None)}


def test_g3_all_pass_on_a_well_formed_corpus():
    rows = _corpus([(0, 1, 2), (0, 1, 2)])
    assert all(r.ok for r in _g3_audited(rows).values())


def test_g3_detects_a_world_reused_across_rounds():
    rows = _corpus([(0, 1, 2), (0, 1, 2)], rnd=0) + _world("w0", rnd=1)
    assert not _g3(rows)["world_uniqueness"].ok


def test_g3_detects_a_world_missing_a_stream():
    rows = _corpus([(0, 1, 2)]) + [r for r in _world("w1") if r["stream"] != "a_own"]
    assert not _g3(rows)["stream_completeness"].ok


def test_g3_detects_an_incomplete_permutation():
    rows = _corpus([(0, 1, 2), (0, 1, 2)])
    for r in rows:
        if r["world_block_id"] == "w1" and r["stream"] == "a_null":
            r["cell_permutation"] = [0] * 20  # right length, not a permutation
    assert not _g3(rows)["permutation_completeness"].ok


def test_g3_chain_is_not_ok_when_it_cannot_be_verified():
    """An unverifiable chain must not read as a clean one.

    The real check recomputes every rendering
    (``a7_collector.audit_a7_fed_history``), so this module delegates. With no
    auditor supplied there is no evidence either way — and "I could not tell"
    rendered as "fine" is the failure mode this whole workstream removes.
    """
    r = _g3(_corpus([(0, 1, 2), (0, 1, 2)]))["fed_history_chain"]
    assert not r.ok
    assert "NOT VERIFIED" in r.detail


def test_g3_chain_reports_the_auditors_refusal():
    def refusing(_rows):
        raise RuntimeError("recorded fed_history_hash does not match")

    rows = _corpus([(0, 1, 2), (0, 1, 2)])
    consts = dict(A8_CONSTANTS) | {"b_worlds": 2}
    got = {r.name: r for r in check_g3(rows, consts, chain_audit=refusing)}
    assert not got["fed_history_chain"].ok
    assert "does not match" in got["fed_history_chain"].detail


def test_g3_chain_passes_when_the_auditor_accepts():
    rows = _corpus([(0, 1, 2), (0, 1, 2)])
    consts = dict(A8_CONSTANTS) | {"b_worlds": 2}
    got = {r.name: r for r in check_g3(rows, consts, chain_audit=lambda _r: None)}
    assert got["fed_history_chain"].ok


def test_g3_enforces_the_registered_world_floor():
    rows = _corpus([(0, 1, 2), (0, 1, 2)])
    assert not _g3(rows, b_worlds=192)["world_count_floor"].ok


def test_g3_detects_instrument_drift_mid_corpus():
    rows = _corpus([(0, 1, 2), (0, 1, 2)])
    for r in rows:
        if r["world_block_id"] == "w1":
            r["instrument_sha"] = "sha2"
    assert not _g3(rows)["instrument_constancy"].ok


def test_delta_sits_inside_a_window_bounded_from_BOTH_sides():
    """The panel's synthesis, pinned.

    Four legs called a power-derived margin goalpost-moving; three called it
    calibration. Both camps named the same missing piece — a margin needs a
    materiality CEILING as well as a power FLOOR, or nothing stops it growing
    until the gate is blind. delta must lie in the intersection.
    """
    assert A8_CONSTANTS["delta_min"] <= A8_CONSTANTS["delta_g1"] <= A8_CONSTANTS["delta_max"]
    assert A8_CONSTANTS["delta_g1"] == A8_CONSTANTS["delta_min"], "tie-break is the TIGHTEST"


def test_an_empty_window_refuses_rather_than_widening():
    """If the bias budget cannot accommodate the margin power requires, the
    answer is more worlds — never a wider margin."""
    from sibyl.research.rsi_experiment.a8_gate import MarginWindowError, margin_window

    with pytest.raises(MarginWindowError, match="Raise B"):
        margin_window(
            se=registered_se(A8_CONSTANTS),
            target_power=0.85,
            bias_budget=0.001,  # ten times tighter than declared
            transmission_upper=A8_CONSTANTS["transmission_point"] * 2.5,
        )


def test_operating_curve_peaks_at_zero_and_falls_to_the_boundary():
    """The headline power is the MAXIMUM of a TOST curve, not a typical value."""
    from sibyl.research.rsi_experiment.a8_gate import operating_curve

    curve = operating_curve(delta=A8_CONSTANTS["delta_g1"], se=registered_se(A8_CONSTANTS))
    probs = [p for _, p in curve]
    assert probs == sorted(probs, reverse=True), "pass probability must fall as the shift grows"
    assert probs[0] > 0.85 and probs[-1] < 0.10


def test_delta_is_the_rule_not_a_number():
    """δ must equal the smallest grid margin meeting the registered power
    target — pinned in BOTH directions.

    The power floor alone only stops δ being too small. A margin can also
    fail by being gratuitously wide, which buys power by making the gate
    blind; that is the direction that looks like tuning. Deriving δ from the
    rule forecloses both.
    """
    from sibyl.research.rsi_experiment.a8_gate import smallest_margin_for_power

    assert A8_CONSTANTS["delta_g1"] == smallest_margin_for_power(
        se=registered_se(A8_CONSTANTS), target=A8_CONSTANTS["min_pass_probability"]
    )


def test_a_wider_delta_than_the_rule_is_rejected():
    wide = dict(A8_CONSTANTS) | {"delta_g1": 0.20}
    from sibyl.research.rsi_experiment.a8_gate import smallest_margin_for_power

    assert wide["delta_g1"] > smallest_margin_for_power(
        se=registered_se(wide), target=wide["min_pass_probability"]
    ), "0.20 is wider than the rule requires; the pin test must be able to see that"
