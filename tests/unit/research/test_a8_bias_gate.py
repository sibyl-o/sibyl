"""G1' — the bias-scale gate (ADR-less design change, operator-chosen 2026-08-27).

Replaces the differential-scale G1, which three signatures could not find a
defensible margin for because the differential scale has no natural anchor. The
bias scale has one: the declared budget.

The property these tests exist to pin is HONESTY ABOUT THE ASSUMPTION. The gate
passes only because the registered sensitivity set excludes the
"every ineligible slot would have passed" corner, which is 12x over budget. If
that exclusion can ever be made invisible in the report, the gate is lying.
"""

from __future__ import annotations

import pytest

from sibyl.research.rsi_experiment.a8_bias_gate import (
    IMPUTATIONS,
    censoring_bias_per_world,
    check_g1_bias,
    sharp_bias_interval_per_world,
)

BAR = 0.0


def _slot(world, stream, *, score=None, ineligible=False, ci=0):
    return {
        "world_block_id": world,
        "stream": stream,
        "status": "ineligible_tail_floor" if ineligible else "gated_scored",
        "score_s_bits": None if ineligible else score,
        "collection_index": ci,
        "round": 0,
    }


def _world(wid, *, own_pass, own_n, own_inel, null_pass, null_n, null_inel):
    """One world. `*_pass` of `*_n` scored slots pass; `*_inel` extra slots are
    ineligible (and therefore unscored)."""
    rows = []
    for stream, npass, n, inel in (
        ("a_own", own_pass, own_n, own_inel),
        ("a_null", null_pass, null_n, null_inel),
    ):
        for i in range(n):
            rows.append(_slot(wid, stream, score=1.0 if i < npass else -1.0, ci=i))
        for j in range(inel):
            rows.append(_slot(wid, stream, ineligible=True, ci=n + j))
    return rows


def _corpus(k=40, **kw):
    return [r for i in range(k) for r in _world(f"w{i}", **kw)]


CLEAN = dict(own_pass=8, own_n=10, own_inel=0, null_pass=2, null_n=10, null_inel=0)
CENSORED = dict(own_pass=8, own_n=10, own_inel=1, null_pass=2, null_n=10, null_inel=1)
#: censoring that CANCELS across the contrast, as the sealed corpus's does:
#: bias ~ p_own*i_own - p_null*i_null, so a high-pass stream censored lightly
#: offsets a low-pass stream censored heavily. This is why A7's measured bias is
#: -0.000166 despite an 8.8% a_null ineligible rate.
CANCELLING = dict(own_pass=8, own_n=40, own_inel=1, null_pass=2, null_n=40, null_inel=4)

CONSTS = {"bar_m": BAR, "bias_budget": 0.004931, "bias_bound_z": 1.645}


def test_mar_imputation_is_identically_zero_by_construction():
    """Under MAR an ineligible slot passes at its own stream's rate, so removing
    it cannot move that rate — the bias is exactly zero, not approximately."""
    b = censoring_bias_per_world(_corpus(**CENSORED), bar_m=BAR, imputation="mar")
    assert set(b.values()) == {0.0}


def test_uncensored_corpus_has_zero_bias_under_every_imputation():
    for imp in IMPUTATIONS:
        b = censoring_bias_per_world(_corpus(**CLEAN), bar_m=BAR, imputation=imp)
        assert all(v == pytest.approx(0.0) for v in b.values()), imp


def test_the_two_extremes_span_a_wide_partially_identified_range():
    """The corners bound the bias; they do NOT have to straddle zero.

    Pinned because I first assumed they must. When one stream is censored far
    harder than the other, both imputations move the separation the same way and
    the identified set simply sits off zero — which is exactly the case the gate
    has to be able to fail.
    """
    rows = _corpus(**dict(CENSORED, null_inel=4))
    fail = next(iter(censoring_bias_per_world(rows, bar_m=BAR, imputation="all_fail").values()))
    pas = next(iter(censoring_bias_per_world(rows, bar_m=BAR, imputation="all_pass").values()))
    assert fail == pytest.approx(0.0156, abs=5e-4)
    assert pas == pytest.approx(0.2104, abs=5e-4)
    assert pas - fail > 0.15, "the identified set must be wide when censoring is heavy"


def test_sharp_interval_is_never_narrower_than_any_single_imputation():
    """The envelope must CONTAIN the diagonal.

    An imputation applied to both streams walks one path through the identified
    box; the sharp interval takes opposite corners per stream. If the sharp
    bound were ever the tighter of the two, the envelope would be wrong.
    """
    rows = _corpus(**dict(CENSORED, null_inel=4))
    iv, _census = sharp_bias_interval_per_world(rows, bar_m=BAR)
    lo, hi = next(iter(iv.values()))
    for imp in IMPUTATIONS:
        v = next(iter(censoring_bias_per_world(rows, bar_m=BAR, imputation=imp).values()))
        assert lo - 1e-12 <= v <= hi + 1e-12, f"{imp}={v} escaped [{lo}, {hi}]"


def test_sharp_interval_counts_unscored_slots_that_are_not_ineligible():
    """invalid_artifact / duplicate / error / abstained are 3.5-6.4% of the real
    corpus — a missingness mass comparable to the ineligible one. Counting only
    the ineligible slots understates the censoring."""
    rows = _corpus(**CLEAN)
    for r in rows:
        if r["world_block_id"] == "w0" and r["stream"] == "a_null" and r["collection_index"] < 3:
            r["status"], r["score_s_bits"] = "invalid_artifact", None
    _iv, _c = sharp_bias_interval_per_world(rows, bar_m=BAR)
    width = {w: hi - lo for w, (lo, hi) in _iv.items()}
    assert width["w0"] > 0.25, "unscored-but-eligible mass was ignored"
    assert width["w1"] == pytest.approx(0.0)


def test_gate_fails_on_identification_even_when_the_point_bias_is_zero():
    """The decisive property.

    A corpus can have exactly zero measured bias under every imputation and
    still be disqualified, because the identified interval is wide. Sampling
    precision cannot rescue that — the width is a logical bound.
    """
    rows = _corpus(**dict(own_pass=8, own_n=10, own_inel=2, null_pass=2, null_n=10, null_inel=2))
    r = check_g1_bias(rows, CONSTS, n_boot=300, seed=1)
    assert not r.ok
    assert r.measured["worst_over_budget"] > 10


def test_gate_passes_only_when_the_whole_identified_interval_is_inside_budget():
    r = check_g1_bias(_corpus(**CLEAN), CONSTS, n_boot=300, seed=1)
    assert r.ok and r.measured["worst_bound"] == pytest.approx(0.0)


def test_every_verdict_reports_the_mechanism_mix_and_the_diagnostics():
    """Panel review, unanimous: a mechanism claim must be a RUNTIME COUNT.
    The shares are emitted whether the gate passes or fails."""
    r = check_g1_bias(_corpus(**CENSORED), CONSTS, n_boot=300, seed=1)
    assert r.measured["tail_floor_of_inel:a_null"] == pytest.approx(1.0)
    assert "unscored_other_share:a_own" in r.measured
    for imp in IMPUTATIONS:
        assert f"diagnostic:{imp}" in r.measured
    assert "none is licensed" in r.detail


def test_no_imputation_gates():
    """The corners are diagnostics. If one ever gated again, the unwarranted
    exclusion that produced the previous draft's false PASS would be back."""
    from sibyl.research.rsi_experiment import a8_constants as C

    assert C.SENSITIVITY_SET == () and C.EXCLUDED_IMPUTATIONS == ()


def test_bias_gate_se_is_the_between_world_se():
    """Worlds internally homogeneous, wildly different between each other."""
    rows = []
    for i in range(20):
        rows += _world(f"w{i}", **(CLEAN if i % 2 else dict(CENSORED, null_inel=8)))
    r = check_g1_bias(rows, CONSTS, n_boot=4000, seed=1)
    assert r.measured["sharp_hi_se"] > 0.01, "between-world variance was averaged away"


# ------------------------------------------------------- registered constants


def test_budget_is_derived_from_its_stated_fraction():
    from sibyl.research.rsi_experiment import a8_constants as C

    assert C.BIAS_BUDGET == C.BIAS_BUDGET_FRACTION * C.PRIMARY_SEPARATION
    assert C.BIAS_BUDGET == pytest.approx(0.004931)


def test_the_sealed_corpus_is_disqualified_on_identification_alone():
    """The finding, pinned. 44.84x the budget, and B is not the lever."""
    from sibyl.research.rsi_experiment import a8_constants as C

    exceeds, multiple = C.identified_width_exceeds_budget()
    assert exceeds
    # PIN THE MEASURED CONSTANT, not an inequality and not a derived ratio.
    # The previous assertion was `multiple > 30`, satisfied by the stale 35.8x
    # AND the correct 44.84x alike, so it stood green across all three days the
    # constant disagreed with its own pre-registration (#2024). An inequality
    # cannot detect drift in the direction it points.
    #
    # The pin is on the BOUND because the bound is what went stale. Pinning
    # `multiple` instead would admit +/-4.9e-5 of bound drift (0.01 x the
    # budget) and would couple this test to BIAS_BUDGET, so a legitimate
    # re-measurement of the separation would redden a test named for the corpus.
    assert C.SHARP_BOUND_MEASURED == pytest.approx(0.221116, abs=5e-7)
    assert multiple == pytest.approx(44.842, abs=0.001)  # derived cross-check
    assert C.B_WORLDS is None, "no corpus size can be registered against a logical bound"


def test_the_recorded_figures_are_mutually_consistent():
    """Cross-checks that need no corpus, so they run in CI where it is absent.

    The sealed ledger is ~11 MB and lives only on the collection host, so CI
    cannot recompute. These pin the ARITHMETIC RELATIONSHIPS between the
    recorded figures instead: any single one edited by hand breaks at least one
    of them.
    """
    from sibyl.research.rsi_experiment import a8_constants as C

    lo, hi = C.SHARP_INTERVAL_MEASURED
    assert lo < 0 < hi, "the interval straddles zero; a magnitude would not"
    assert C.SHARP_BOUND_MEASURED == pytest.approx(max(abs(lo), abs(hi)))
    assert C.SHARP_BOUND_MEASURED == pytest.approx(hi), "the upper limit binds here"

    # the width identity, verified on the real corpus to six decimals:
    # u(a_own) 0.076042 + u(a_null) 0.152083. It carries no sample-size term,
    # which is precisely why B_WORLDS is None.
    assert C.IDENTIFIED_WIDTH_MEASURED == pytest.approx(0.076042 + 0.152083, abs=1e-6)

    # THE MARGIN IDENTITY. This is the assertion that earns the test its name:
    # it ties the interval, the width and BOTH SEs into one equation, so no one
    # of them can be edited alone. An earlier version asserted only
    # `(hi - lo) > IDENTIFIED_WIDTH_MEASURED` — an INEQUALITY, two lines below a
    # comment condemning inequalities, which a typo that WIDENS the interval
    # sails straight through, and which left both SEs pinned by nothing at all.
    #
    # It also pins the construction as TWO-SIDED: 1.645 would give 0.038470
    # against a measured margin of 0.045837.
    assert (hi - lo) - C.IDENTIFIED_WIDTH_MEASURED == pytest.approx(
        C.BIAS_BOUND_Z * (C.SHARP_LO_SE_MEASURED + C.SHARP_HI_SE_MEASURED), abs=1e-5
    )

    # the full hash, not its length: any 64-character string passed that.
    assert C.SEALED_CORPUS_SHA256 == (
        "0b342b411e1e0a8d123e9618c7ef49490eaccc96ef60f947efa4883f99f61152"
    )


# ─────────── panel-review fixes, 2026-08-28 (each was a live defect) ───────────


def test_a_wholly_unscored_stream_widens_the_bound_instead_of_vanishing():
    """The false-PASS path panel review found.

    A world whose stream has slots but no scores is MAXIMALLY uninformative —
    its rate is unidentified in [0, 1]. The earlier version dropped such a world
    entirely, so a corpus could become LESS observed and simultaneously report a
    TIGHTER bound because its least informative worlds disappeared.
    """
    rows = _corpus(**CLEAN, k=6)
    for r in rows:
        if r["world_block_id"] == "w0" and r["stream"] == "a_null":
            r["status"], r["score_s_bits"] = "invalid_artifact", None
    iv, census = sharp_bias_interval_per_world(rows, bar_m=BAR)
    assert "w0" in iv, "the world must be RETAINED, not dropped"
    assert census["all_unscored"] == ["w0"]
    assert iv["w0"][1] - iv["w0"][0] == pytest.approx(1.0), "unidentified stream -> full width"
    assert iv["w1"][1] - iv["w1"][0] == pytest.approx(0.0)


def test_a_world_missing_a_stream_entirely_fails_the_gate_closed():
    """Distinct from 'unscored': no slots at all is a construction defect, not a
    measurement, so it cannot be absorbed into a bound."""
    rows = _corpus(**CLEAN, k=6) + [r for r in _world("wx", **CLEAN) if r["stream"] != "a_null"]
    r = check_g1_bias(rows, CONSTS, n_boot=200, seed=1)
    assert not r.ok
    assert r.measured["worlds_absent"] == 1.0
    assert "structural defect" in r.detail


def test_the_reported_interval_keeps_its_sign():
    """An earlier version folded abs() into the bound helper and printed two
    magnitudes as interval endpoints, so a genuinely negative lower limit was
    published as positive. On the real corpus that turned [-0.05077, +0.17667]
    into [+0.05077, +0.17667]."""
    rows = _corpus(**dict(CENSORED, own_inel=6), k=20)
    r = check_g1_bias(rows, CONSTS, n_boot=400, seed=1)
    assert r.measured["sharp_lo"] < 0 < r.measured["sharp_hi"], "signs must survive"
    assert r.measured["sharp_lo"] <= r.measured["sharp_hi"], "lo must not exceed hi"
    assert r.measured["worst_bound"] == pytest.approx(
        max(abs(r.measured["sharp_lo"]), abs(r.measured["sharp_hi"]))
    )


def test_the_bound_uses_a_two_sided_critical_value():
    """A one-sided 1.645 gives only 90% coverage of |bias| when the mean sits
    near zero — which is exactly the PASSING regime, so it under-covered
    precisely where it is used."""
    from sibyl.research.rsi_experiment import a8_constants as C

    assert C.BIAS_BOUND_Z == pytest.approx(1.96)


def test_b_worlds_is_not_shipped_in_the_indexable_mapping():
    """It is None, and consumers index this mapping numerically."""
    from sibyl.research.rsi_experiment.a8_constants import A8_CONSTANTS

    assert "b_worlds" not in A8_CONSTANTS
    assert all(v is not None for v in A8_CONSTANTS.values())


# ─────────── #2031: the registration must BIND, not merely be recorded ───────────


def _tiny_corpus():
    """A corpus with enough censoring that the bootstrap SE is nonzero, so a
    different seed/draw count produces a visibly different bound."""
    rows = []
    for w in range(24):
        for stream, p in (("a_own", 0.6), ("a_null", 0.1)):
            for i in range(20):
                miss = (i + w) % 7 == 0
                rows.append(
                    {
                        "world_block_id": f"w{w}",
                        "stream": stream,
                        "status": "error" if miss else "gated_scored",
                        "score_s_bits": None if miss else (1.0 if i % 10 < p * 10 else -1.0),
                    }
                )
    return rows


def test_the_registered_bootstrap_params_actually_move_the_number():
    """The NULL TEST for #2031, and the one that was missing.

    `bootstrap_seed`/`bootstrap_draws` were written into the pre-registration so
    they would bind the analysis, but `check_g1_bias` took them from its own
    keyword defaults — so editing the registration moved nothing, and the values
    were correct only by coincidence (they equalled the defaults).

    Forcing the registration to DISAGREE with the old defaults is the only way
    to prove it binds: assert the result CHANGES. A test that merely checked the
    happy path would have passed against the defective code.
    """
    rows = _tiny_corpus()
    base = check_g1_bias(rows, CONSTS).measured["worst_bound"]

    moved = dict(CONSTS)
    moved["bootstrap_seed"] = 12345
    moved["bootstrap_draws"] = 137
    other = check_g1_bias(rows, moved).measured["worst_bound"]

    assert other != base, (
        "editing the REGISTERED bootstrap parameters did not move the bound — "
        "the registration is decorative again (#2031)"
    )


def test_an_explicit_argument_still_overrides_the_registration():
    """The seam must survive: every test passes a smaller n_boot for speed and a
    fixed seed for determinism. If the registration won unconditionally, the
    suite would be slow and this seam would be gone."""
    rows = _tiny_corpus()
    from_registration = check_g1_bias(rows, CONSTS).measured["worst_bound"]
    from_argument = check_g1_bias(rows, CONSTS, n_boot=137, seed=12345).measured["worst_bound"]
    assert from_argument != from_registration


def test_a_mapping_without_the_keys_still_works():
    """A minimal mapping must not KeyError — several tests build one."""
    rows = _tiny_corpus()
    minimal = {"bar_m": CONSTS["bar_m"], "bias_budget": CONSTS["bias_budget"]}
    assert "worst_bound" in check_g1_bias(rows, minimal, n_boot=50, seed=1).measured
