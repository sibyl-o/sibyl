"""A8 re-gate frozen constants.

Pre-registration: ``docs/preregistration/2026-08-27-a8-regate-preregistration.md``.

⚠ ``delta_g1`` HERE SUPERSEDES THE 0.040 IN THE SIGNED DOCUMENT, AND NEEDS AN
OPERATOR RE-SIGNATURE BEFORE COLLECTION STARTS.

The document is signed at ``delta_g1 = 0.040, B = 192``. That pair does not
work: at B = 192 the world-level bootstrap 95% half-width is 0.0357, so an
equivalence test passes only when the point estimate lands within 0.0043 of
its pre-registered value — about **19% of the time on a corpus with no defect
at all**. The gate it replaces was thrown out (forensic F1) for false-failing
37% of the time; 81% is worse, in the same direction, for the same reason.

The response is not another hand-picked number. ``delta_g1`` is now COMPUTED:
the smallest margin on a 0.005 grid that reaches ``min_pass_probability`` at
the registered ``b_worlds``. Both inputs are stated requirements, so the
margin has no discretion left in it, and :func:`a8_gate.verify_registered_power`
refuses the module at import-time-adjacent call sites if the pair ever drifts
back below the floor.

``b_worlds = 192`` is retained: the operator chose the 1x corpus deliberately
over 3.2x on cost. Holding B and computing the margin keeps that choice intact
and puts the whole correction on the axis that costs nothing.
"""

from __future__ import annotations

from types import MappingProxyType

from sibyl.research.rsi_experiment.a8_gate import smallest_margin_for_power

#: world-level bootstrap SE of the G1 statistic, MEASURED on the sealed A7
#: corpus at B = 192 (95% CI [+0.04115, +0.11250] -> half-width 0.03567).
#: A planning input only: critical values freeze before the A8 corpus exists.
REFERENCE_SE = 0.03567 / 1.96
REFERENCE_B = 192

#: the stated requirement: a defect-free corpus must clear G1 at least this
#: often. Set against the 0.63 the replaced split-half achieved — the new gate
#: has to be better than the one the forensic condemned, not merely different.
MIN_PASS_PROBABILITY = 0.85

B_WORLDS = 192

DELTA_G1 = smallest_margin_for_power(
    se=REFERENCE_SE * (REFERENCE_B / B_WORLDS) ** 0.5, target=MIN_PASS_PROBABILITY
)

A8_CONSTANTS: MappingProxyType = MappingProxyType(
    {
        # ---- G1 ----
        "delta_g1": DELTA_G1,
        "expected_differential": 0.07604,  # measured, A7 §6.1
        "reference_se": REFERENCE_SE,
        "reference_b": REFERENCE_B,
        "min_pass_probability": MIN_PASS_PROBABILITY,
        # ---- G2 ----
        "g2_band": 0.020,  # §6.2, from bar_M sensitivity; unchanged
        "f_baseline_rate": 0.0216,  # measured, A7
        # ---- design ----
        "b_worlds": B_WORLDS,
        "block_slots": 20,  # m; structural (§6.3), not a lever
        "streams": ("f", "a_own", "a_null"),
        "alpha_pass": 0.10,
        "bootstrap_seed": 20260828,
        "bootstrap_draws": 4000,
    }
)
