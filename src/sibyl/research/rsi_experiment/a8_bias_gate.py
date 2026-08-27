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

**THE ASSUMPTION THIS GATE RESTS ON.** Censoring is only partially identified:
an ineligible slot has no score, so its counterfactual pass/fail is unobserved.
The assumption-free (Manski) width on the sealed corpus is 0.094 — 19x the
budget, and NOT reducible by more worlds, because it is a logical bound rather
than a sampling one. The gate is therefore evaluated over a REGISTERED
SENSITIVITY SET, and it passes only because that set excludes the
"every ineligible slot would have passed" corner (0.059, 12x over).

That exclusion is mechanistic, not convenient: A7's ineligibility is
essentially all ``tail_floor`` — the score hit the floor — so supposing those
slots would have scored ABOVE the bar contradicts what made them ineligible. It
is also falsifiable, which is the point.

Because that assumption is load-bearing, :func:`check_g1_bias` reports the
EXCLUDED corners on every verdict, including passes. A reader must not be able
to see a pass without seeing what the exclusion bought.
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


def _stream_parts(rows: Sequence[Row], bar_m: float) -> tuple[float, float] | None:
    """``(pass rate among scored slots, ineligible fraction)`` for one stream."""
    n = len(rows)
    if not n:
        return None
    inel = sum(1 for r in rows if r["status"] in INELIGIBLE_STATUSES)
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


def check_g1_bias(
    rows: Sequence[Row],
    constants: Mapping[str, Any],
    *,
    n_boot: int = 4000,
    seed: int = 20260828,
) -> GateResult:
    """G1' — every registered corner's bias bound must sit inside the budget.

    The excluded corners are computed and reported too. They do not gate, but
    a verdict that hid them would let the registered assumption pass unseen.
    """
    bar_m = float(constants["bar_m"])
    budget = float(constants["bias_budget"])
    z = float(constants.get("bias_bound_z", 1.645))
    registered = tuple(constants["sensitivity_set"])
    excluded = tuple(constants.get("excluded_imputations", ()))

    measured: dict[str, float] = {"budget": budget}

    def bound(imp: str) -> float | None:
        vals = list(censoring_bias_per_world(rows, bar_m=bar_m, imputation=imp).values())
        if not vals:
            return None
        b, se = _world_bound(vals, z=z, n_boot=n_boot, seed=seed)
        measured[f"se:{imp}"] = se
        return b

    if not registered:
        return GateResult(
            "g1_transmitted_bias",
            False,
            "empty sensitivity set — a gate with nothing to evaluate must not report ok",
            measured,
        )

    worst_name, worst = "", -1.0
    for imp in registered:
        b = bound(imp)
        if b is None:
            return GateResult(
                "g1_transmitted_bias", False, f"no world is scorable under {imp}", measured
            )
        measured[f"bound:{imp}"] = b
        if b > worst:
            worst_name, worst = imp, b

    excl_bits = []
    for imp in excluded:
        b = bound(imp)
        if b is not None:
            measured[f"excluded:{imp}"] = b
            excl_bits.append(f"{imp}={b:.5f} ({b / budget:.1f}x budget)")

    ok = worst < budget
    detail = (
        f"worst registered corner {worst_name}={worst:.5f} vs budget {budget:.5f} "
        f"({'inside' if ok else 'OUTSIDE'}); registered set {registered}"
    )
    if excl_bits:
        detail += (
            f". EXCLUDED on mechanistic grounds, not evaluated: {'; '.join(excl_bits)} "
            "— this verdict is conditional on that exclusion"
        )
    return GateResult("g1_transmitted_bias", ok, detail, measured)


def bias_gate_power(*, budget: float, se: float, z: float = 1.645) -> float:
    """P(the bias gate passes) when the true transmitted bias is zero.

    The gate passes iff ``|mean| + z*se < budget``, so the estimate's whole
    budget to move within is ``budget - z*se``. Kept explicit because every
    previous incarnation of this gate was signed without anyone computing it.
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
    """Smallest B reaching ``target`` pass probability on a clean corpus.

    Unlike the retired differential gate, there is no irreducible floor here:
    the statistic is a bias measured against a FIXED budget rather than a
    difference from another estimate, so its SE shrinks as 1/sqrt(B) all the
    way down and B is a real lever again.
    """
    from statistics import NormalDist

    se_needed = budget / (z + NormalDist().inv_cdf(0.5 + target / 2))
    return math.ceil(reference_b * (reference_se / se_needed) ** 2)
