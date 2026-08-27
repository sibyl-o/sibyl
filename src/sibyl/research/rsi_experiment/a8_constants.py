"""A8 re-gate registered constants — bias-scale estimand.

Pre-registration: ``docs/preregistration/2026-08-27-a8-regate-preregistration.md``.

The differential-scale gate is RETIRED (operator decision 2026-08-27, option
(b); all seven panel legs recommended it). Its parameters are not carried
forward, and its machinery was deleted rather than left importable.

Why this one resolves where three signatures did not. The differential scale
had no natural anchor, so every candidate margin had to be argued into being,
and differencing against an A7 measurement imported A7's own SE as an
irreducible floor no corpus size could reach below. The bias scale is anchored
by the declared budget and is measured directly per world, so it needs neither
a transmission coefficient nor a reference value. Both blockers vanish because
the estimand no longer depends on either.

Every number below is measured on the sealed A7 corpus or derived from a
declared requirement. None was chosen because the observed data would clear it.

⚠ THE ONE ASSUMPTION, STATED PLAINLY. Censoring is only partially identified.
The assumption-free width is 0.094 — 19x the budget, and NOT shrinkable by more
worlds. The gate passes only because ``EXCLUDED_IMPUTATIONS`` removes the
"every ineligible slot would have passed" corner (0.059, 12x over). That
exclusion is mechanistic: A7's ineligibility is essentially all ``tail_floor``,
so supposing those slots would have scored ABOVE the bar contradicts what made
them ineligible. It is the load-bearing claim in this registration and needs an
operator signature on that basis, not on the arithmetic.
"""

from __future__ import annotations

from types import MappingProxyType

from sibyl.research.rsi_experiment.a8_bias_gate import (
    bias_gate_power,
    worlds_needed_for_power,
)

# ---- measured on the sealed A7 corpus (185 paired worlds of 192) ----------

#: measurement bar, alpha_pass = 0.10
BAR_M = -0.011316

#: primary separation the budget is a fraction of
PRIMARY_SEPARATION = 0.4931

#: world-level bootstrap SE of the transmitted bias, at B = 192
REFERENCE_BIAS_SE = 0.001728
REFERENCE_B = 192

# ---- declared requirements ------------------------------------------------

#: largest immaterial bias, as a FRACTION of the separation. The absolute
#: budget is DERIVED, so a stated percentage can never drift from the number
#: used — the defect panel review found in the previous draft.
BIAS_BUDGET_FRACTION = 0.01
BIAS_BUDGET = BIAS_BUDGET_FRACTION * PRIMARY_SEPARATION  # 0.004931

#: a defect-free corpus must clear the gate at least this often
MIN_PASS_PROBABILITY = 0.85

#: one-sided 95% bound on |bias|
BIAS_BOUND_Z = 1.645

#: the censoring corners the gate EVALUATES
SENSITIVITY_SET = ("mar", "all_fail")

#: the corner the gate EXCLUDES, on the mechanistic grounds in the docstring.
#: Reported on every verdict, including passes, so the exclusion is never
#: invisible to a reader.
EXCLUDED_IMPUTATIONS = ("all_pass",)

#: DERIVED, not chosen: the smallest B reaching MIN_PASS_PROBABILITY.
B_WORLDS = worlds_needed_for_power(
    budget=BIAS_BUDGET,
    reference_se=REFERENCE_BIAS_SE,
    reference_b=REFERENCE_B,
    target=MIN_PASS_PROBABILITY,
    z=BIAS_BOUND_Z,
)

A8_CONSTANTS: MappingProxyType = MappingProxyType(
    {
        "bar_m": BAR_M,
        "bias_budget": BIAS_BUDGET,
        "bias_budget_fraction": BIAS_BUDGET_FRACTION,
        "primary_separation": PRIMARY_SEPARATION,
        "bias_bound_z": BIAS_BOUND_Z,
        "sensitivity_set": SENSITIVITY_SET,
        "excluded_imputations": EXCLUDED_IMPUTATIONS,
        "min_pass_probability": MIN_PASS_PROBABILITY,
        "reference_bias_se": REFERENCE_BIAS_SE,
        "reference_b": REFERENCE_B,
        "b_worlds": B_WORLDS,
        # ---- carried unchanged ----
        "g2_band": 0.020,
        "f_baseline_rate": 0.0216,
        "block_slots": 20,
        "streams": ("f", "a_own", "a_null"),
        "alpha_pass": 0.10,
        "bootstrap_seed": 20260828,
        "bootstrap_draws": 4000,
    }
)


def registered_power() -> float:
    """Pass probability on a defect-free corpus at the registered B."""
    se = REFERENCE_BIAS_SE * (REFERENCE_B / B_WORLDS) ** 0.5
    return bias_gate_power(budget=BIAS_BUDGET, se=se, z=BIAS_BOUND_Z)
