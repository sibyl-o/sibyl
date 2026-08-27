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

from sibyl.research.rsi_experiment.a8_gate import margin_window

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

#: DECLARED: the largest bias on the primary separation (0.4931) that this
#: programme treats as immaterial. 1% — an order of magnitude tighter than the
#: 8% worst-case bound the document previously accepted. Declared as a
#: scientific claim, independent of what any margin happens to yield.
BIAS_BUDGET = 0.010

#: MEASURED: bias transmitted to the separation per unit of differential
#: shift — 0.0023 of bias at a 0.040 shift, on the sealed A7 corpus.
TRANSMISSION_POINT = 0.0023 / 0.040

#: ⚠ PENDING MEASUREMENT — the one number below that is still assumed.
#: The transmission coefficient is ESTIMATED, so the materiality ceiling must
#: use its upper bound, not its point estimate (censoring correlation
#: r = +0.0675 carries roughly +/-0.072 at 192 worlds). 2.5x is a placeholder
#: standing in for that bound. It must be measured on the sealed corpus — a
#: free, CPU-only computation — BEFORE signature, because the window it
#: produces is narrow enough that the real value could close it, and an empty
#: window is a legitimate "raise B" answer rather than a licence to widen.
TRANSMISSION_UPPER_MULTIPLE = 2.5

DELTA_G1, DELTA_MIN, DELTA_MAX = margin_window(
    se=REFERENCE_SE * (REFERENCE_B / B_WORLDS) ** 0.5,
    target_power=MIN_PASS_PROBABILITY,
    bias_budget=BIAS_BUDGET,
    transmission_upper=TRANSMISSION_POINT * TRANSMISSION_UPPER_MULTIPLE,
)

A8_CONSTANTS: MappingProxyType = MappingProxyType(
    {
        # ---- G1 ----
        "delta_g1": DELTA_G1,
        "expected_differential": 0.07604,  # measured, A7 §6.1
        "reference_se": REFERENCE_SE,
        "reference_b": REFERENCE_B,
        "min_pass_probability": MIN_PASS_PROBABILITY,
        "delta_min": DELTA_MIN,
        "delta_max": DELTA_MAX,
        "bias_budget": BIAS_BUDGET,
        "transmission_point": TRANSMISSION_POINT,
        "transmission_upper_multiple": TRANSMISSION_UPPER_MULTIPLE,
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
