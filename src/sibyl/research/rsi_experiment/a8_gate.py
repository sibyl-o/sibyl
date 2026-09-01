"""A8 re-gate instrument — G1/G2/G3.

Pre-registration: ``docs/preregistration/2026-08-27-a8-regate-preregistration.md``.

Replaces the A7 split-half composition gate, which the 2026-08-26 forensic
classified F1 (tolerance mis-specification): it derived a 0.030 tolerance from
item-level binomial assumptions in a design with ICC 0.66 and design effect
13.6, and therefore false-failed a clean corpus ~37% of the time.

Two properties are structural here, because their absence is what broke A7:

* **the world is the resampling unit.** Every interval in this module comes
  from :func:`world_bootstrap_ci`, which resamples whole ``world_block_id``
  clusters. Nothing resamples rows.
* **G1 is RETIRED.** The differential-scale gate lived here and is gone —
  superseded 2026-08-27 by :mod:`a8_bias_gate`, which gates the transmitted
  bias directly. Its margin machinery (``margin_window``,
  ``verify_registered_power``, ``check_g1``) was DELETED rather than left
  importable: this document's own worst defect was a superseded parameter
  surviving alongside its replacement, and a superseded *estimand* left in the
  codebase is the same trap with a larger blast radius. The history is in git
  and in the pre-registration.

Every result carries its raw ``measured`` values alongside the verdict, per the
``doctor/probe.py`` contract — a gate that reports a conclusion without the
numbers it divided cannot be audited.
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from statistics import NormalDist
from typing import Any

_NORM = NormalDist()

#: statuses that count as ineligible for the composition statistics
INELIGIBLE_STATUSES = frozenset(
    {"ineligible_identity", "ineligible_tail_floor", "ineligible_proximity"}
)

Row = Mapping[str, Any]


class PowerFloorError(RuntimeError):
    """A registered (delta, B) pair cannot clear its own noise floor.

    Raised by :func:`verify_registered_power`. Three successive signatures of
    this pre-registration carried a pair that would false-fail a defect-free
    corpus; this is the ratchet that refuses a fourth.
    """


@dataclass(frozen=True)
class GateResult:
    name: str
    ok: bool
    detail: str
    measured: Mapping[str, float] = field(default_factory=dict)


# ------------------------------------------------------------------ helpers


def _worlds(rows: Sequence[Row], stream: str) -> dict[str, list[Row]]:
    out: dict[str, list[Row]] = defaultdict(list)
    for r in rows:
        if r["stream"] == stream:
            out[str(r["world_block_id"])].append(r)
    return dict(out)


def world_ineligible_rates(rows: Sequence[Row], stream: str) -> dict[str, float]:
    """Per-world ineligible rate for one stream."""
    return {
        w: sum(r["status"] in INELIGIBLE_STATUSES for r in rs) / len(rs)
        for w, rs in _worlds(rows, stream).items()
        if rs
    }


def paired_world_differential(
    rows: Sequence[Row], stream_a: str, stream_b: str
) -> tuple[dict[str, float], list[str]]:
    """``rate(stream_a) - rate(stream_b)`` within each world.

    Only worlds carrying BOTH streams are paired. An unpaired world has no
    within-world contrast, and silently treating it as one would reintroduce
    the between-world variance this statistic exists to cancel.

    Returns ``(paired, dropped)``. The dropped set is RETURNED, not discarded:
    panel review flagged the silent drop as CRITICAL, and rightly — systematic
    unpairing is itself a candidate defect (if the generator lost ``a_null`` on
    exactly the hardest worlds, dropping them is survivorship bias), and the
    registered power is scaled to a world count that silent dropping would
    quietly invalidate.
    """
    a, b = world_ineligible_rates(rows, stream_a), world_ineligible_rates(rows, stream_b)
    paired = {w: a[w] - b[w] for w in sorted(a.keys() & b.keys())}
    return paired, sorted(a.keys() ^ b.keys())


def world_bootstrap_ci(
    per_world: Mapping[str, float],
    *,
    n_boot: int = 4000,
    seed: int = 20260828,
    alpha: float,
) -> tuple[float, float]:
    """CI for the mean, resampling WHOLE WORLDS with replacement.

    ``alpha`` has NO DEFAULT. It carried ``0.05`` until #2041, and that default
    is the whole mechanism of the defect: ``_equivalence_result`` omitted the
    argument, so this value silently won over the registered
    ``alpha_pass = 0.10``. Requiring it one layer up would have left the
    mechanism intact one layer down — a default holding a value that DISAGREES
    with the registration, sitting directly underneath the registered flow, is
    the defect class rather than a convenience.

    The cluster is the unit. Resampling rows here would average between-world
    variance away and report an interval far narrower than the design supports
    — the exact arithmetic that produced A7's terminal verdict.

    The interval is ``mean ± z·SE_boot``, NOT a naive percentile interval.
    Panel review (Gemini, Mistral, GLM convergent): a percentile cluster
    bootstrap at this B under-covers, and under-coverage is *anti-conservative*
    for an equivalence test — a too-narrow interval fits inside ±δ more easily,
    handing passes to biased corpora. It also makes the decision rule disagree
    with :func:`equivalence_pass_probability`, which assumes a symmetric
    normal interval; a power model that does not describe the decision cannot
    calibrate it. Both defects close with one change.
    """
    values = list(per_world.values())
    if not values:
        raise ValueError("world_bootstrap_ci: no worlds")
    if len(values) == 1:
        return values[0], values[0]
    prng = random.Random(seed)
    n = len(values)
    means = [sum(values[prng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot)]
    centre = sum(values) / n
    mu = sum(means) / n_boot
    se_boot = math.sqrt(sum((m - mu) ** 2 for m in means) / (n_boot - 1))
    z = _NORM.inv_cdf(1 - alpha / 2)
    return centre - z * se_boot, centre + z * se_boot


# ------------------------------------------------------------ power ratchet


def equivalence_pass_probability(
    *, delta: float, se: float, true_shift: float = 0.0, z: float = 1.96
) -> float:
    """P(an equivalence test passes) given the margin and the standard error.

    A two-one-sided-tests gate passes iff the whole CI lies inside ±delta, i.e.
    ``|estimate| + z*se < delta``. The slack ``delta - z*se`` is therefore the
    entire budget the point estimate has to move within — which is why a
    margin merely *equal to* the interval half-width yields ~zero power, and
    why a margin only slightly wider than it still yields very little.
    """
    if se <= 0:
        return 1.0 if abs(true_shift) < delta else 0.0
    slack = delta - z * se
    if slack <= 0:
        return 0.0
    return _NORM.cdf((slack - true_shift) / se) - _NORM.cdf((-slack - true_shift) / se)


def operating_curve(
    *, delta: float, se: float, z: float = 1.96, points: int = 5
) -> list[tuple[float, float]]:
    """Pass probability across the equivalence region, not just at its centre.

    The headline power number is the value at a true shift of ZERO, which is
    the MAXIMUM of a TOST curve — it falls to roughly the test level at the
    boundary. Reporting only the peak overstates the instrument, so the gate
    report carries the whole curve.
    """
    return [
        (t, equivalence_pass_probability(delta=delta, se=se, true_shift=t, z=z))
        for t in (i * delta / (points - 1) for i in range(points))
    ]


# ------------------------------------------------------------------------ G2


def _equivalence_result(
    name: str,
    per_world: Mapping[str, float],
    *,
    expected: float,
    margin: float,
    alpha: float,
    n_boot: int,
    seed: int,
    detail_noun: str,
) -> GateResult:
    """``alpha`` is REQUIRED, deliberately — there is no default to fall back to.

    Until #2041 this function omitted ``alpha`` entirely, so
    ``world_bootstrap_ci``'s own default of 0.05 won and the registered
    ``alpha_pass = 0.10`` was read by nothing. The code was STRICTER than the
    document it claimed to implement (z=1.960 vs 1.645) — the conservative
    direction, and therefore the easy kind of wrong to leave alone.

    It was resolved in favour of the REGISTRATION, not the code. Under B3's
    ``defect-free pass >= 0.85`` bar a design stays viable while
    ``SE <= m/(z + 1.4396)``: 0.005883 at alpha=0.05 against 0.006484 at 0.10,
    so the registered value tolerates ~10% more noise; equivalently
    alpha=0.05 needs 1.21x AS MANY worlds (1.102^2), i.e. 0.10 needs ~18%
    fewer. The direction of the risk agrees — G2 exists to detect the
    generator drifting off-spec, and in the low-rate regime this gate lives in
    (p ~ 0.02) a higher ineligible rate means a larger binomial SE — that is
    exactly where alpha=0.05 fails B3 first. (Only in that regime: past p=0.5
    a higher rate REDUCES variance, and the whole-world SE also depends on
    cross-world heterogeneity, not the mean alone.)

    Saturated power at the pilot rate (1.000000 either way) argued for neither;
    reading it as a tie-break toward the code's own value was the mistake this
    docstring exists to record.

    A no-default parameter is the point: a default here is what let the
    registration go unread for the life of the document.
    """
    observed = sum(per_world.values()) / len(per_world)
    lo, hi = world_bootstrap_ci(
        {w: v - expected for w, v in per_world.items()}, n_boot=n_boot, seed=seed, alpha=alpha
    )
    ok = lo > -margin and hi < margin
    return GateResult(
        name=name,
        ok=ok,
        detail=(
            f"{detail_noun} {observed:+.5f} vs expected {expected:+.5f}; shift "
            f"{observed - expected:+.5f}, world-bootstrap CI [{lo:+.5f}, {hi:+.5f}] "
            f"{'inside' if ok else 'NOT inside'} ±{margin}"
        ),
        measured={
            "observed": observed,
            "expected": expected,
            "shift": observed - expected,
            "ci_lo": lo,
            "ci_hi": hi,
            "margin": margin,
            # Record WHICH alpha ran. For a parameter whose entire history is
            # "the registered value was read by nothing", an emitted result
            # that cannot say what it used is not auditable from the artifact.
            "alpha": alpha,
            "worlds": float(len(per_world)),
        },
    )


def check_g2(
    rows: Sequence[Row],
    constants: Mapping[str, Any],
    *,
    baseline_rate: float,
    n_boot: int = 4000,
    seed: int = 20260828,
) -> GateResult:
    """G2 — location check on the f-stream ineligible rate.

    Detects the generator running off-spec (config/prompt/model change). Uses
    the whole corpus once rather than differencing two noisy halves.
    """
    rates = world_ineligible_rates(rows, "f")
    if not rates:
        return GateResult("g2_location", False, "no f-stream rows")
    res = _equivalence_result(
        "g2_location",
        rates,
        expected=baseline_rate,
        margin=float(constants["g2_band"]),
        # HARD lookup, no `.get` fallback: a missing registered alpha must be a
        # loud KeyError, matching `constants["g2_band"]` on the line above. A
        # fallback holding the same value is how #2031 hid, and how #2040's
        # first draft relocated that defect rather than removing it.
        alpha=float(constants["alpha_pass"]),
        n_boot=n_boot,
        seed=seed,
        detail_noun="f-stream ineligible rate",
    )
    return GateResult(
        res.name, res.ok, res.detail, dict(res.measured) | {"rate": res.measured["observed"]}
    )


# ------------------------------------------------------------------------ G3


def structural_audits(
    rows: Sequence[Row],
    constants: Mapping[str, Any],
    *,
    chain_audit: Any | None = None,
) -> list[GateResult]:
    """The G3 audits that depend on NOTHING the registration cannot supply.

    Split out of :func:`check_g3` for blocker **B4**
    (``docs/preregistration/2026-08-31-a8-registration-blockers.md``): a check
    must not require a quantity its own registration cannot provide. G3's
    ``world_count_floor`` needs ``b_worlds``, and no B is registrable for A8 —
    the identified width equals total contrast-stream missingness and carries no
    sample-size term, so ``B_WORLDS`` is None and the key is deliberately absent
    from ``A8_CONSTANTS``. The consequence was that ``check_g3(rows,
    A8_CONSTANTS)`` raised ``KeyError('b_worlds')``: it could not run against
    the registration it was written for.

    These audits are exact, free, and answer questions about how the CORPUS was
    built — uniqueness, completeness, permutation coverage, instrument
    constancy, chain integrity. None of them is a statement about the
    instrument's verdict, which is why they may be run while a registration is
    VOID (blocker B5) provided the caller does not present them as gate results.
    """
    out: list[GateResult] = []

    rounds_per_world: dict[str, set[int]] = defaultdict(set)
    for r in rows:
        rounds_per_world[str(r["world_block_id"])].add(int(r["round"]))
    reused = sorted(w for w, rs in rounds_per_world.items() if len(rs) > 1)
    out.append(
        GateResult(
            "world_uniqueness",
            not reused,
            f"reused across rounds: {reused[:5]}" if reused else "every world in one round",
            {"reused": float(len(reused))},
        )
    )

    streams_per_world: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        streams_per_world[str(r["world_block_id"])].add(str(r["stream"]))
    want = set(constants["streams"])
    incomplete = sorted(w for w, s in streams_per_world.items() if s != want)
    out.append(
        GateResult(
            "stream_completeness",
            not incomplete,
            f"worlds missing a stream: {incomplete[:5]}" if incomplete else "all 3 streams",
            {"incomplete": float(len(incomplete))},
        )
    )

    m = int(constants["block_slots"])
    bad_perm: list[str] = []
    for w, rs in _worlds(rows, "a_null").items():
        perms = {tuple(r.get("cell_permutation") or ()) for r in rs}
        if len(perms) != 1 or sorted(next(iter(perms))) != list(range(m)):
            bad_perm.append(w)
    out.append(
        GateResult(
            "permutation_completeness",
            not bad_perm,
            f"not a complete {m}-slot permutation: {sorted(bad_perm)[:5]}"
            if bad_perm
            else f"every world carries one complete {m}-slot permutation",
            {"bad": float(len(bad_perm))},
        )
    )

    models = {str(r["model_id"]) for r in rows}
    shas = {str(r["instrument_sha"]) for r in rows}
    out.append(
        GateResult(
            "instrument_constancy",
            len(models) == 1 and len(shas) == 1,
            f"model_ids={sorted(models)} instrument_shas={sorted(shas)}",
            {"model_ids": float(len(models)), "instrument_shas": float(len(shas))},
        )
    )

    if chain_audit is None:
        out.append(
            GateResult(
                "fed_history_chain",
                False,
                "NOT VERIFIED — no chain auditor supplied; the recorded hashes were "
                "not recomputed. An unverifiable chain is not a clean chain.",
                # STRUCTURAL marker, not prose. "We could not look" and "we
                # looked and it is wrong" are different findings, and a consumer
                # must not have to parse English to tell them apart: the real
                # auditor RAISES on a genuine hash mismatch, so a spliced
                # history and a missing config both arrive here as ok=False.
                {"unverifiable": 1.0},
            )
        )
    else:
        try:
            chain_audit(rows)
            out.append(GateResult("fed_history_chain", True, "recomputed and matched"))
        except Exception as exc:  # noqa: BLE001 — see below
            # DELIBERATELY broad. The auditor signals refusal by raising, and a
            # malformed corpus can raise anything on the way there. Every one of
            # those outcomes means the same thing to this gate: the chain was not
            # verified. Narrowing the catch would let an unexpected exception
            # abort the whole G3 run instead of recording a failed check — the
            # gate would report nothing rather than report a problem. Note this
            # records ok=False WITH the exception text; it never coerces a
            # failure to a pass.
            out.append(GateResult("fed_history_chain", False, f"chain audit refused: {exc}"))
    return out


def check_g3(
    rows: Sequence[Row],
    constants: Mapping[str, Any],
    *,
    chain_audit: Any | None = None,
) -> list[GateResult]:
    """G3 — the world-count floor plus :func:`structural_audits`.

    UNCHANGED in behaviour, including that it raises ``KeyError('b_worlds')``
    against ``A8_CONSTANTS``. That is deliberate: the floor check is the part
    blocker B4 names, and silently dropping it here would hide the defect rather
    than record it. Callers who want the audits that CAN run against the
    registration should call :func:`structural_audits` directly.
    """
    worlds = {str(r["world_block_id"]) for r in rows}
    floor = int(constants["b_worlds"])
    out = [
        GateResult(
            "world_count_floor",
            len(worlds) >= floor,
            f"{len(worlds)} worlds vs registered floor {floor}",
            {"worlds": float(len(worlds)), "floor": float(floor)},
        )
    ]
    out.extend(structural_audits(rows, constants, chain_audit=chain_audit))
    return out
