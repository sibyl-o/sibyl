"""G1' — gate on the TRANSMITTED BIAS, not on the differential proxy.

Operator decision, 2026-08-27, option (b); recommended by all seven panel legs
as the structurally better instrument.

Why the estimand moved. The differential-scale gate asked whether a censoring
DIFFERENTIAL reproduced an A7 measurement. Three signatures failed to find a
defensible margin for it, and the reason is structural: the differential scale
has no natural anchor, so every candidate margin had to be argued into
existence. Worse, differencing against an A7 measurement imports A7's own SE as
an IRREDUCIBLE floor — 0.0619 against a 0.0343 ceiling, a gap no corpus size
closes.

The bias scale has an anchor: the declared budget. And the quantity is directly
measurable per world, so it needs neither a transmission coefficient nor a
reference value. Both of the defects that made the previous design infeasible
disappear — not by loosening anything, but because the estimand no longer
depends on either input.

**NO IMPUTATION RESTRICTION IS WARRANTED — CORRECTED 2026-08-27.**

An earlier draft of this module excluded the "every ineligible slot would have
passed" corner, on the stated ground that ``tail_floor`` means "the score hit
the floor", so such slots could not have passed. **That is false.**
``gate.tail_floor_violation`` tests the challenger's TAIL PROBABILITY MASS
against the incumbent's, and ``a7_collector`` evaluates it BEFORE
``gate.score()`` is ever called. There is no score. It is not a score floor,
and the name is the only thing that suggested otherwise.

A slot rejected for insufficient tail mass therefore has NO established
relationship to whether its score would have exceeded the bar. The exclusion
had no warrant, and with it removed the honest bound is the sharp partial
identification interval — 0.094 on the sealed corpus, **19x the budget**.

Two further facts, both measured rather than assumed:

* the sharp interval takes OPPOSITE corners per stream (``L_own - U_null`` and
  ``U_own - L_null``); applying one imputation to BOTH streams, as the earlier
  draft did, walks a diagonal through the identified box and understates it.
* 3.5-6.4% of slots are unscored WITHOUT being ineligible (``invalid_artifact``,
  ``duplicate``, ``error``, ``abstained``) — a missingness category as large as
  the one being measured, which the earlier draft dropped from both the
  numerator and the denominator, understating the censored mass.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from typing import Any

from sibyl.research.rsi_experiment.a8_gate import INELIGIBLE_STATUSES, GateResult, Row

#: the three corners of the censoring sensitivity analysis
IMPUTATIONS = ("mar", "all_fail", "all_pass")

_CONTRAST = ("a_own", "a_null")


def _stream_parts(
    rows: Sequence[Row], bar_m: float, *, count_all_unscored: bool = False
) -> tuple[float, float] | None:
    """``(pass rate among scored slots, unobserved fraction)`` for one stream.

    ``count_all_unscored`` counts EVERY slot without a score, not merely those
    flagged ineligible. On the sealed corpus that is 3.5-6.4% versus 1.7-8.8% —
    a comparable mass, and excluding it understates the censoring.
    """
    n = len(rows)
    if not n:
        return None
    inel = (
        sum(1 for r in rows if r.get("score_s_bits") is None)
        if count_all_unscored
        else sum(1 for r in rows if r["status"] in INELIGIBLE_STATUSES)
    )
    scored = [
        r
        for r in rows
        if r["status"] not in INELIGIBLE_STATUSES and r.get("score_s_bits") is not None
    ]
    if not scored:
        return None
    passes = sum(1 for r in scored if float(r["score_s_bits"]) >= bar_m) / len(scored)
    return passes, inel / n


def _imputed_rate(p: float, inel: float, imputation: str) -> float:
    """The stream's pass rate once the censored mass is imputed."""
    if imputation == "mar":
        return p  # censored slots pass at the stream's own rate: rate unmoved
    if imputation == "all_fail":
        return p * (1 - inel)
    if imputation == "all_pass":
        return p * (1 - inel) + inel
    raise ValueError(f"unknown imputation {imputation!r}")


def censoring_bias_per_world(
    rows: Sequence[Row], *, bar_m: float, imputation: str
) -> dict[str, float]:
    """Per-world bias that censoring induces on the primary separation.

    The separation is ``pass(a_own) - pass(a_null)``. As computed it uses only
    ELIGIBLE slots; the bias is the difference between that and the separation
    once the censored mass is imputed under ``imputation``.
    """
    by_world: dict[str, dict[str, list[Row]]] = {}
    for r in rows:
        by_world.setdefault(str(r["world_block_id"]), {}).setdefault(str(r["stream"]), []).append(r)
    out: dict[str, float] = {}
    for wid, streams in by_world.items():
        parts = [_stream_parts(streams.get(s, []), bar_m) for s in _CONTRAST]
        if any(p is None for p in parts):
            continue
        (p_own, i_own), (p_null, i_null) = parts  # type: ignore[misc]
        observed = p_own - p_null
        imputed = _imputed_rate(p_own, i_own, imputation) - _imputed_rate(
            p_null, i_null, imputation
        )
        out[wid] = observed - imputed
    return out


def _world_bound(values: list[float], *, z: float, n_boot: int, seed: int) -> tuple[float, float]:
    """``(|mean| + z*SE, SE)`` from a WHOLE-WORLD bootstrap."""
    k = len(values)
    mean = sum(values) / k
    if k == 1:
        return abs(mean), 0.0
    prng = random.Random(seed)
    means = [sum(values[prng.randrange(k)] for _ in range(k)) / k for _ in range(n_boot)]
    mu = sum(means) / n_boot
    se = math.sqrt(sum((m - mu) ** 2 for m in means) / (n_boot - 1))
    return abs(mean) + z * se, se


def sharp_bias_interval_per_world(
    rows: Sequence[Row], *, bar_m: float
) -> dict[str, tuple[float, float]]:
    """The SHARP partial-identification interval for the censoring bias.

    For each stream the unobserved mass ``u`` (ineligible OR unscored-for-any-
    other-reason) bounds its pass rate in ``[p(1-u), p(1-u)+u]``. The sharp
    interval for the CONTRAST takes opposite corners:

        lo = L_own - U_null      hi = U_own - L_null

    so its width is ``u_own + u_null`` — the full identified region, not the
    diagonal an imputation applied symmetrically to both streams traces.
    """
    by_world: dict[str, dict[str, list[Row]]] = {}
    for r in rows:
        by_world.setdefault(str(r["world_block_id"]), {}).setdefault(str(r["stream"]), []).append(r)
    out: dict[str, tuple[float, float]] = {}
    for wid, streams in by_world.items():
        parts = [
            _stream_parts(streams.get(s, []), bar_m, count_all_unscored=True) for s in _CONTRAST
        ]
        if any(p is None for p in parts):
            continue
        (p_own, u_own), (p_null, u_null) = parts  # type: ignore[misc]
        observed = p_own - p_null
        lo = p_own * (1 - u_own) - (p_null * (1 - u_null) + u_null)
        hi = (p_own * (1 - u_own) + u_own) - p_null * (1 - u_null)
        out[wid] = (observed - hi, observed - lo)
    return out


def ineligibility_mix(rows: Sequence[Row]) -> dict[str, float]:
    """Runtime shares of each missingness mechanism, per stream.

    Emitted on every verdict. Panel review, unanimous: a mechanism claim must
    be a RUNTIME COUNT, not a memory of what a sealed corpus once showed.
    """
    out: dict[str, float] = {}
    for stream in _CONTRAST:
        rs = [r for r in rows if r["stream"] == stream]
        if not rs:
            continue
        n = len(rs)
        inel = sum(1 for r in rs if r["status"] in INELIGIBLE_STATUSES)
        unscored_other = sum(
            1
            for r in rs
            if r["status"] not in INELIGIBLE_STATUSES and r.get("score_s_bits") is None
        )
        out[f"inel_share:{stream}"] = inel / n
        out[f"unscored_other_share:{stream}"] = unscored_other / n
        if inel:
            out[f"tail_floor_of_inel:{stream}"] = (
                sum(1 for r in rs if r["status"] == "ineligible_tail_floor") / inel
            )
    return out


def check_g1_bias(
    rows: Sequence[Row],
    constants: Mapping[str, Any],
    *,
    n_boot: int = 4000,
    seed: int = 20260828,
) -> GateResult:
    """G1' — the SHARP identified bias interval must sit inside the budget.

    The gate is the partial-identification bound, not an imputation. An earlier
    draft gated on a chosen imputation and excluded the inconvenient corner on
    a mechanism that turned out not to exist (see the module docstring); the
    only honest bound when no restriction is warranted is the sharp interval.

    The corner imputations are still computed and reported as DIAGNOSTICS, so a
    reader can see what any given assumption would have bought — but none of
    them gates, because none of them is licensed.
    """
    bar_m = float(constants["bar_m"])
    budget = float(constants["bias_budget"])
    z = float(constants.get("bias_bound_z", 1.645))

    measured: dict[str, float] = {"budget": budget}
    measured.update(ineligibility_mix(rows))

    intervals = sharp_bias_interval_per_world(rows, bar_m=bar_m)
    if not intervals:
        return GateResult(
            "g1_transmitted_bias", False, "no world carries both streams scorably", measured
        )

    lo_b, lo_se = _world_bound([v[0] for v in intervals.values()], z=z, n_boot=n_boot, seed=seed)
    hi_b, hi_se = _world_bound([v[1] for v in intervals.values()], z=z, n_boot=n_boot, seed=seed)
    worst = max(lo_b, hi_b)
    measured |= {
        "sharp_lo_bound": lo_b,
        "sharp_hi_bound": hi_b,
        "sharp_lo_se": lo_se,
        "sharp_hi_se": hi_se,
        "worst_bound": worst,
        "worst_over_budget": worst / budget if budget else float("inf"),
        "worlds": float(len(intervals)),
    }

    diag = []
    for imp in IMPUTATIONS:
        vals = list(censoring_bias_per_world(rows, bar_m=bar_m, imputation=imp).values())
        if vals:
            b, _ = _world_bound(vals, z=z, n_boot=n_boot, seed=seed)
            measured[f"diagnostic:{imp}"] = b
            diag.append(f"{imp}={b:.5f}")

    ok = worst < budget
    detail = (
        f"sharp identified bias bound {worst:.5f} vs budget {budget:.5f} "
        f"({worst / budget:.1f}x) — {'inside' if ok else 'OUTSIDE'}. "
        f"Interval [{lo_b:+.5f}, {hi_b:+.5f}] over {len(intervals)} worlds. "
        f"DIAGNOSTIC imputations (none gates, none is licensed): {'; '.join(diag)}"
    )
    return GateResult("g1_transmitted_bias", ok, detail, measured)


def bias_gate_power(*, budget: float, se: float, z: float = 1.645) -> float:
    """P(the gate passes) when the true bias is zero, given only sampling noise.

    Applies ONLY to the sampling component. It cannot rescue a bound whose
    POINT estimate already exceeds the budget: a partial-identification width
    is a logical bound, and no amount of data shrinks it.
    """
    from statistics import NormalDist

    slack = budget - z * se
    if se <= 0:
        return 1.0 if slack > 0 else 0.0
    if slack <= 0:
        return 0.0
    n = NormalDist()
    return n.cdf(slack / se) - n.cdf(-slack / se)


def worlds_needed_for_power(
    *, budget: float, reference_se: float, reference_b: int, target: float, z: float = 1.645
) -> int:
    """Smallest B reaching ``target``, IF the point estimate were zero.

    Returned for reporting only. Check :func:`identified_width_exceeds_budget`
    first — when the identified width already exceeds the budget this number is
    meaningless, because B moves the SE and not the width.
    """
    from statistics import NormalDist

    se_needed = budget / (z + NormalDist().inv_cdf(0.5 + target / 2))
    return math.ceil(reference_b * (reference_se / se_needed) ** 2)
