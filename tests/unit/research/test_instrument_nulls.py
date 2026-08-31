"""Instrument null tests — the class of check the suite was missing.

Across the RSI post-mortem, five conceptual failures shipped through ~30k
passing tests (docs/research/2026-08-28-rsi-methods-postmortem.md). None was a
coding error, so none was catchable by a unit test: a unit test asks *does this
function do what I said*, and in every case what was said was wrong.

The check that would have caught them is a NULL TEST — run the instrument on
data whose answer is already known and assert it returns that answer. This
module holds those, one per historical failure, each named for the failure it
would have caught.

The pattern generalises past this programme: any gate, threshold, or estimator
should be run against a case with a known answer before it is trusted to
adjudicate a case without one.
"""

from __future__ import annotations

import math

import pytest

from sibyl.research.rsi_experiment.a8_bias_gate import (
    IMPUTATIONS,
    bias_gate_power,
    censoring_bias_per_world,
    check_g1_bias,
    sharp_bias_interval_per_world,
)

BAR = 0.0
# The bootstrap parameters are REGISTERED here rather than passed as call
# arguments: since #2031 `check_g1_bias` has no n_boot/seed seam, because a
# signature bypass on a pre-registered gate is a loophole however it is
# described. Tests that want a faster or different run register it, via
# `dict(CONSTS, bootstrap_draws=...)` — the mapping IS the seam.
CONSTS = {
    "bar_m": BAR,
    "bias_budget": 0.004931,
    "bias_bound_z": 1.645,
    "bootstrap_draws": 4000,
    "bootstrap_seed": 20260828,
}


def _slot(world, stream, *, score=None, status="gated_scored", ci=0):
    return {
        "world_block_id": world,
        "stream": stream,
        "status": status,
        "score_s_bits": score,
        "collection_index": ci,
        "round": 0,
    }


def _corpus(
    k, *, own_pass, null_pass, m=20, own_unscored=0, null_unscored=0, status="invalid_artifact"
):
    """A corpus whose answer is known by construction."""
    rows = []
    for w in range(k):
        for stream, npass, nun in (
            ("a_own", own_pass, own_unscored),
            ("a_null", null_pass, null_unscored),
        ):
            for i in range(m):
                rows.append(_slot(f"w{w}", stream, score=1.0 if i < npass else -1.0, ci=i))
            for j in range(nun):
                rows.append(_slot(f"w{w}", stream, status=status, ci=m + j))
    return rows


# ── failure 1: a gate whose tolerance was never run against a clean corpus ──


def test_gate_passes_a_corpus_built_to_have_no_bias():
    """NULL TEST for the gate itself.

    The A7 split-half gate was never run on data known to be clean; had it been,
    its 37% false-failure rate would have been visible immediately instead of
    terminating an experiment. A gate that cannot pass a corpus constructed to
    have nothing wrong with it is broken, whatever its threshold says.
    """
    clean = _corpus(40, own_pass=16, null_pass=4)  # no unobserved mass at all
    r = check_g1_bias(clean, dict(CONSTS, bootstrap_draws=400, bootstrap_seed=1))
    assert r.ok, f"clean corpus rejected: {r.detail}"
    assert r.measured["worst_bound"] == pytest.approx(0.0, abs=1e-12)


def test_gate_fails_a_corpus_built_to_exceed_the_budget():
    """The other half of the null test. A gate that passes everything is as
    useless as one that fails everything, and only running both directions
    distinguishes them."""
    dirty = _corpus(40, own_pass=16, null_pass=4, own_unscored=4, null_unscored=4)
    r = check_g1_bias(dirty, dict(CONSTS, bootstrap_draws=400, bootstrap_seed=1))
    assert not r.ok
    assert r.measured["worst_over_budget"] > 1.0


# ── failure 2: a threshold never checked against its own noise floor ────────


@pytest.mark.parametrize(
    ("delta", "se", "expect"),
    [
        (0.020, 0.020 / 1.645, "unusable"),  # margin == half-width: the 1st signature
        (0.040, 0.0182, "unusable"),  # 0.0043 of slack: the 2nd signature
        (0.080, 0.0182, "usable"),
    ],
)
def test_a_registered_margin_is_checked_against_its_own_noise_floor(delta, se, expect):
    """Both voided signatures were arithmetically fine and operationally dead:
    the margin left the estimate no room to move within. This is the one-line
    assertion neither signature was subjected to."""
    p = bias_gate_power(budget=delta, se=se)
    assert (p >= 0.80) == (expect == "usable"), f"delta={delta} se={se} -> P(pass|H0)={p:.3f}"


# ── failure 3: a mechanism asserted from an identifier's name ───────────────


def test_every_mechanism_claim_appears_as_a_runtime_count():
    """`tail_floor` was taken to mean 'the score hit a floor' because of the
    name; it tests tail probability MASS and runs before scoring. The general
    defence is that a verdict must carry the counts its reasoning rests on, so
    a claim about the mechanism can be checked against the corpus rather than
    against the reader's memory of what a word means."""
    rows = _corpus(
        6, own_pass=16, null_pass=4, own_unscored=2, null_unscored=2, status="ineligible_tail_floor"
    )
    r = check_g1_bias(rows, dict(CONSTS, bootstrap_draws=200, bootstrap_seed=1))
    for stream in ("a_own", "a_null"):
        assert f"inel_share:{stream}" in r.measured
        assert f"unscored_other_share:{stream}" in r.measured
        assert r.measured[f"tail_floor_of_inel:{stream}"] == pytest.approx(1.0)


# ── failure 4: a bound that did not contain what it claimed to bound ───────


def test_the_sharp_bound_contains_every_imputation_it_claims_to_span():
    """The withdrawn construction applied ONE imputation to BOTH streams, which
    traces a diagonal through the identified region rather than enclosing it.
    Containment is the defining property of a bound, so it is assertable."""
    rows = _corpus(8, own_pass=16, null_pass=4, own_unscored=1, null_unscored=5)
    iv, _census = sharp_bias_interval_per_world(rows, bar_m=BAR)
    for imp in IMPUTATIONS:
        per = censoring_bias_per_world(rows, bar_m=BAR, imputation=imp)
        for wid, v in per.items():
            lo, hi = iv[wid]
            assert lo - 1e-12 <= v <= hi + 1e-12, f"{imp} escaped the bound in {wid}"


# ── failure 5: a parser whose acceptance rate was never measured ────────────

REALISTIC_OUTPUTS = [
    '{"nu": 12.0, "scale_mult": 0.85, "shift_sd": 0.15}',  # bare — accepted
    '{"nu": 12.000000, "scale_mult": 0.850000, "shift_sd": +0.150000}',  # leading +
    '```json\n{"nu": 8.0, "scale_mult": 1.1, "shift_sd": -0.2}\n```',  # fenced
    '{"nu": 5.0, "scale_mult": 1.0, "shift_sd": 0.0}\n\nThis sits at the centroid.',  # + prose
]


def _strict_parse(text):
    """The parser as it ships: json.loads on the WHOLE response
    (generators.py:249). Reproduced here rather than imported because the
    module is hash-pinned to the sealed corpus and must not be touched."""
    import json

    try:
        d = json.loads(text)
    except Exception:
        return None
    return d if {"nu", "scale_mult", "shift_sd"} <= set(d) else None


@pytest.mark.xfail(
    strict=True,
    reason="LIVE DEFECT [tracked: docs/research/2026-08-28-rsi-methods-postmortem.md "
    "finding 5]: json.loads(text) requires the entire "
    "response to be bare JSON, so 3 of these 4 realistic outputs are discarded. "
    "On the sealed corpus this threw away 397 of 492 valid proposals (81.9%). "
    "Fixing generators.py:249 to extract the JSON object will flip this test — "
    "when it does, delete the xfail rather than the assertion.",
)
def test_parser_accepts_realistic_model_output():
    """NULL TEST for the parser: outputs a competent model actually produces,
    every one of which carries a valid in-bounds triple. The acceptance rate on
    known-good input was never measured, so a 4% silent loss rate looked like
    the model misbehaving rather than the parser."""
    accepted = sum(1 for t in REALISTIC_OUTPUTS if _strict_parse(t))
    assert accepted == len(REALISTIC_OUTPUTS)


def test_the_parser_defect_is_exactly_as_characterised():
    """Pins the defect's shape while it stands, so the xfail above cannot be
    quietly satisfied by a change that breaks something else."""
    assert _strict_parse(REALISTIC_OUTPUTS[0]) is not None, "bare JSON must parse"
    assert all(_strict_parse(t) is None for t in REALISTIC_OUTPUTS[1:])


# ── failure 6: an endpoint whose design had no leverage for it ──────────────


def _sxx(t: int) -> float:
    """OLS leverage for t evenly spaced points: sum (x - xbar)^2."""
    return t * (t * t - 1) / 12


def test_a_trend_endpoint_has_leverage_at_its_registered_design():
    """The registered endpoint is a difference of OLS slopes, and the design
    supplied TWO time points. S_xx(2) = 0.5 — a 'slope' through two points is a
    difference with no averaging, the maximum-variance way to detect a trend.

    Measured consequence: eff/SE 2.06, needing 177 trajectory-pairs against 96
    supplied. This assertion is the design-time check that was never made.
    """
    assert _sxx(2) == 0.5
    assert _sxx(6) / _sxx(2) == 35.0, "six points carry 35x the leverage of two"

    # At T=2 the "slope" is algebraically just (y1 - y0) and residual degrees of
    # freedom are T-2 = 0, so the within-trajectory variance is UNIDENTIFIED.
    # That, not the S_xx value itself, is the design defect: you cannot separate
    # trajectory-level slope heterogeneity from residual noise, and therefore
    # cannot project to any larger T. T=4 is the smallest design that identifies
    # both. This is an identity about degrees of freedom, not a measurement.
    assert 2 - 2 == 0, "T=2 leaves no residual df"
    assert 4 - 2 == 2, "T=4 identifies the residual variance separately"


def test_a_bounded_endpoint_is_checked_for_saturation_over_its_horizon():
    """Second design-time check, from the same finding: pass_fraction is bounded
    at 1, the adaptive-frozen gap was +0.527 with the frozen arm at 0.116, and
    the gap grew +0.097 per block. It therefore saturates in ~3.7 blocks — so a
    six-block design would spend its tail in the ceiling and the linear slope it
    fits would be mis-specified exactly where the extra power was meant to go.
    """

    def blocks_to_saturation(gap: float, other_arm: float, per_block: float) -> float:
        return ((1.0 - other_arm) - gap) / per_block

    # the RULE, asserted on constructed inputs — not a snapshot of a measurement
    assert blocks_to_saturation(0.5, 0.1, 0.1) == pytest.approx(4.0)
    assert blocks_to_saturation(0.1, 0.1, 0.1) == pytest.approx(8.0)
    # a design must check its own horizon against this before registering
    assert blocks_to_saturation(0.5, 0.1, 0.1) < 6, "saturates inside a 6-block horizon"


# ── 7: the failure class the panel found still uncovered ───────────────────


def test_reported_uncertainty_respects_the_cluster_structure():
    """ANTI-PSEUDOREPLICATION — two panel legs converged on this as the missing
    test, and noted it is the failure that had just occurred in the redesign
    arithmetic: between-world heterogeneity was scaled as though it were
    residual noise.

    Construct a corpus with ICC = 1 at the world level: every slot within a
    world is identical, worlds differ. The correct SE over K worlds is
    ``sd(world values)/sqrt(K)``. Treating slots as independent would divide by
    ``sqrt(K*m)`` instead and understate it by ``sqrt(m)``.
    """
    from sibyl.research.rsi_experiment.a8_bias_gate import _world_bound

    k, m = 24, 20
    per_world = [0.0 if i % 2 else 0.4 for i in range(k)]  # ICC = 1
    mean, se = _world_bound(per_world, n_boot=4000, seed=7)

    sd = (sum((v - sum(per_world) / k) ** 2 for v in per_world) / k) ** 0.5
    cluster_se = sd / math.sqrt(k)
    naive_se = sd / math.sqrt(k * m)

    assert se == pytest.approx(cluster_se, rel=0.15), "SE must be cluster-level"
    assert se > 3 * naive_se, (
        f"SE {se:.5f} is near the slot-level {naive_se:.5f} — the clustering "
        "was averaged away, which is pseudoreplication"
    )


# ── 8: the failure class this author keeps repeating ──────────────────────


def test_no_registered_constant_is_a_literal_its_own_derivation_cannot_regenerate():
    """NUMERIC PROVENANCE.

    Three prior failures here were the same shape: a threshold whose comment
    could not regenerate it, an assumed constant doing load-bearing work, and a
    reference value treated as exact when it was an estimate. A constant that
    states a derivation must equal that derivation, checked rather than trusted.
    """
    from sibyl.research.rsi_experiment import a8_constants as C

    # each entry: (value, the derivation its documentation claims)
    derived = {
        "BIAS_BUDGET": (C.BIAS_BUDGET, C.BIAS_BUDGET_FRACTION * C.PRIMARY_SEPARATION),
    }
    for name, (value, derivation) in derived.items():
        assert value == pytest.approx(derivation), (
            f"{name} is a literal its stated derivation does not reproduce"
        )

    # and no registered value may be None in a mapping consumers index
    assert all(v is not None for v in C.A8_CONSTANTS.values())
