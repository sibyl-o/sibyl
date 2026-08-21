"""A7 certified pre-launch sweep (P-A7-6a) — §2.3.4 + the §2.1
leg-degeneracy artifact.

The A6 lesson this exists to encode: run 4 must never again discover
non-powerability AFTER burning a collection budget. Before any call, the
sweep grids the compact A3-4 proposal box, scores every grid point
through the REAL frozen machinery (``FrozenGate`` — identity, tail
floor, proximity ring, and ``score()`` exactly as collection will run
them) under seeded BLOCK worlds, and publishes:

- a certified UPPER bound on achievable S outside the ring — the
  observed grid maximum plus a Lipschitz relaxation term ``L·r`` over
  the box (grid + Lipschitz, §2.3.4). The Lipschitz constant here is an
  EMPIRICAL finite-difference certificate (max |ΔS|/‖Δx‖ over
  axis-adjacent eligible grid pairs under each world, in box-normalized
  log-ν coordinates) times a named safety multiplier — the method,
  metric, and every constant are published in ``method`` so the freeze
  record names them exactly (v2.1, DeepSeek). It is honest about being
  empirical, not analytic; the conservative direction of an
  under-estimated bound is to BLOCK launch, never to admit one.
- the pre-registered plausible-bar FAMILY (the real bar cannot exist
  pre-collection): quantiles of the pooled eligible sweep S plus the
  absolute margin-bucket anchors, each evaluated both directions —
  ``witness_exists`` (a real eligible grid point beats the bar) and
  ``ub_clears`` (the certified bound leaves room above the bar).
- per-leg D_ℓ distributions over the sweep grid with the §2.1
  degeneracy rules: near-zero variance, over-binding (argmin on more
  than the cap share of eligible evaluations), and the projection-cap
  flag (achievable S with the ``tau*``/``tau*_day`` projection legs
  binding sits below every family bar while the non-projection minimum
  does not).

Verdict (named in ``method["verdict_rule"]``): ``satisfiable`` iff a
witness exists for EVERY family bar; ``non_powerable`` iff the certified
bound clears NO family bar; ``ridge_regime`` otherwise — the
conservative middle, matching §2.3.4's "sweep failure defaults
conservative".
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

import numpy as np

from sibyl.research.rsi_experiment.a7_constants import A7_CONSTANTS
from sibyl.research.rsi_experiment.gate import EventBatch, FrozenGate
from sibyl.research.rsi_experiment.generators import FittedGeometry, _t_family_ladder
from sibyl.research.rsi_experiment.nulls import machinery_seed
from sibyl.research.rsi_experiment.state import A34_BOUNDS, ExperimentConfig, SlotStatus
from sibyl.research.rsi_experiment.worlds import incumbent_generated

__all__ = ["A7_SWEEP_CONSTANTS", "SweepArtifact", "run_certified_sweep"]

#: named freeze constants of the sweep (§2.3.4 v2.1 — the exact grid
#: resolution, Lipschitz constant derivation, and conservative default
#: rule ship as named constants, never buried defaults)
A7_SWEEP_CONSTANTS: Mapping = MappingProxyType(
    {
        "grid_points_nu": 24,  # log-spaced over the A3-4 ν bounds
        "grid_points_scale": 16,  # linear over the scale bounds
        "grid_points_shift": 17,  # linear over the shift bounds
        "n_block_worlds": 64,  # seeded incumbent-PMF block worlds
        "lipschitz_safety_mult": 2.0,
        "binding_share_cap": 0.80,  # §2.1 over-binding rule
        "degenerate_var_floor": 1e-12,  # §2.1 near-zero-variance rule
        "plausible_bar_quantiles": (0.85, 0.90, 0.95),
        "plausible_bar_anchors": (-0.1, -0.01, 0.0),  # margin-bucket edges + zero
        "param_metric": "box_normalized_lognu",
    }
)

#: the two per-proposal fitted projection legs (§2.1; the margin probe's
#: 100%-kill legs) — the leg-drop rule evaluates these by name
_PROJECTION_LEGS = ("tau*", "tau*_day")


@dataclass(frozen=True)
class SweepArtifact:
    """The published pre-launch certificate. Everything a freeze record
    or a panel needs to re-derive the verdict is on the object."""

    grid_shape: tuple[int, int, int]
    n_worlds: int
    n_evaluations: int
    n_eligible: int
    s_max_observed: float
    s_max_point: tuple[float, float, float]  # (nu, scale_mult, shift_sd)
    s_max_nonprojection: float
    lipschitz_observed: float
    lipschitz_certified: float
    cell_radius: float
    s_upper_bound: float
    plausible_bars: dict[str, float]
    satisfiability: dict[str, dict]
    leg_stats: dict[str, dict]
    degenerate_legs: list[str] = field(default_factory=list)
    over_binding_legs: list[str] = field(default_factory=list)
    projection_caps_all_bars: bool = False
    verdict: str = "ridge_regime"
    method: dict = field(default_factory=dict)


def _normalized(nu: float, cm: float, sh: float) -> np.ndarray:
    """Box-normalized coordinates, log-ν axis — the metric BOTH the
    Lipschitz constant and the cell radius are measured in (they must
    share a metric or ``L·r`` is dimensionally meaningless)."""
    nu_lo, nu_hi = A34_BOUNDS["nu"]
    cm_lo, cm_hi = A34_BOUNDS["scale_mult"]
    sh_lo, sh_hi = A34_BOUNDS["shift_sd"]
    return np.array(
        [
            (math.log(nu) - math.log(nu_lo)) / (math.log(nu_hi) - math.log(nu_lo)),
            (cm - cm_lo) / (cm_hi - cm_lo),
            (sh - sh_lo) / (sh_hi - sh_lo),
        ]
    )


def run_certified_sweep(
    geom: FittedGeometry,
    base_batch: EventBatch,
    *,
    base_seed: int,
    constants: Mapping = A7_SWEEP_CONSTANTS,
    a7_constants: Mapping = A7_CONSTANTS,
) -> SweepArtifact:
    """Grid × block-world evaluation through the frozen gate; deterministic
    in (geom, base_batch, base_seed, constants, a7_constants)."""
    nu_lo, nu_hi = A34_BOUNDS["nu"]
    cm_lo, cm_hi = A34_BOUNDS["scale_mult"]
    sh_lo, sh_hi = A34_BOUNDS["shift_sd"]
    n_nu = int(constants["grid_points_nu"])
    n_cm = int(constants["grid_points_scale"])
    n_sh = int(constants["grid_points_shift"])
    n_worlds = int(constants["n_block_worlds"])
    nus = np.geomspace(nu_lo, nu_hi, n_nu)
    cms = np.linspace(cm_lo, cm_hi, n_cm)
    shs = np.linspace(sh_lo, sh_hi, n_sh)
    points = [(float(a), float(b), float(c)) for a in nus for b in cms for c in shs]

    cfg = ExperimentConfig(master_seed=int(a7_constants["master_seed"]))
    gates = [
        FrozenGate(
            incumbent_generated(
                base_batch,
                seed=machinery_seed(base_seed=base_seed, world="a7:sweep", rep_index=w),
            ),
            cfg,
        )
        for w in range(n_worlds)
    ]

    n_events = len(geom.mus)
    ladder_cache = [
        [
            _t_family_ladder(geom, i, nu=nu, scale_mult=cm, shift=sh * geom.sigmas[i])
            for i in range(n_events)
        ]
        for (nu, cm, sh) in points
    ]

    # s_grid[p][w] = S if that evaluation was fully eligible, else NaN
    s_grid = np.full((len(points), n_worlds), np.nan)
    leg_values: dict[str, list[float]] = {}
    leg_binding: dict[str, int] = {}
    nonproj_minima: list[float] = []
    n_eligible = 0
    for pi, ladders in enumerate(ladder_cache):
        for wi, gate in enumerate(gates):
            if gate.identity_violation(ladders) or gate.tail_floor_violation(ladders):
                continue
            sv = gate.score(ladders)
            if sv.status is not SlotStatus.GATED_SCORED:
                continue
            n_eligible += 1
            s_grid[pi, wi] = sv.score_s_bits
            assert sv.leg_d_bits is not None
            min_d = min(sv.leg_d_bits.values())
            for leg, d in sv.leg_d_bits.items():
                leg_values.setdefault(leg, []).append(d)
                if d == min_d:
                    leg_binding[leg] = leg_binding.get(leg, 0) + 1
            nonproj_minima.append(
                min(d for leg, d in sv.leg_d_bits.items() if leg not in _PROJECTION_LEGS)
            )
    if n_eligible == 0:
        raise RuntimeError(
            "sweep produced ZERO eligible evaluations — geometry/gate mismatch; "
            "machinery investigation required before any launch decision"
        )

    flat = s_grid[~np.isnan(s_grid)]
    s_max = float(np.max(flat))
    # per-point best without the all-NaN-slice warning (a point can be
    # ineligible under every world — that is data, not an error)
    per_point = np.max(np.where(np.isnan(s_grid), -np.inf, s_grid), axis=1)
    argmax_p = int(np.argmax(per_point))
    s_max_nonproj = float(max(nonproj_minima))

    # ---- empirical Lipschitz certificate: axis-adjacent grid pairs, both
    # eligible under the SAME world, box-normalized log-ν metric
    coords = np.stack([_normalized(*p) for p in points])
    shape = (n_nu, n_cm, n_sh)
    idx = np.arange(len(points)).reshape(shape)
    l_obs = 0.0
    for axis in range(3):
        a = idx.take(range(shape[axis] - 1), axis=axis).ravel()
        b = idx.take(range(1, shape[axis]), axis=axis).ravel()
        for pa, pb in zip(a, b, strict=True):
            step = float(np.linalg.norm(coords[pa] - coords[pb]))
            both = ~np.isnan(s_grid[pa]) & ~np.isnan(s_grid[pb])
            if step > 0 and both.any():
                diffs = np.abs(s_grid[pa, both] - s_grid[pb, both])
                l_obs = max(l_obs, float(np.max(diffs)) / step)
    safety = float(constants["lipschitz_safety_mult"])
    l_cert = l_obs * safety
    # farthest any box point sits from its nearest grid node (normalized):
    # half the grid step per axis, in the same metric as L
    steps = np.array(
        [
            (math.log(nus[1]) - math.log(nus[0])) / (math.log(nu_hi) - math.log(nu_lo)),
            (cms[1] - cms[0]) / (cm_hi - cm_lo),
            (shs[1] - shs[0]) / (sh_hi - sh_lo),
        ]
    )
    cell_radius = float(np.linalg.norm(steps / 2.0))
    s_upper = s_max + l_cert * cell_radius

    # ---- plausible-bar family: sweep-S quantiles + absolute anchors
    bars: dict[str, float] = {}
    for q in constants["plausible_bar_quantiles"]:
        bars[f"q{q:.2f}"] = float(np.quantile(flat, float(q)))
    for anchor in constants["plausible_bar_anchors"]:
        bars[f"abs_{anchor:+.2f}"] = float(anchor)

    satisfiability = {
        name: {"bar": bar, "witness_exists": s_max > bar, "ub_clears": s_upper > bar}
        for name, bar in bars.items()
    }

    # ---- §2.1 leg statistics + degeneracy rules
    var_floor = float(constants["degenerate_var_floor"])
    bind_cap = float(constants["binding_share_cap"])
    leg_stats = {
        leg: {
            "variance": float(np.var(np.asarray(vals))),
            "mean": float(np.mean(np.asarray(vals))),
            "binding_share": leg_binding.get(leg, 0) / n_eligible,
        }
        for leg, vals in leg_values.items()
    }
    degenerate = sorted(leg for leg, st in leg_stats.items() if st["variance"] < var_floor)
    over_binding = sorted(leg for leg, st in leg_stats.items() if st["binding_share"] > bind_cap)
    min_bar = min(bars.values())
    projection_caps = s_max < min_bar <= s_max_nonproj

    if all(v["witness_exists"] for v in satisfiability.values()):
        verdict = "satisfiable"
    elif not any(v["ub_clears"] for v in satisfiability.values()):
        verdict = "non_powerable"
    else:
        verdict = "ridge_regime"

    return SweepArtifact(
        grid_shape=(n_nu, n_cm, n_sh),
        n_worlds=n_worlds,
        n_evaluations=len(points) * n_worlds,
        n_eligible=n_eligible,
        s_max_observed=s_max,
        s_max_point=points[argmax_p],
        s_max_nonprojection=s_max_nonproj,
        lipschitz_observed=l_obs,
        lipschitz_certified=l_cert,
        cell_radius=cell_radius,
        s_upper_bound=s_upper,
        plausible_bars=bars,
        satisfiability=satisfiability,
        leg_stats=leg_stats,
        degenerate_legs=degenerate,
        over_binding_legs=over_binding,
        projection_caps_all_bars=projection_caps,
        verdict=verdict,
        method={
            "grid": {"nu": n_nu, "scale_mult": n_cm, "shift_sd": n_sh, "nu_spacing": "log"},
            "n_block_worlds": n_worlds,
            "lipschitz_method": (
                "empirical max finite-difference |dS|/||dx|| over axis-adjacent "
                "eligible grid pairs per world, box-normalized log-nu metric, "
                "times the safety multiplier — NOT an analytic bound"
            ),
            "lipschitz_safety_mult": safety,
            "binding_share_cap": bind_cap,
            "degenerate_var_floor": var_floor,
            "param_metric": str(constants["param_metric"]),
            "verdict_rule": (
                "witness for EVERY family bar → satisfiable; certified bound "
                "clears NO family bar → non_powerable; else ridge_regime "
                "(conservative default)"
            ),
            "eligibility": "identity + tail_floor + proximity ring, frozen gate verbatim",
        },
    )
