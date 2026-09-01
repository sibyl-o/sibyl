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
) -> tuple[float, float, str]:
    """``(pass rate among observed slots, unobserved fraction, state)``.

    The partition is EXHAUSTIVE by construction: a slot is observed iff it is
    ``gated_scored`` with a score, and unobserved otherwise, so
    ``observed + unobserved == n`` exactly. Panel review found the previous
    version counted the numerator and denominator under different filters, so a
    slot could fall into neither and the fractions silently failed to close.

    ``state`` distinguishes three cases the caller MUST treat differently:
      ``ok``            — some slots observed
      ``all_unscored``  — slots present, none observed: the rate is
                          unidentified in [0, 1], which WIDENS the bound
      ``absent``        — no slots at all: a structural defect, not a
                          measurement, and the gate fails closed on it
    """
    n = len(rows)
    if not n:
        return 0.0, 1.0, "absent"
    observed = [
        r for r in rows if r["status"] == "gated_scored" and r.get("score_s_bits") is not None
    ]
    unobserved = n - len(observed)
    if not observed:
        return 0.0, 1.0, "all_unscored"
    passes = sum(1 for r in observed if float(r["score_s_bits"]) >= bar_m) / len(observed)
    return passes, (unobserved / n if count_all_unscored else _inel_frac(rows)), "ok"


def _inel_frac(rows: Sequence[Row]) -> float:
    return sum(1 for r in rows if r["status"] in INELIGIBLE_STATUSES) / len(rows)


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
        if any(p[2] != "ok" for p in parts):
            continue
        (p_own, i_own, _), (p_null, i_null, _) = parts
        observed = p_own - p_null
        imputed = _imputed_rate(p_own, i_own, imputation) - _imputed_rate(
            p_null, i_null, imputation
        )
        out[wid] = observed - imputed
    return out


def _world_bound(values: list[float], *, n_boot: int, seed: int) -> tuple[float, float]:
    """``(mean, SE)`` from a WHOLE-WORLD bootstrap — the STATISTIC only.

    An earlier version folded ``abs()`` and the confidence margin in here and
    returned a magnitude. The caller then printed two magnitudes as if they
    were interval endpoints, so a genuinely negative lower limit was published
    as positive. Keeping the statistic and the margin separate makes that
    unrepresentable.
    """
    k = len(values)
    mean = sum(values) / k
    if k == 1:
        return mean, 0.0
    prng = random.Random(seed)
    means = [sum(values[prng.randrange(k)] for _ in range(k)) / k for _ in range(n_boot)]
    mu = sum(means) / n_boot
    se = math.sqrt(sum((m - mu) ** 2 for m in means) / (n_boot - 1))
    return mean, se


def sharp_bias_interval_per_world(
    rows: Sequence[Row], *, bar_m: float
) -> tuple[dict[str, tuple[float, float]], dict[str, list[str]]]:
    """The SHARP partial-identification interval, plus a world census.

    Returns ``(intervals, census)`` where census records which worlds were
    ``included`` / ``all_unscored`` / ``absent``.

    A stream with slots but no scores is NOT dropped: its pass rate is
    unidentified in [0, 1] and the world enters at full width. Dropping it
    would be a false-PASS path — a corpus could become LESS observed and
    simultaneously report a TIGHTER bound, because its least informative worlds
    disappeared. A stream with no slots at all is a structural defect and is
    reported for the caller to fail closed on.
    """
    by_world: dict[str, dict[str, list[Row]]] = {}
    for r in rows:
        by_world.setdefault(str(r["world_block_id"]), {}).setdefault(str(r["stream"]), []).append(r)
    out: dict[str, tuple[float, float]] = {}
    census: dict[str, list[str]] = {"included": [], "all_unscored": [], "absent": []}
    for wid, streams in by_world.items():
        parts = [
            _stream_parts(streams.get(s, []), bar_m, count_all_unscored=True) for s in _CONTRAST
        ]
        if any(p[2] == "absent" for p in parts):
            census["absent"].append(wid)
            continue
        if any(p[2] == "all_unscored" for p in parts):
            census["all_unscored"].append(wid)
        else:
            census["included"].append(wid)
        (p_own, u_own, s_own), (p_null, u_null, s_null) = parts

        # an unidentified stream contributes its full [0, 1] range
        def _band(p: float, u: float, state: str) -> tuple[float, float]:
            # an unidentified stream contributes its full [0, 1] range
            return (0.0, 1.0) if state != "ok" else (p * (1 - u), p * (1 - u) + u)

        lo_own, hi_own = _band(p_own, u_own, s_own)
        lo_null, hi_null = _band(p_null, u_null, s_null)
        observed = (p_own if s_own == "ok" else 0.0) - (p_null if s_null == "ok" else 0.0)
        out[wid] = (observed - (hi_own - lo_null), observed - (lo_own - hi_null))
    return out, census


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


#: ``_world_bound`` divides by ``n_boot - 1``, so 2 is the smallest value that
#: yields an SE at all.
_MIN_N_BOOT = 2


def _registered_int(constants: Mapping[str, Any], key: str, *, minimum: int) -> int:
    """The registered value, or a loud failure. There is NO fallback, by design.

    An earlier draft of this fix kept module-level ``_DEFAULT_N_BOOT``/
    ``_DEFAULT_SEED`` for mappings that omit the keys. Panel review showed that
    merely RELOCATED #2031 rather than closing it: with the keys dropped from
    the registration, production resolved to the same hard-coded numbers, the
    sealed corpus still returned 0.221116, the recompute still exited 0, and the
    new binding tests still passed — because they INJECT the keys. Measured, not
    argued: with and without the keys the bound was identical to nine decimals.
    A duplicate that is correct by coincidence and watched by nothing is the
    exact shape of the original defect. So a missing key is now a ``KeyError``,
    matching ``constants["bar_m"]`` and ``constants["bias_budget"]`` above —
    this module's own convention for a registered value.

    Validation is likewise a consequence of binding rather than defensive
    habit. While these came from keyword defaults only a programmer could set, a
    bad one was barely reachable; now they come from a mapping a scientist
    edits, so binding necessarily widened the blast radius of a wrong entry —
    and the failure was silent in the worst direction: a negative
    ``bootstrap_draws`` made ``_world_bound`` iterate an empty range, giving
    mean 0.0 and **SE exactly 0.0**, so the gate returned a bound with NO
    uncertainty margin. Tighter. Easier to pass. Measured: ``-5`` returned
    0.2125 with no error raised.

    ``bool`` is rejected explicitly because ``isinstance(True, int)`` is True in
    Python and ``int(True)`` is 1 — which for ``n_boot`` is a ZeroDivisionError
    two frames from anything naming the offending key.
    """
    value = constants[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(
            f"{key!r} must be an int, got {type(value).__name__} {value!r}. "
            "A registered parameter is not coerced: a silently truncated float "
            "or a parsed string would change the measurement with nothing to review."
        )
    if value < minimum:
        raise ValueError(f"{key!r} must be >= {minimum}, got {value}")
    return value


def check_g1_bias(rows: Sequence[Row], constants: Mapping[str, Any]) -> GateResult:
    """G1' — the SHARP identified bias interval must sit inside the budget.

    The gate is the partial-identification bound, not an imputation. The corner
    imputations are computed and reported as DIAGNOSTICS; none gates, because
    none is licensed.

    The bootstrap draw count and seed come from ``constants`` and NOWHERE else.
    Until #2031 they were keyword defaults (4000 / 20260828), so
    ``bootstrap_draws``/``bootstrap_seed`` — values written into a
    PRE-REGISTRATION precisely so they would bind the analysis — were read by
    nothing. Editing the registration moved no number; editing the defaults
    would have moved every future number with no registration edit and nothing
    to review. That is exactly backwards, and the registered values were correct
    only by coincidence, being equal to the defaults.

    There is deliberately NO ``n_boot``/``seed`` parameter. An earlier draft kept
    them as an override "seam", justified as necessary because every test passes
    a smaller draw count for speed. Panel review was near-unanimous that this was
    self-serving, and it was: the tests do not need a SIGNATURE seam, because the
    mapping is already the seam — pass ``dict(CONSTS, bootstrap_draws=200)`` and
    the run is both fast and auditable, since the mapping is the object the
    registration lives in. Keeping the parameter would have left a bypass in the
    production signature of a pre-registered gate, which is a loophole however it
    is described. Binding is now STRUCTURAL: a caller cannot deviate from the
    registration without editing a registration.

    The resolved pair is recorded in ``measured`` so every result states what
    actually ran, rather than leaving it to be inferred from a call site.
    """
    bar_m = float(constants["bar_m"])
    budget = float(constants["bias_budget"])
    z = float(constants.get("bias_bound_z", 1.96))
    n_boot = _registered_int(constants, "bootstrap_draws", minimum=_MIN_N_BOOT)
    # a seed may legitimately be 0; only its TYPE is constrained
    seed = _registered_int(constants, "bootstrap_seed", minimum=0)

    # record WHAT RAN. A call site can lie about the parameters (this module's
    # own recompute script used to, before #2031); a resolved value in the
    # result cannot.
    measured: dict[str, float] = {
        "budget": budget,
        "resolved_n_boot": float(n_boot),
        "resolved_seed": float(seed),
    }
    measured.update(ineligibility_mix(rows))

    intervals, census = sharp_bias_interval_per_world(rows, bar_m=bar_m)
    measured |= {
        "worlds_included": float(len(census["included"])),
        "worlds_all_unscored": float(len(census["all_unscored"])),
        "worlds_absent": float(len(census["absent"])),
    }
    if census["absent"]:
        return GateResult(
            "g1_transmitted_bias",
            False,
            f"{len(census['absent'])} world(s) are MISSING a contrast stream entirely "
            f"({sorted(census['absent'])[:5]}). That is a structural defect in corpus "
            "construction, not a measurement, and the gate fails closed on it.",
            measured,
        )
    if not intervals:
        return GateResult("g1_transmitted_bias", False, "no world carries both streams", measured)

    lo_mean, lo_se = _world_bound([v[0] for v in intervals.values()], n_boot=n_boot, seed=seed)
    hi_mean, hi_se = _world_bound([v[1] for v in intervals.values()], n_boot=n_boot, seed=seed)
    # margins applied OUTWARD, so the reported interval is a real interval with
    # its signs intact; the verdict then uses its largest magnitude
    lo = lo_mean - z * lo_se
    hi = hi_mean + z * hi_se
    worst = max(abs(lo), abs(hi))
    measured |= {
        "sharp_lo": lo,
        "sharp_hi": hi,
        "sharp_lo_mean": lo_mean,
        "sharp_hi_mean": hi_mean,
        "sharp_lo_se": lo_se,
        "sharp_hi_se": hi_se,
        "worst_bound": worst,
        "worst_over_budget": worst / budget if budget else float("inf"),
        "z": z,
        "worlds": float(len(intervals)),
    }

    diag = []
    for imp in IMPUTATIONS:
        vals = list(censoring_bias_per_world(rows, bar_m=bar_m, imputation=imp).values())
        if vals:
            m, se = _world_bound(vals, n_boot=n_boot, seed=seed)
            b = abs(m) + z * se
            measured[f"diagnostic:{imp}"] = b
            diag.append(f"{imp}={b:.5f}")

    ok = worst < budget
    n_unid = len(census["all_unscored"])
    unid = f", {n_unid} at full width (stream wholly unscored)" if n_unid else ""
    detail = (
        f"sharp identified bias bound {worst:.5f} vs budget {budget:.5f} "
        f"({worst / budget:.1f}x) — {'inside' if ok else 'OUTSIDE'}. "
        f"Interval [{lo:+.5f}, {hi:+.5f}] over {len(intervals)} worlds{unid}. "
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
