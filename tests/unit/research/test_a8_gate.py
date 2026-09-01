"""A8 re-gate instrument — G1/G2/G3.

Pre-registration: ``docs/preregistration/2026-08-27-a8-regate-preregistration.md``.

These tests pin the two properties the A7 split-half lacked, which is why
that gate false-failed 37% of the time on a clean corpus:

1. the cluster is the resampling unit (whole worlds, never rows), and
2. G3 refuses what it cannot verify.

The G1 tests are GONE, not moved: the differential estimand was retired
2026-08-27 in favour of :mod:`a8_bias_gate` (see ``test_a8_bias_gate.py``).
"""

from __future__ import annotations

import pytest

from sibyl.research.rsi_experiment.a8_constants import A8_CONSTANTS
from sibyl.research.rsi_experiment.a8_gate import (
    check_g2,
    check_g3,
    equivalence_pass_probability,
    paired_world_differential,
    world_bootstrap_ci,
)

PERM = tuple(range(20))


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


def test_equivalence_pass_probability_matches_the_closed_form():
    # half-width = delta exactly -> the voided first signature -> ~0 power
    assert equivalence_pass_probability(delta=0.020, se=0.020 / 1.96) < 0.01
    # comfortably wider than the resolution -> high power
    assert equivalence_pass_probability(delta=0.080, se=0.0182) > 0.95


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


# ───────── #2041: alpha_pass must BIND, and the registration won ─────────


def test_the_registered_alpha_actually_moves_the_interval():
    """The null test for #2041, in B1's required form: mutate the REGISTERED
    value and assert the number moves.

    `_equivalence_result` omitted `alpha` entirely, so `world_bootstrap_ci`'s
    own default of 0.05 won and `alpha_pass = 0.10` was read by nothing. A
    happy-path test would have passed against that; only forcing the
    registration to disagree with the old default can tell.
    """
    # HETEROGENEOUS on purpose. `[(2, 0, 0)] * 40` gives every world the same
    # rate, so the whole-world bootstrap SE is exactly 0 and NO alpha can move a
    # zero-width interval — the test would have been vacuous while looking fine.
    rows = _corpus([(f, 0, 0) for f in (1, 2, 3, 4) * 10])
    wide = check_g2(
        rows, dict(A8_CONSTANTS, alpha_pass=0.001), baseline_rate=0.10, n_boot=400, seed=5
    )
    narrow = check_g2(
        rows, dict(A8_CONSTANTS, alpha_pass=0.50), baseline_rate=0.10, n_boot=400, seed=5
    )
    w = wide.measured["ci_hi"] - wide.measured["ci_lo"]
    n = narrow.measured["ci_hi"] - narrow.measured["ci_lo"]
    assert w > n, "the registered alpha does not reach the interval (#2041)"


def test_a_missing_registered_alpha_is_LOUD():
    """No `.get` fallback. A fallback holding the same value is how #2031 hid
    and how #2040's first draft relocated it."""
    cfg = {k: v for k, v in A8_CONSTANTS.items() if k != "alpha_pass"}
    with pytest.raises(KeyError, match="alpha_pass"):
        check_g2(_corpus([(2, 0, 0)] * 40), cfg, baseline_rate=0.10, n_boot=400, seed=5)


def test_the_registration_won_not_the_code():
    """Direction of the resolution, pinned.

    Registered 0.10 -> z=1.645 (narrower CI); the code's old 0.05 -> z=1.960.
    Under B3's 0.85 bar a design is viable while SE <= m/(z + 1.4396), so 0.10
    tolerates ~10% more noise. If someone "fixes" this back toward 0.05 they
    are re-opening the adjudication, not correcting a bug.
    """
    from statistics import NormalDist

    assert A8_CONSTANTS["alpha_pass"] == 0.10
    k = NormalDist().inv_cdf((1 + 0.85) / 2)
    m = float(A8_CONSTANTS["g2_band"])
    tol = {a: m / (NormalDist().inv_cdf(1 - a / 2) + k) for a in (0.05, 0.10)}
    assert tol[0.10] > tol[0.05]
    assert tol[0.10] / tol[0.05] == pytest.approx(1.102, abs=0.002)
