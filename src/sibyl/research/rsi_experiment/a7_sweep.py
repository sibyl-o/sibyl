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
        # pre-freeze re-adjudication №1 (2026-08-23): the over-binding
        # criterion is SCOPED to the non-τ=1.0 legs — under gate-null sweep
        # worlds the RAW incumbent is the optimal reference by construction,
        # so the τ=1.0 leg is EXPECTED to bind almost everywhere (measured
        # 98.0% of points); the recalibration legs exist to catch
        # alternatives, not to bind under the null. Binding shares are still
        # published for every leg; the degeneracy (variance) rule stays
        # scoped to ALL legs.
        "overbinding_exempt_legs": ("1.0",),
        "degenerate_var_floor": 1e-12,  # §2.1 near-zero-variance rule
        "constant_s_var_floor": 1e-15,  # a constant-S sweep is a broken gate
        # the DECISION family is absolute anchors ONLY (round 21, four legs
        # convergent: sweep-derived quantile bars are tautological — the
        # sweep's own quantiles always sit below its own max, so they
        # auto-witness and auto-clear, and non_powerable became dead code).
        # Re-adjudication №1 dropped the 0.0 anchor: under gate-null worlds
        # E[S] < 0 strictly inside the eligible region, so a robust S > 0
        # witness is what the null FORBIDS — and bar_M (a null-score
        # quantile) can never sit at 0.0. The family is the frozen
        # margin-bucket edges; 0.0 stays a published diagnostic via
        # witness_stats' share_above table.
        "plausible_bar_anchors": (-0.1, -0.01),  # the margin-bucket edges
        "sweep_quantile_diagnostics": (0.85, 0.90, 0.95),  # published, never bars
        # robust witness (round 21, Kimi/OpenAI): the launch-enabling verdict
        # cannot rest on one lucky world of 64 — a bar is witnessed only by a
        # point clearing it in >= witness_world_share of its eligible worlds,
        # with at least witness_min_worlds eligible worlds behind it
        "witness_world_share": 0.50,
        "witness_min_worlds": 8,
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
    lipschitz_observed: float  # global secant max (diagnostic)
    lipschitz_axis_observed: tuple[float, float, float]  # per-axis secant maxima
    n_secant_pairs: int
    cell_radius: float
    slack_bits: float  # safety * sum_i L_i * step_i/2 — the UB relaxation term
    s_upper_bound: float
    plausible_bars: dict[str, float]  # absolute anchors ONLY (the decision family)
    sweep_s_quantiles: dict[str, float]  # pooled-eligible diagnostics, never bars
    satisfiability: dict[str, dict]
    witness_stats: dict  # cross-world stats at the argmax point
    leg_stats: dict[str, dict]
    degenerate_legs: list[str] = field(default_factory=list)
    over_binding_legs: list[str] = field(default_factory=list)
    projection_caps_all_bars: bool = False
    launch_blocked_by: list[str] = field(default_factory=list)
    verdict: str = "ridge_regime"
    method: dict = field(default_factory=dict)


def _verdict(satisfiability: Mapping, blocked: list[str]) -> str:
    """Robust witness for EVERY anchor → satisfiable; UB clears NO anchor →
    non_powerable; else ridge_regime. Any blocking finding downgrades
    satisfiable to ridge_regime (the amendment (e) conservative default).
    Module-level so the rule is unit-testable without a fixture sweep."""
    if not satisfiability:
        raise ValueError("empty satisfiability table — no decision family")
    if all(v["witness_exists"] for v in satisfiability.values()):
        v = "satisfiable"
    elif not any(v["ub_clears"] for v in satisfiability.values()):
        v = "non_powerable"
    else:
        v = "ridge_regime"
    if blocked and v == "satisfiable":
        return "ridge_regime"
    return v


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


#: per-worker state for the parallel path (built once by the initializer;
#: per-point evaluations are pure functions of it, so worker count can
#: never change the artifact)
_WORKER: dict = {}


def _init_sweep_worker(base_batch, geom, seeds: list[int], master_seed: int) -> None:
    cfg = ExperimentConfig(master_seed=master_seed)
    _WORKER["gates"] = [FrozenGate(incumbent_generated(base_batch, seed=s), cfg) for s in seeds]
    _WORKER["geom"] = geom


def _eval_sweep_point(args: tuple[int, tuple[float, float, float]]):
    """One grid point against every world — PURE given the worker state.
    Returns (point_index, per-world S row (None = ineligible), per-eligible
    leg envelopes in world order). Deterministic and order-independent, so
    the artifact is identical for any worker count within the frozen
    runtime (pinned by the parallel==serial equality test; the claim is
    value identity, not byte identity of serializations)."""
    pi, (nu, cm, sh) = args
    geom = _WORKER["geom"]
    gates = _WORKER["gates"]
    ladders = [
        _t_family_ladder(geom, i, nu=nu, scale_mult=cm, shift=sh * geom.sigmas[i])
        for i in range(len(geom.mus))
    ]
    s_row: list[float | None] = [None] * len(gates)
    leg_rows: list[dict[str, float]] = []
    for wi, gate in enumerate(gates):
        if gate.identity_violation(ladders) or gate.tail_floor_violation(ladders):
            continue
        sv = gate.score(ladders)
        if sv.status is not SlotStatus.GATED_SCORED:
            continue
        if sv.leg_d_bits is None:
            raise RuntimeError("gated verdict without leg envelope — gate contract broken")
        s_row[wi] = sv.score_s_bits
        leg_rows.append(dict(sv.leg_d_bits))
    return pi, s_row, leg_rows


def run_certified_sweep(
    geom: FittedGeometry,
    base_batch: EventBatch,
    *,
    base_seed: int,
    constants: Mapping = A7_SWEEP_CONSTANTS,
    a7_constants: Mapping = A7_CONSTANTS,
    n_workers: int = 1,
) -> SweepArtifact:
    """Grid × block-world evaluation through the frozen gate; deterministic
    in (geom, base_batch, base_seed, constants, a7_constants) — and in
    NOTHING else: ``n_workers`` only parallelizes the independent per-point
    evaluations (aggregation is single-threaded in point order), so the
    artifact is identical for any worker count (pinned by test)."""
    anchors = tuple(float(a) for a in constants["plausible_bar_anchors"])
    if not anchors:
        raise ValueError(
            "empty plausible-bar anchor family — the launch gate must fail "
            "loudly, never certify vacuously (round 21, Kimi/Grok)"
        )
    # re-adjudication №1 + round 26 (OpenAI): the anchor family certifies
    # that the eligible PROPOSAL SPACE spans the margin buckets — it is NOT
    # a bound on bar_M, and needs none: the bar is rank-calibrated on the
    # f-stream itself, so the reference pass rate is ~α_pass by construction
    # wherever bar_M lands (the A7 core design); bar-concentration
    # pathologies are gated at derive time by the §2.7 tie-mass ceiling.
    # The family must SPAN the buckets: hardest anchor at/above the m3 edge,
    # easiest at/below the m2 edge (round 26, DeepSeek: a one-sided family
    # loses the ub_clears direction's bite).
    m3_edge = float(a7_constants["bucket_edge_m3_bits"])
    m2_edge = float(a7_constants["bucket_edge_m2_bits"])
    if max(anchors) < m3_edge or min(anchors) > m2_edge:
        raise ValueError(
            f"anchor family {anchors} must span the margin buckets "
            f"(max >= {m3_edge}, min <= {m2_edge})"
        )
    # ruling-1 scope guard (round 26, Grok/DeepSeek/OpenAI): the exemption
    # may name ONLY members of the frozen τ grid — a renamed grid or an
    # injected broader exemption fails loudly, and the exemption's premise
    # (gate-null worlds) is structural here: this function only ever
    # evaluates under incumbent_generated worlds.
    exempt = tuple(constants.get("overbinding_exempt_legs", ()))
    grid_legs = {str(t) for t in ExperimentConfig(master_seed=0).tau_grid}
    if not set(exempt) <= grid_legs:
        raise ValueError(
            f"overbinding_exempt_legs {exempt} not a subset of the frozen "
            f"τ-grid legs {sorted(grid_legs)}"
        )
    nu_lo, nu_hi = A34_BOUNDS["nu"]
    cm_lo, cm_hi = A34_BOUNDS["scale_mult"]
    sh_lo, sh_hi = A34_BOUNDS["shift_sd"]
    n_nu = int(constants["grid_points_nu"])
    n_cm = int(constants["grid_points_scale"])
    n_sh = int(constants["grid_points_shift"])
    n_worlds = int(constants["n_block_worlds"])
    if min(n_nu, n_cm, n_sh) < 2:
        raise ValueError("sweep grid needs >= 2 points per axis")
    nus = np.geomspace(nu_lo, nu_hi, n_nu)
    cms = np.linspace(cm_lo, cm_hi, n_cm)
    shs = np.linspace(sh_lo, sh_hi, n_sh)
    points = [(float(a), float(b), float(c)) for a in nus for b in cms for c in shs]

    master = int(a7_constants["master_seed"])
    seeds = [
        machinery_seed(base_seed=base_seed, world="a7:sweep", rep_index=w) for w in range(n_worlds)
    ]

    # ---- per-point evaluations (independent, pure) — serial or pooled
    tasks = list(enumerate(points))
    if n_workers <= 1:
        _init_sweep_worker(base_batch, geom, seeds, master)
        try:
            results = [_eval_sweep_point(t) for t in tasks]
        finally:
            _WORKER.clear()  # never leak gate state past an exception
    else:
        from concurrent.futures import ProcessPoolExecutor

        with ProcessPoolExecutor(
            max_workers=n_workers,
            initializer=_init_sweep_worker,
            initargs=(base_batch, geom, seeds, master),
        ) as pool:
            results = list(pool.map(_eval_sweep_point, tasks, chunksize=8))
    results.sort(key=lambda r: r[0])  # aggregation order fixed by point index

    # ---- single-threaded aggregation (identical for any worker count)
    s_grid = np.full((len(points), n_worlds), np.nan)
    leg_values: dict[str, list[float]] = {}
    leg_binding_evals: dict[str, int] = {}
    leg_binding_points: dict[str, int] = {}
    nonproj_minima: list[float] = []
    n_eligible = 0
    n_points_with_eligible = 0
    for pi, s_row, leg_rows in results:
        point_bind: dict[str, int] = {}
        point_evals = 0
        for wi, s_val in enumerate(s_row):
            if s_val is not None:
                s_grid[pi, wi] = s_val
        for leg_d in leg_rows:
            n_eligible += 1
            point_evals += 1
            min_d = min(leg_d.values())
            for leg, d in leg_d.items():
                leg_values.setdefault(leg, []).append(d)
                if d == min_d:
                    leg_binding_evals[leg] = leg_binding_evals.get(leg, 0) + 1
                    point_bind[leg] = point_bind.get(leg, 0) + 1
            nonproj_minima.append(min(d for leg, d in leg_d.items() if leg not in _PROJECTION_LEGS))
        if point_evals:
            n_points_with_eligible += 1
            for leg, cnt in point_bind.items():
                # §2.1 says "binding on > 80% of sweep POINTS" (round 21,
                # Kimi): a leg binds at a point if it binds in at least half
                # of that point's eligible worlds
                if cnt * 2 >= point_evals:
                    leg_binding_points[leg] = leg_binding_points.get(leg, 0) + 1
    if n_eligible == 0:
        raise RuntimeError(
            "sweep produced ZERO eligible evaluations — geometry/gate mismatch; "
            "machinery investigation required before any launch decision"
        )

    flat = s_grid[~np.isnan(s_grid)]
    if float(np.var(flat)) < float(constants["constant_s_var_floor"]):
        raise RuntimeError(
            "sweep S is (near-)constant across the grid and worlds — a "
            "constant gate is a broken instrument, not a verdict (round 21, GLM)"
        )
    s_max = float(np.max(flat))
    # per-point best without the all-NaN-slice warning (a point can be
    # ineligible under every world — that is data, not an error)
    masked = np.where(np.isnan(s_grid), -np.inf, s_grid)
    per_point = np.max(masked, axis=1)
    argmax_p = int(np.argmax(per_point))
    s_max_nonproj = float(max(nonproj_minima))

    # ---- empirical Lipschitz secants: axis-adjacent grid pairs, both
    # eligible under the SAME world, box-normalized log-ν metric, kept
    # PER AXIS (round 21, Gemini: mixing axis-aligned secants with an L2
    # radius is metric-incoherent; the per-axis form Σ Lᵢ·stepᵢ/2 is both
    # valid — |f(x)−f(node)| ≤ Σ Lᵢ|xᵢ−nodeᵢ| — and tighter)
    coords = np.stack([_normalized(*p) for p in points])
    shape = (n_nu, n_cm, n_sh)
    idx = np.arange(len(points)).reshape(shape)
    l_axis = [0.0, 0.0, 0.0]
    n_secant_pairs = 0
    for axis in range(3):
        a = idx.take(range(shape[axis] - 1), axis=axis).ravel()
        b = idx.take(range(1, shape[axis]), axis=axis).ravel()
        for pa, pb in zip(a, b, strict=True):
            step = float(np.linalg.norm(coords[pa] - coords[pb]))
            both = ~np.isnan(s_grid[pa]) & ~np.isnan(s_grid[pb])
            if step > 0 and both.any():
                n_secant_pairs += 1
                diffs = np.abs(s_grid[pa, both] - s_grid[pb, both])
                l_axis[axis] = max(l_axis[axis], float(np.max(diffs)) / step)
    l_obs = max(l_axis)
    safety = float(constants["lipschitz_safety_mult"])
    steps = np.array(
        [
            (math.log(nus[1]) - math.log(nus[0])) / (math.log(nu_hi) - math.log(nu_lo)),
            (cms[1] - cms[0]) / (cm_hi - cm_lo),
            (shs[1] - shs[0]) / (sh_hi - sh_lo),
        ]
    )
    cell_radius = float(np.linalg.norm(steps / 2.0))
    slack = safety * float(sum(la * st / 2.0 for la, st in zip(l_axis, steps, strict=True)))
    s_upper = s_max + slack

    # ---- decision family: ABSOLUTE anchors only; sweep quantiles are
    # published diagnostics and never bars (round 21, four legs convergent)
    bars = {f"abs_{a:+.2f}": a for a in anchors}
    quantiles = {
        f"q{q:.2f}": float(np.quantile(flat, float(q)))
        for q in constants["sweep_quantile_diagnostics"]
    }

    # ---- robust witness (round 21, Kimi/OpenAI): a bar is witnessed only
    # by a point clearing it in >= witness_world_share of its eligible
    # worlds, with >= witness_min_worlds eligible worlds behind it — one
    # lucky world of 64 must never enable a launch
    w_share = float(constants["witness_world_share"])
    w_min = int(constants["witness_min_worlds"])
    elig_counts = np.sum(~np.isnan(s_grid), axis=1)
    satisfiability = {}
    for name, bar in bars.items():
        clears = np.sum(np.where(np.isnan(s_grid), False, s_grid > bar), axis=1)
        with np.errstate(invalid="ignore"):
            robust = (elig_counts >= w_min) & (clears / np.maximum(elig_counts, 1) >= w_share)
        satisfiability[name] = {
            "bar": bar,
            "witness_exists": bool(robust.any()),
            "lucky_max_exceeds": s_max > bar,  # the raw existential, diagnostic
            "ub_clears": s_upper > bar,
        }

    # cross-world stats at the argmax point — the audit trail the launch
    # decision leans on
    ap_row = s_grid[argmax_p]
    ap_elig = ap_row[~np.isnan(ap_row)]
    witness_stats = {
        "point": points[argmax_p],
        "n_eligible_worlds": int(ap_elig.size),
        "mean_s": float(np.mean(ap_elig)) if ap_elig.size else None,
        # diagnostics over the anchors PLUS the fixed 0.0 level — ruling 2
        # removed 0.0 from the DECISION family but promised it stays
        # published (round 26, OpenAI/Kimi: iterating bars alone silently
        # dropped it)
        "share_above_anchor": {
            name: float(np.mean(ap_elig > bar)) if ap_elig.size else None
            for name, bar in {**bars, "abs_+0.00": 0.0}.items()
        },
    }

    # ---- §2.1 leg statistics + degeneracy rules (point-grain binding per
    # the amendment's wording; eval-grain retained as a diagnostic)
    var_floor = float(constants["degenerate_var_floor"])
    bind_cap = float(constants["binding_share_cap"])
    # ddof=0 deliberately: the floor tests "essentially constant"
    variances = {leg: float(np.var(np.asarray(vals))) for leg, vals in leg_values.items()}
    point_shares = {
        leg: leg_binding_points.get(leg, 0) / max(n_points_with_eligible, 1) for leg in leg_values
    }
    leg_stats = {
        leg: {
            "variance": variances[leg],
            "mean": float(np.mean(np.asarray(vals))),
            "deciles": [float(v) for v in np.quantile(np.asarray(vals), np.linspace(0, 1, 11))],
            "binding_share": point_shares[leg],
            "binding_share_evals": leg_binding_evals.get(leg, 0) / n_eligible,
        }
        for leg, vals in leg_values.items()
    }
    degenerate = sorted(leg for leg, v in variances.items() if v < var_floor)
    # re-adjudication №1: the over-binding rule is scoped to the non-exempt
    # legs (validated against the frozen τ grid at entry) — the τ=1.0 raw
    # incumbent leg is EXPECTED to bind under gate-null sweep worlds; its
    # share is still published above
    over_binding = sorted(
        leg for leg, s in point_shares.items() if s > bind_cap and leg not in exempt
    )
    min_bar = min(bars.values())
    projection_caps = s_max < min_bar <= s_max_nonproj

    # ---- verdict: anchors-only family; leg findings and an undetermined
    # certificate BLOCK the launch-enabling verdict (round 21: a headline
    # "satisfiable" must never coexist with a §2.1 leg-rule trigger)
    blocked: list[str] = []
    if degenerate:
        blocked.append("degenerate_legs")
    if over_binding:
        blocked.append("over_binding_legs")
    if projection_caps:
        blocked.append("projection_caps_all_bars")
    if n_secant_pairs == 0:
        blocked.append("lipschitz_underdetermined")
    verdict = _verdict(satisfiability, blocked)

    return SweepArtifact(
        grid_shape=(n_nu, n_cm, n_sh),
        n_worlds=n_worlds,
        n_evaluations=len(points) * n_worlds,
        n_eligible=n_eligible,
        s_max_observed=s_max,
        s_max_point=points[argmax_p],
        s_max_nonprojection=s_max_nonproj,
        lipschitz_observed=l_obs,
        lipschitz_axis_observed=(l_axis[0], l_axis[1], l_axis[2]),
        n_secant_pairs=n_secant_pairs,
        cell_radius=cell_radius,
        slack_bits=slack,
        s_upper_bound=s_upper,
        plausible_bars=bars,
        sweep_s_quantiles=quantiles,
        satisfiability=satisfiability,
        witness_stats=witness_stats,
        leg_stats=leg_stats,
        degenerate_legs=degenerate,
        over_binding_legs=over_binding,
        projection_caps_all_bars=projection_caps,
        launch_blocked_by=blocked,
        verdict=verdict,
        method={
            "grid": {"nu": n_nu, "scale_mult": n_cm, "shift_sd": n_sh, "nu_spacing": "log"},
            "n_block_worlds": n_worlds,
            "gate_config_hash": ExperimentConfig(master_seed=master).config_hash(),
            "overbinding_exempt_legs": list(exempt),
            "lipschitz_method": (
                "per-axis empirical max secant |dS|/|dx_axis| over axis-adjacent "
                "eligible grid pairs per world, box-normalized log-nu metric; "
                "UB slack = safety * sum_i L_i * step_i/2. Secants UNDER-estimate "
                "interior sup-slope, so s_upper_bound is NOT a certified cover of "
                "the true supremum — its only decision role is the conservative "
                "non_powerable test, which a too-small bound can only make MORE "
                "likely (blocks launch). Assumes eligible interior points have an "
                "eligible node within the cell radius (eligibility islands "
                "smaller than one cell escape the anchor)."
            ),
            "lipschitz_safety_mult": safety,
            "binding_share_cap": bind_cap,
            "binding_point_rule": (
                "leg binds at a point iff it binds in >= half its eligible worlds"
            ),
            "degenerate_var_floor": var_floor,
            "witness_world_share": w_share,
            "witness_min_worlds": w_min,
            "param_metric": str(constants["param_metric"]),
            "projection_cap_rule": "s_max_observed < min(anchors) <= s_max_nonprojection",
            "verdict_rule": (
                "robust witness for EVERY anchor -> satisfiable; UB clears NO "
                "anchor -> non_powerable; else ridge_regime. Any launch_blocked_by "
                "entry downgrades satisfiable to ridge_regime (conservative "
                "default); ties on argmax break lexicographically-first"
            ),
            "quantile_caveat": (
                "sweep_s_quantiles are pooled-ELIGIBLE quantiles over "
                "world-clustered evaluations (selection-conditioned) — "
                "diagnostics, never decision bars"
            ),
            "eligibility": "identity + tail_floor + proximity ring, frozen gate verbatim",
        },
    )
