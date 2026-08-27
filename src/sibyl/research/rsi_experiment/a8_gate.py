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
* **G1 is an equivalence test.** A wide interval FAILS. A significance test
  would pass an uninformative corpus ("no evidence of a difference"); that
  reading is the one this instrument exists to refuse.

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
) -> dict[str, float]:
    """``rate(stream_a) - rate(stream_b)`` within each world.

    Only worlds carrying BOTH streams are paired. An unpaired world has no
    within-world contrast, and silently treating it as one would reintroduce
    the between-world variance this statistic exists to cancel.
    """
    a, b = world_ineligible_rates(rows, stream_a), world_ineligible_rates(rows, stream_b)
    return {w: a[w] - b[w] for w in sorted(a.keys() & b.keys())}


def world_bootstrap_ci(
    per_world: Mapping[str, float],
    *,
    n_boot: int = 4000,
    seed: int = 20260828,
    alpha: float = 0.05,
) -> tuple[float, float]:
    """Percentile CI for the mean, resampling WHOLE WORLDS with replacement.

    The cluster is the unit. Resampling rows here would average between-world
    variance away and report an interval far narrower than the design supports
    — the exact arithmetic that produced A7's terminal verdict.
    """
    values = list(per_world.values())
    if not values:
        raise ValueError("world_bootstrap_ci: no worlds")
    if len(values) == 1:
        return values[0], values[0]
    prng = random.Random(seed)
    n = len(values)
    means = sorted(sum(values[prng.randrange(n)] for _ in range(n)) / n for _ in range(n_boot))
    lo = means[max(0, int(math.floor((alpha / 2) * n_boot)))]
    hi = means[min(n_boot - 1, int(math.ceil((1 - alpha / 2) * n_boot)) - 1)]
    return lo, hi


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


def registered_se(constants: Mapping[str, Any]) -> float:
    """SE of the G1 statistic at the registered B, scaled from the A7
    measurement by the 1/sqrt(B) the world-level bootstrap obeys."""
    return float(constants["reference_se"]) * math.sqrt(
        float(constants["reference_b"]) / float(constants["b_worlds"])
    )


def verify_registered_power(constants: Mapping[str, Any]) -> float:
    """Refuse a (delta, B) pair that would false-fail a defect-free corpus.

    This is the ratchet. The failure it catches has now occurred three times
    in this pre-registration's signing history, each time invisibly, because
    a margin can look defensible on the bias axis while being unusable on the
    power axis. Returns the pass probability when it clears the floor.
    """
    se = registered_se(constants)
    delta = float(constants["delta_g1"])
    floor = float(constants["min_pass_probability"])
    p = equivalence_pass_probability(delta=delta, se=se)
    if p < floor:
        raise PowerFloorError(
            f"registered power {p:.3f} < floor {floor:.3f}: delta_g1={delta} at "
            f"B={constants['b_worlds']} gives SE={se:.5f} and a 95% half-width of "
            f"{1.96 * se:.5f}, leaving the estimate only {delta - 1.96 * se:+.5f} of "
            f"slack. A clean corpus would fail this gate {100 * (1 - p):.0f}% of the "
            "time — the F1 defect it replaces, in a new place."
        )
    return p


# --------------------------------------------------------------------- G1/G2


def _equivalence_result(
    name: str,
    per_world: Mapping[str, float],
    *,
    expected: float,
    margin: float,
    n_boot: int,
    seed: int,
    detail_noun: str,
) -> GateResult:
    observed = sum(per_world.values()) / len(per_world)
    lo, hi = world_bootstrap_ci(
        {w: v - expected for w, v in per_world.items()}, n_boot=n_boot, seed=seed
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
            "worlds": float(len(per_world)),
        },
    )


def check_g1(
    rows: Sequence[Row],
    constants: Mapping[str, Any],
    *,
    expected_differential: float,
    n_boot: int = 4000,
    seed: int = 20260828,
) -> GateResult:
    """G1 — cross-stream differential ineligibility, paired within world.

    Detects differential censoring across the contrast axis: the only
    composition property that can bias the primary result. It rides the same
    within-world pairing as the primary, so between-world variance cancels
    instead of dominating.
    """
    diffs = paired_world_differential(rows, "a_null", "a_own")
    if not diffs:
        return GateResult("g1_differential", False, "no world carries both streams")
    return _equivalence_result(
        "g1_differential",
        diffs,
        expected=expected_differential,
        margin=float(constants["delta_g1"]),
        n_boot=n_boot,
        seed=seed,
        detail_noun="paired (a_null - a_own) differential",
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
        n_boot=n_boot,
        seed=seed,
        detail_noun="f-stream ineligible rate",
    )
    return GateResult(
        res.name, res.ok, res.detail, dict(res.measured) | {"rate": res.measured["observed"]}
    )


# ------------------------------------------------------------------------ G3


def check_g3(
    rows: Sequence[Row],
    constants: Mapping[str, Any],
    *,
    chain_audit: Any | None = None,
) -> list[GateResult]:
    """G3 — deterministic structural audits.

    Exact, free, and able to catch construction defects the split-half could
    not see. ``chain_audit`` is the ``fed_history`` verifier
    (``a7_collector.audit_a7_fed_history``, already bound to its config): the
    real check recomputes every rendering, so this module DELEGATES rather
    than reimplementing a weaker string comparison. When it is not supplied
    the chain reports NOT VERIFIED and ``ok=False`` — an unverifiable chain is
    not a clean one.
    """
    out: list[GateResult] = []
    worlds = {str(r["world_block_id"]) for r in rows}
    floor = int(constants["b_worlds"])
    out.append(
        GateResult(
            "world_count_floor",
            len(worlds) >= floor,
            f"{len(worlds)} worlds vs registered floor {floor}",
            {"worlds": float(len(worlds)), "floor": float(floor)},
        )
    )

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


def smallest_margin_for_power(
    *, se: float, target: float, grid: float = 0.005, cap: float = 0.50
) -> float:
    """The smallest margin on ``grid`` that reaches ``target`` pass probability.

    This exists so ``delta_g1`` is COMPUTED from a stated requirement rather
    than chosen. A margin picked by hand can look defensible on the bias axis
    while being unusable on the power axis — that is precisely how three
    successive signatures of this pre-registration shipped an unpassable gate.
    Fixing the rule instead of the number removes the discretion that failed.
    """
    steps = int(cap / grid)
    for i in range(1, steps + 1):
        d = round(i * grid, 10)
        if equivalence_pass_probability(delta=d, se=se) >= target:
            return d
    raise PowerFloorError(
        f"no margin <= {cap} reaches power {target} at SE={se:.5f}; raise B instead"
    )
