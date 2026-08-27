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

CONSTS = {
    "bar_m": BAR,
    "bias_budget": 0.004931,
    "sensitivity_set": ("mar", "all_fail"),
    "excluded_imputations": ("all_pass",),
    "bias_bound_z": 1.645,
}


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


def test_gate_passes_when_every_registered_corner_is_inside_budget():
    r = check_g1_bias(_corpus(**CLEAN), CONSTS, n_boot=300, seed=1)
    assert r.ok


def test_gate_fails_when_a_registered_corner_exceeds_budget():
    rows = _corpus(**dict(CENSORED, own_inel=6))
    r = check_g1_bias(rows, CONSTS, n_boot=300, seed=1)
    assert not r.ok


def test_a_passing_report_STILL_carries_the_excluded_corner():
    """The honesty ratchet.

    The gate passes only because 'all ineligible would have passed' is excluded
    on mechanistic grounds. A reader must never see a PASS without also seeing
    what that corner would have given — otherwise the assumption is invisible
    and the verdict overstates itself.
    """
    r = check_g1_bias(_corpus(**CANCELLING), CONSTS, n_boot=300, seed=1)
    assert r.ok
    assert "excluded:all_pass" in r.measured
    assert "all_pass" in r.detail, "the excluded corner must be NAMED in the verdict text"


def test_an_empty_sensitivity_set_refuses_rather_than_vacuously_passing():
    bad = dict(CONSTS) | {"sensitivity_set": ()}
    r = check_g1_bias(_corpus(**CLEAN), bad, n_boot=200, seed=1)
    assert not r.ok, "a gate with nothing to check must not report ok"


def test_bias_gate_se_is_the_between_world_se():
    """Worlds internally homogeneous, wildly different between each other.

    The SE is PINNED to its analytic world-level value rather than merely
    asserted positive: 10 worlds at 0 and 10 at -0.01616 give a sample SD of
    0.00829 and SE = SD/sqrt(20) = 0.00185. Collapsing the clusters would drive
    it to ~0; an inequality alone would not notice a value that is merely in the
    right direction.
    """
    rows = []
    for i in range(20):
        rows += _world(f"w{i}", **(CLEAN if i % 2 else dict(CENSORED, null_inel=8)))
    r = check_g1_bias(rows, CONSTS, n_boot=4000, seed=1)
    assert r.measured["se:all_fail"] == pytest.approx(0.00185, abs=2e-4)
    assert not r.ok, "a 0.016 bias is 3x the budget and must fail"


# ------------------------------------------------------- registered constants


def test_every_imputation_is_either_evaluated_or_explicitly_excluded():
    """No corner may be silently forgotten.

    A corner that is neither in the sensitivity set nor in the exclusion list
    would be unconsidered rather than rejected — invisible in the report and
    unargued in the registration. This is the ratchet that makes the partial
    identification honest.
    """
    from sibyl.research.rsi_experiment.a8_constants import A8_CONSTANTS as C

    covered = set(C["sensitivity_set"]) | set(C["excluded_imputations"])
    assert covered == set(IMPUTATIONS), f"unconsidered corners: {set(IMPUTATIONS) - covered}"
    assert not set(C["sensitivity_set"]) & set(C["excluded_imputations"])


def test_budget_is_derived_from_its_stated_fraction():
    from sibyl.research.rsi_experiment import a8_constants as C

    assert C.BIAS_BUDGET == C.BIAS_BUDGET_FRACTION * C.PRIMARY_SEPARATION
    assert C.BIAS_BUDGET == pytest.approx(0.004931)


def test_b_worlds_is_derived_and_actually_reaches_the_power_target():
    """B is computed from the measured SE and the declared target, and the
    result is verified rather than assumed — every prior signature of this
    pre-registration failed by not checking exactly this."""
    from sibyl.research.rsi_experiment import a8_constants as C

    assert C.registered_power() >= C.MIN_PASS_PROBABILITY
    assert C.B_WORLDS > C.REFERENCE_B, "the A7 corpus alone does not reach the target"


def test_one_fewer_world_would_miss_the_target():
    """B is the SMALLEST sufficient corpus, not a comfortable one."""
    from sibyl.research.rsi_experiment import a8_constants as C
    from sibyl.research.rsi_experiment.a8_bias_gate import bias_gate_power

    se = C.REFERENCE_BIAS_SE * (C.REFERENCE_B / (C.B_WORLDS - 1)) ** 0.5
    assert bias_gate_power(budget=C.BIAS_BUDGET, se=se, z=C.BIAS_BOUND_Z) < C.MIN_PASS_PROBABILITY
