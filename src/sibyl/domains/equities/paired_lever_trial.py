"""VS-10 paired-lever trial — the decision half of a pre-registered two-arm retrain.

WHY THIS EXISTS
---------------
The equities ``shadow_production`` label ``equities_v8_use_meta_features_2026-05-31``
(registered IC 0.158) was minted on the per-ticker-phase basis ADR-028 retired, and
its artifact is gone from gmk and from every surviving backup — so the only honest
answer to "does the ``use_meta_features`` recipe add skill over the v7 recipe?" is a
FRESH, PAIRED retrain on the shared-calendar basis: a BASELINE arm (the ADR-028
gate-bar recipe) and a TREATMENT arm (the same recipe with ``use_meta_features=True``),
K seeds each, paired BY SEED, on one frozen panel. This module is the pure decision
logic that reads the arms' artifacts and returns one of four pre-registered branches:

* ``INVALID`` — a precondition failed: an artifact's identity does not match its slot
  (seed, arm, basis), a value is non-finite, the arms did not score the identical
  per-date ticker cohorts, an arm tripped the ADR-028 leak tripwire (|rank IC| above
  the "guilty on sight" band edge), or the pipeline's own seed-to-seed noise is too
  large for the rails to screen anything (the FEASIBILITY gate, measured on the
  baseline arms BEFORE any treatment arm trains). No verdict; the reason is recorded.
* ``KILL`` — the recipe consistently HURTS: the paired ΔIC is at or below the kill
  rail AND every seed-pair is negative.
* ``PROCEED`` — the recipe consistently helps: the paired ΔIC is at or above the
  proceed rail, every seed-pair is positive, AND the treatment's mean rank IC clears
  the frozen ADR-028 gate bar. PROCEED licenses ONLY a promotion pre-registration for a
  freshly trained artifact of the recipe, judged solely by live confirmation — never a
  promotion, and never one of the trial's own artifacts.
* ``HOLD`` — everything else, including the pre-declared degenerate case in which
  Boruta kept no meta column in some treatment seed (the treatment is then the
  baseline recipe under a different selection draw, and ΔIC is selection noise).
  Pre-declared as the MODAL outcome.

Every rail is a PINNED VALUE in :class:`TrialThresholds` (never a bare inequality
against a computed quantity), statistics are rounded to :data:`DECISION_DECIMALS`
BEFORE comparison (round-half-even, the Python/NumPy default; the unrounded values are
published beside them), the primary statistic is UNFLOORED (it must be able to go
negative or KILL is unreachable), and :func:`simulate_branches` runs the EXACT
classification path (:func:`classify`) on a stylised generating model so the null is
simulated once per gate — including the INVALID branches, which are outcomes too.
Pre-registration: ``docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md``.

The within-baseline seed scatter (``sd_AA``, ``D_AA_max``) is REPORTED and drives the
feasibility gate; it is not an effect-size denominator. Panel F12 showed the earlier
"D must exceed the A/A range" rule compared a range of three draws with a mean of
three paired differences — not commensurate — and at K = 3 a single noisy seed made
both decisive branches unreachable while a lucky one made the guard vacuous.

DECISION-SUPPORT ONLY. Nothing here promotes, registers, or touches the registry.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Any

import numpy as np

from sibyl.domains.equities.cross_sectional import period_key

#: The basis every arm must be scored on (mirrors ``trainer.SAMPLING_BASIS`` — kept as
#: a literal here so a trainer refactor cannot silently move the bar).
SHARED_CALENDAR_BASIS = "shared_calendar_cross_section"

#: Column-name suffixes ``EquitiesModelTrainer._add_meta_features`` appends — the
#: FALLBACK when an artifact predates the ``meta_feature_columns`` metadata list.
META_FEATURE_SUFFIXES: tuple[str, ...] = ("_zscore", "_trend", "_instability")

ARMS: tuple[str, ...] = ("baseline", "treatment")
BRANCHES: tuple[str, ...] = ("INVALID", "KILL", "HOLD", "PROCEED")

#: Statistics are rounded to this many decimals BEFORE any comparison, so a rail is
#: met by a real difference, never by 1e-17 of float dust. Round-half-even.
DECISION_DECIMALS = 4

#: ADR-028's gate-bar information ratio. REPORTING ONLY — no code gate applies an IR
#: criterion (``equities_gate.decide`` has none either); kept out of
#: :class:`TrialThresholds` so it can never be mistaken for a gated value.
REPORTED_GATE_BAR_IR = 1.88

#: Artifacts a scored arm-seed must carry (the predictions parquet is REQUIRED for the
#: trial because per-date ticker-cohort equality is checked from it).
REQUIRED_ARTIFACTS: tuple[str, ...] = (
    "metadata.json",
    "feature_names.json",
    "rank_ic_per_period.json",
    "test_predictions.parquet",
)


@dataclass(frozen=True)
class TrialThresholds:
    """The pre-registered, pinned decision values (pre-registration §4)."""

    #: Seeds drawn per arm; the k-th baseline seed pairs with the k-th treatment seed.
    seeds: tuple[int, ...] = (42, 7, 101)
    #: Period-count band (12-month window on a 5-day step ≈ 50; the exact count depends
    #: on the calendar). Identical date SETS across all runs are required separately.
    n_periods_min: int = 45
    n_periods_max: int = 55
    basis_required: str = SHARED_CALENDAR_BASIS
    #: ADR-028's panel: a shared-calendar rank IC in the 0.12-0.14 band is "guilty on
    #: sight". SYMMETRIC (an inverted-label defect is as suspicious as a leak). Trips
    #: INVALID with a mandatory leakage audit — never a silent do-over.
    leak_tripwire_abs_rank_ic: float = 0.1200
    #: FEASIBILITY: the null sd of D implied by the baseline seeds' scatter,
    #: ``sd(rank_ic over baseline seeds, ddof=1) * sqrt(2/K)``, must not exceed half the
    #: rail, or the rails cannot screen anything and the trial stops before treatment.
    noise_floor_max: float = 0.0100
    #: KILL when the mean paired ΔIC is at/below this AND every seed-pair is negative.
    kill_delta: float = -0.0200
    #: PROCEED requires the mean paired ΔIC at/above this, every seed-pair positive ...
    proceed_delta: float = 0.0200
    #: ... AND the treatment's mean rank IC at/above the frozen ADR-028 gate bar
    #: (the strict bar, NOT the 0.95-ratio 0.0535 ``equities_gate.decide`` applies).
    proceed_treatment_rank_ic: float = 0.0563
    #: The metadata aggregate must agree with the persisted series it claims to be the
    #: mean of; S_T reads the aggregate, Δ reads the series.
    aggregate_series_tolerance: float = 0.0001


PINNED = TrialThresholds()


@dataclass(frozen=True)
class ArmRun:
    """One trained arm-seed, as read back from its artifact directory.

    ``arm``/``seed`` are the SLOT the run was loaded into; ``random_state`` and
    ``use_meta_features`` are what the artifact SAYS it is — :func:`validity_failures`
    refuses a mismatch. ``cohorts`` maps each period key to the sorted ticker tuple that
    was scored on that date (from ``test_predictions.parquet``).
    """

    arm: str
    seed: int
    output_dir: str
    rank_ic: float
    rank_ic_ir: float
    n_periods: int
    basis: str | None
    series_basis: str | None
    period_keys: tuple[str, ...]
    ics: tuple[float, ...]
    n_per_period: tuple[int, ...]
    feature_names: tuple[str, ...]
    meta_feature_columns: tuple[str, ...]
    best_iteration: int | None
    random_state: int | None
    use_meta_features: bool | None
    injected_adopted_features: tuple[str, ...]
    cohorts: dict[str, tuple[str, ...]] | None
    artifact_sha256: dict[str, str] = field(default_factory=dict)

    @property
    def n_meta_features(self) -> int:
        return count_meta_features(self.feature_names, self.meta_feature_columns)

    @property
    def base_feature_names(self) -> frozenset[str]:
        meta = set(self.meta_feature_columns) or {
            n for n in self.feature_names if str(n).endswith(META_FEATURE_SUFFIXES)
        }
        return frozenset(n for n in self.feature_names if n not in meta)


def count_meta_features(names: Iterable[str], meta_columns: Iterable[str] = ()) -> int:
    """How many of ``names`` are meta-feature columns.

    Prefers the trainer's explicit ``meta_feature_columns`` list (an intersection);
    falls back to the name suffix for artifacts that predate that metadata.
    """
    names_t = tuple(str(n) for n in names)
    meta = {str(m) for m in meta_columns}
    if meta:
        return sum(1 for n in names_t if n in meta)
    return sum(1 for n in names_t if n.endswith(META_FEATURE_SUFFIXES))


def sha256_of(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _finite(x: Any) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return float("nan")


def load_cohorts(predictions_path: str | Path) -> dict[str, tuple[str, ...]]:
    """Per-period sorted ticker cohorts from ``test_predictions.parquet``.

    Keys use :func:`period_key` — the SAME rule the trainer's IC series used — so a
    cohort can be joined to its IC.
    """
    import pandas as pd

    df = pd.read_parquet(predictions_path, columns=["ticker", "date"])
    out: dict[str, list[str]] = {}
    for d, t in zip(df["date"].to_numpy(), df["ticker"].to_numpy(), strict=True):
        out.setdefault(period_key(d), []).append(str(t))
    return {k: tuple(sorted(v)) for k, v in out.items()}


def load_arm_run(output_dir: str | Path, *, arm: str, seed: int) -> ArmRun:
    """Read an arm-seed from the trainer's artifacts.

    Raises only on STRUCTURAL problems (a required artifact is missing or unparseable —
    including the per-period IC sidecar: silently falling back to the aggregate would
    turn a paired design into two unpaired means). Everything about the run's IDENTITY
    and VALUES is carried on the :class:`ArmRun` and judged by
    :func:`validity_failures`, so a bad artifact becomes a recorded INVALID reason, not
    a traceback.
    """
    if arm not in ARMS:
        raise ValueError(f"arm must be one of {ARMS}, got {arm!r}")
    root = Path(output_dir)
    missing = [n for n in REQUIRED_ARTIFACTS if not (root / n).exists()]
    if missing:
        raise FileNotFoundError(
            f"{root}: required artifact(s) missing: {missing} — an arm without the "
            "per-period IC sidecar and the test predictions cannot be paired"
        )
    meta = json.loads((root / "metadata.json").read_text())
    series = json.loads((root / "rank_ic_per_period.json").read_text())
    names = json.loads((root / "feature_names.json").read_text())
    metrics = meta.get("metrics") or {}
    ics = tuple(_finite(x) for x in series.get("ics", ()))
    keys = tuple(str(k) for k in series.get("period_keys", ()))
    n_per = tuple(int(n) for n in series.get("n_per_period", ()))
    if not (len(ics) == len(keys) == len(n_per)):
        raise ValueError(
            f"{root}/rank_ic_per_period.json: misaligned series "
            f"(ics={len(ics)} keys={len(keys)} n={len(n_per)})"
        )
    best_it = series.get("best_iteration", meta.get("best_iteration"))
    rs = meta.get("random_state")
    umf = metrics.get("use_meta_features", meta.get("use_meta_features"))
    return ArmRun(
        arm=arm,
        seed=int(seed),
        output_dir=str(root),
        rank_ic=_finite(metrics.get("rank_ic")),
        rank_ic_ir=_finite(metrics.get("rank_ic_ir")),
        n_periods=int(metrics.get("n_periods", len(ics))),
        basis=str(metrics["basis"]) if metrics.get("basis") is not None else None,
        series_basis=str(series["basis"]) if series.get("basis") is not None else None,
        period_keys=keys,
        ics=ics,
        n_per_period=n_per,
        feature_names=tuple(str(n) for n in names),
        meta_feature_columns=tuple(str(n) for n in meta.get("meta_feature_columns", ())),
        best_iteration=int(best_it) if best_it is not None else None,
        random_state=int(rs) if rs is not None else None,
        use_meta_features=bool(umf) if umf is not None else None,
        injected_adopted_features=tuple(str(n) for n in meta.get("injected_adopted_features", ())),
        cohorts=load_cohorts(root / "test_predictions.parquet"),
        artifact_sha256={n: sha256_of(root / n) for n in REQUIRED_ARTIFACTS},
    )


@dataclass(frozen=True)
class PairedDelta:
    """``a − b`` per shared period, for two runs scored on (nominally) one calendar."""

    n_dates: int
    mean_delta: float
    deltas: tuple[float, ...]
    cohort_mismatch_dates: tuple[str, ...]
    date_set_equal: bool


def pair_runs(a: ArmRun, b: ArmRun) -> PairedDelta:
    """Per-date IC differences ``a − b`` over the periods BOTH runs scored.

    ``date_set_equal`` is False when either run scored a date the other did not.
    ``cohort_mismatch_dates`` lists the shared dates on which the two runs scored a
    DIFFERENT TICKER SET (from the predictions; equal counts are not enough — two arms
    can rank 30 entirely different names on one date and match on ``n``). A run
    without cohorts is treated as mismatching on every date. ``mean_delta`` is
    UNFLOORED and unrounded; rounding happens once, in :func:`classify`.
    """
    a_map = dict(zip(a.period_keys, a.ics, strict=True))
    b_map = dict(zip(b.period_keys, b.ics, strict=True))
    shared = sorted(set(a_map) & set(b_map))
    deltas = tuple(a_map[k] - b_map[k] for k in shared)
    if a.cohorts is None or b.cohorts is None:
        mismatched: tuple[str, ...] = tuple(shared)
    else:
        mismatched = tuple(k for k in shared if a.cohorts.get(k) != b.cohorts.get(k))
    mean = float(np.mean(deltas)) if deltas else float("nan")
    return PairedDelta(
        n_dates=len(shared),
        mean_delta=mean,
        deltas=deltas,
        cohort_mismatch_dates=mismatched,
        date_set_equal=set(a_map) == set(b_map),
    )


@dataclass(frozen=True)
class TrialVerdict:
    branch: str
    reasons: tuple[str, ...]
    stats: dict[str, Any]
    thresholds: dict[str, Any]

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, default=str)


def _r(x: float | None) -> float | None:
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else round(x, 4)


def _by_seed(runs: Sequence[ArmRun], arm: str) -> tuple[dict[int, ArmRun], list[str]]:
    """Index runs by seed; a wrong arm or a duplicate seed is an INVALID reason."""
    out: dict[int, ArmRun] = {}
    fails: list[str] = []
    for run in runs:
        if run.arm != arm:
            fails.append(f"{run.output_dir}: loaded as {run.arm!r} into the {arm!r} slot")
            continue
        if run.seed in out:
            fails.append(f"{arm}: duplicate seed {run.seed} ({run.output_dir})")
            continue
        out[run.seed] = run
    return out, fails


def noise_floor(baseline: Sequence[ArmRun]) -> tuple[float, float]:
    """``(sd_AA, implied null sd of D)`` from the baseline seeds' rank ICs.

    With K seeds per arm, D is a mean of K paired differences of two draws, so under
    no effect ``sd(D) = sd_seed * sqrt(2/K)``; ``sd_seed`` is estimated by the sample sd
    (ddof=1) of the baseline seeds' aggregate rank ICs. NaN when K < 2.
    """
    vals = [r.rank_ic for r in baseline]
    if len(vals) < 2 or any(math.isnan(v) for v in vals):
        return float("nan"), float("nan")
    sd = float(np.std(vals, ddof=1))
    return sd, sd * math.sqrt(2.0 / len(vals))


def feasibility_report(
    baseline: Sequence[ArmRun], thresholds: TrialThresholds = PINNED
) -> dict[str, Any]:
    """The pre-treatment go/no-go: is the pipeline stable enough for the rails?"""
    b, fails = _by_seed(baseline, "baseline")
    seeds = sorted(b)
    sd_aa, floor = noise_floor([b[s] for s in seeds])
    pairs = {f"{i}-{j}": _r(pair_runs(b[i], b[j]).mean_delta) for i, j in combinations(seeds, 2)}
    aa_max = max((abs(v) for v in pairs.values() if v is not None), default=float("nan"))
    feasible = (
        not fails
        and set(seeds) == set(thresholds.seeds)
        and not math.isnan(floor)
        and round(floor, DECISION_DECIMALS) <= thresholds.noise_floor_max
    )
    return {
        "seeds": seeds,
        "baseline_rank_ic": {str(s): _r(b[s].rank_ic) for s in seeds},
        "best_iteration": {str(s): b[s].best_iteration for s in seeds},
        "sd_AA": _r(sd_aa),
        "noise_floor": _r(floor),
        "noise_floor_max": thresholds.noise_floor_max,
        "D_AA_pairs": pairs,
        "D_AA_max": _r(aa_max),
        "feasible": bool(feasible),
        "structural_failures": fails,
    }


def validity_failures(
    baseline: Sequence[ArmRun],
    treatment: Sequence[ArmRun],
    thresholds: TrialThresholds = PINNED,
) -> list[str]:
    """Every pre-registered precondition that does NOT hold (empty = valid)."""
    t = thresholds
    b, fails = _by_seed(baseline, "baseline")
    tr, tr_fails = _by_seed(treatment, "treatment")
    fails.extend(tr_fails)
    want = set(t.seeds)
    if set(b) != want:
        fails.append(f"baseline seeds {sorted(b)} != pre-registered {sorted(want)}")
    if set(tr) != want:
        fails.append(f"treatment seeds {sorted(tr)} != pre-registered {sorted(want)}")

    runs = [*b.values(), *tr.values()]
    for run in runs:
        tag = f"{run.arm}/seed={run.seed}"
        # Identity: the artifact must BE what its slot says it is.
        if run.random_state != run.seed:
            fails.append(f"{tag}: metadata random_state={run.random_state} != slot seed")
        expect_meta = run.arm == "treatment"
        if run.use_meta_features is None or run.use_meta_features != expect_meta:
            fails.append(
                f"{tag}: metadata use_meta_features={run.use_meta_features} != {expect_meta}"
            )
        if run.arm == "baseline" and run.n_meta_features != 0:
            fails.append(f"{tag}: baseline carries {run.n_meta_features} meta columns")
        if run.basis != t.basis_required or run.series_basis != t.basis_required:
            fails.append(
                f"{tag}: basis metadata={run.basis!r} series={run.series_basis!r} "
                f"!= {t.basis_required!r}"
            )
        # Values: finite, in-band, self-consistent.
        if math.isnan(run.rank_ic) or math.isnan(run.rank_ic_ir):
            fails.append(f"{tag}: non-finite aggregate metrics")
        if any(math.isnan(x) or math.isinf(x) for x in run.ics):
            fails.append(f"{tag}: non-finite per-period IC")
        if not (t.n_periods_min <= run.n_periods <= t.n_periods_max):
            fails.append(
                f"{tag}: n_periods {run.n_periods} outside [{t.n_periods_min}, {t.n_periods_max}]"
            )
        if len(run.ics) != run.n_periods:
            fails.append(f"{tag}: series length {len(run.ics)} != n_periods {run.n_periods}")
        if len(set(run.period_keys)) != len(run.period_keys):
            fails.append(f"{tag}: duplicate period keys")
        if run.ics and not math.isnan(run.rank_ic):
            gap = abs(run.rank_ic - float(np.mean(run.ics)))
            if gap > t.aggregate_series_tolerance:
                fails.append(
                    f"{tag}: metadata rank_ic {run.rank_ic:.6f} disagrees with the series "
                    f"mean by {gap:.6f} > {t.aggregate_series_tolerance}"
                )
        if not math.isnan(run.rank_ic) and abs(run.rank_ic) > t.leak_tripwire_abs_rank_ic:
            fails.append(
                f"{tag}: |rank_ic| {abs(run.rank_ic):.4f} > leak tripwire "
                f"{t.leak_tripwire_abs_rank_ic} (ADR-028 guilty-on-sight band — mandatory "
                "leakage audit before any verdict)"
            )
        if run.cohorts is None:
            fails.append(f"{tag}: no per-date cohorts (test_predictions.parquet unreadable)")

    # Pairing preconditions: identical date sets and identical per-date ticker cohorts
    # across ALL runs (baseline and treatment share the panel, so any difference is a
    # pipeline defect, not a tolerance).
    if runs:
        ref = runs[0]
        for run in runs[1:]:
            if set(run.period_keys) != set(ref.period_keys):
                fails.append(
                    f"{run.arm}/seed={run.seed}: scored dates differ from "
                    f"{ref.arm}/seed={ref.seed} (panel or split not pinned)"
                )
            pd_ = pair_runs(run, ref)
            if pd_.cohort_mismatch_dates:
                shown = ", ".join(pd_.cohort_mismatch_dates[:5])
                more = ", …" if len(pd_.cohort_mismatch_dates) > 5 else ""
                fails.append(
                    f"{run.arm}/seed={run.seed}: ticker cohort differs from "
                    f"{ref.arm}/seed={ref.seed} on {len(pd_.cohort_mismatch_dates)} "
                    f"date(s) [{shown}{more}]"
                )
            if run.injected_adopted_features != ref.injected_adopted_features:
                fails.append(
                    f"{run.arm}/seed={run.seed}: PG-injected adopted features differ from "
                    f"{ref.arm}/seed={ref.seed} (live dependency moved between arms)"
                )

    # Feasibility: measured on the baseline arms; the driver applies it BEFORE any
    # treatment arm trains, and it is re-applied here so a verdict can never be
    # computed on an infeasible trial.
    if set(b) == want:
        sd_aa, floor = noise_floor([b[s] for s in sorted(b)])
        if math.isnan(floor):
            fails.append("noise floor unmeasurable (non-finite baseline rank_ic)")
        elif round(floor, DECISION_DECIMALS) > t.noise_floor_max:
            fails.append(
                f"noise floor {floor:.4f} (sd_AA {sd_aa:.4f} × sqrt(2/K)) > "
                f"{t.noise_floor_max} — the baseline seeds scatter more than the rails can "
                "screen; determinism/seed-count amendment required"
            )
    return fails


def classify(
    deltas: Sequence[float],
    s_t: float,
    thresholds: TrialThresholds = PINNED,
) -> tuple[str, dict[str, bool]]:
    """The branch for a VALID trial, from the unrounded per-seed paired ΔICs and S_T.

    The single implementation both :func:`decide` and :func:`simulate_branches` use.
    Rounds each input once, then compares against the pinned rails.
    """
    t = thresholds
    d4 = round(float(np.mean(deltas)), DECISION_DECIMALS)
    d_k4 = [round(float(x), DECISION_DECIMALS) for x in deltas]
    st4 = round(float(s_t), DECISION_DECIMALS)
    checks = {
        "D <= kill_delta": d4 <= t.kill_delta,
        "every seed-pair negative": all(x < 0 for x in d_k4),
        "D >= proceed_delta": d4 >= t.proceed_delta,
        "every seed-pair positive": all(x > 0 for x in d_k4),
        "S_T >= gate bar": st4 >= t.proceed_treatment_rank_ic,
    }
    if checks["D <= kill_delta"] and checks["every seed-pair negative"]:
        return "KILL", checks
    if (
        checks["D >= proceed_delta"]
        and checks["every seed-pair positive"]
        and checks["S_T >= gate bar"]
    ):
        return "PROCEED", checks
    return "HOLD", checks


def decide(
    baseline: Sequence[ArmRun],
    treatment: Sequence[ArmRun],
    thresholds: TrialThresholds = PINNED,
) -> TrialVerdict:
    """Apply the pre-registered rule set. See the module docstring for the branches."""
    t = thresholds
    thr = asdict(t)
    fails = validity_failures(baseline, treatment, t)
    stats = _descriptives(baseline, treatment)
    if fails:
        return TrialVerdict("INVALID", tuple(fails), stats, thr)

    b, _ = _by_seed(baseline, "baseline")
    tr, _ = _by_seed(treatment, "treatment")
    seeds = sorted(b)
    per_seed = {s: pair_runs(tr[s], b[s]) for s in seeds}
    deltas = [per_seed[s].mean_delta for s in seeds]
    s_t = float(np.mean([tr[s].rank_ic for s in seeds]))
    s_b = float(np.mean([b[s].rank_ic for s in seeds]))
    stats.update(_paired_stats(b, tr, seeds, per_seed, s_t, s_b))

    degenerate = [s for s in seeds if tr[s].n_meta_features == 0]
    if degenerate:
        return TrialVerdict(
            "HOLD",
            (
                f"degenerate treatment: Boruta kept 0 meta columns in seed(s) {degenerate} — "
                "the treatment is the baseline recipe under a different selection draw, so "
                "ΔIC is selection noise; pre-declared HOLD (not a verdict on the lever)",
            ),
            stats,
            thr,
        )

    branch, checks = classify(deltas, s_t, t)
    d4 = stats["D"]
    if branch == "KILL":
        reasons: tuple[str, ...] = (
            f"D={d4:+.4f} <= kill_delta {t.kill_delta:+.4f}",
            "every seed-pair negative",
        )
    elif branch == "PROCEED":
        reasons = (
            f"D={d4:+.4f} >= proceed_delta {t.proceed_delta:+.4f}",
            "every seed-pair positive",
            f"S_T={stats['S_T']:.4f} >= gate bar {t.proceed_treatment_rank_ic:.4f}",
        )
    else:
        proceed_keys = ("D >= proceed_delta", "every seed-pair positive", "S_T >= gate bar")
        failed_p = [k for k in proceed_keys if not checks[k]]
        reasons_l = ["HOLD (modal branch): PROCEED not met on: " + "; ".join(failed_p)]
        if checks["D <= kill_delta"]:
            reasons_l.append(
                f"D={d4:+.4f} is at/below kill_delta but seed-pairs disagree in sign — "
                "not consistent harm"
            )
        reasons = tuple(reasons_l)
    return TrialVerdict(branch, reasons, stats, thr)


def _paired_stats(
    b: dict[int, ArmRun],
    tr: dict[int, ArmRun],
    seeds: list[int],
    per_seed: dict[int, PairedDelta],
    s_t: float,
    s_b: float,
) -> dict[str, Any]:
    deltas = [per_seed[s].mean_delta for s in seeds]
    d_mean = float(np.mean(deltas))
    sd_aa, floor = noise_floor([b[s] for s in seeds])
    aa_pairs = {f"{i}-{j}": _r(pair_runs(b[i], b[j]).mean_delta) for i, j in combinations(seeds, 2)}
    tt_pairs = {
        f"{i}-{j}": _r(pair_runs(tr[i], tr[j]).mean_delta) for i, j in combinations(seeds, 2)
    }
    jaccard: dict[str, float | None] = {}
    for s in seeds:
        base_b, base_t = b[s].base_feature_names, tr[s].base_feature_names
        union = len(base_b | base_t)
        jaccard[str(s)] = round(len(base_b & base_t) / union, 4) if union else None
    aa_abs = [abs(v) for v in aa_pairs.values() if v is not None]
    return {
        "D": round(d_mean, DECISION_DECIMALS),
        "D_raw": d_mean,
        "D_per_seed": {str(s): _r(per_seed[s].mean_delta) for s in seeds},
        "D_per_seed_raw": {str(s): per_seed[s].mean_delta for s in seeds},
        "S_T": round(s_t, DECISION_DECIMALS),
        "S_T_raw": s_t,
        "S_B": round(s_b, DECISION_DECIMALS),
        "sd_AA": _r(sd_aa),
        "noise_floor": _r(floor),
        "D_AA_pairs": aa_pairs,
        "D_AA_max": _r(max(aa_abs)) if aa_abs else None,
        "D_TT_pairs": tt_pairs,
        "base_feature_jaccard_per_seed": jaccard,
        "n_meta_kept_per_treatment_seed": {str(s): tr[s].n_meta_features for s in seeds},
        "best_iteration_per_seed": {
            str(s): {"baseline": b[s].best_iteration, "treatment": tr[s].best_iteration}
            for s in seeds
        },
        "n_dates_paired": {str(s): per_seed[s].n_dates for s in seeds},
        "reported_gate_bar_ir": REPORTED_GATE_BAR_IR,
        "rounding": f"round-half-even to {DECISION_DECIMALS} dp before comparison",
    }


def _descriptives(baseline: Sequence[ArmRun], treatment: Sequence[ArmRun]) -> dict[str, Any]:
    def one(run: ArmRun) -> dict[str, Any]:
        return {
            "seed": run.seed,
            "rank_ic": _r(run.rank_ic),
            "rank_ic_ir": _r(run.rank_ic_ir),
            "n_periods": run.n_periods,
            "basis": run.basis,
            "n_features": len(run.feature_names),
            "n_meta_features": run.n_meta_features,
            "best_iteration": run.best_iteration,
            "random_state": run.random_state,
            "use_meta_features": run.use_meta_features,
            "output_dir": run.output_dir,
            "artifact_sha256": dict(run.artifact_sha256),
        }

    return {
        "baseline": [one(r) for r in baseline],
        "treatment": [one(r) for r in treatment],
    }


def simulate_branches(
    *,
    mu_baseline: float,
    true_delta: float,
    sd_draw: float,
    rho: float = 0.0,
    thresholds: TrialThresholds = PINNED,
    n_sims: int = 40_000,
    seed: int = 0,
) -> dict[str, float]:
    """Branch frequencies under a stylised generating model — the null, simulated once.

    A TOY-MODEL SENSITIVITY, not the Type-I rate of the real procedure: each arm-seed's
    aggregate rank IC is ``mu_arm + ε`` with ``(ε_b, ε_t)`` bivariate normal per
    seed-pair (sd ``sd_draw``, within-pair correlation ``rho``), i.i.d. across seeds;
    the per-date structure is collapsed to its mean, which is what :func:`classify`
    compares. It applies the SAME rails, rounding and feasibility/leak preconditions as
    the real decision (INVALID is an outcome and is counted). ``sd_draw`` is the
    WITHIN-TRIAL seed scatter, which is unknown before the baseline arms run; the
    weekly across-draw scatter (≈0.03-0.04) is an upper bound that also contains store
    drift. Returns unconditional branch probabilities plus the rates conditional on
    the trial being valid.
    """
    t = thresholds
    k = len(t.seeds)
    rng = np.random.default_rng(seed)
    z_b = rng.standard_normal((n_sims, k))
    z_t = rho * z_b + math.sqrt(max(0.0, 1.0 - rho * rho)) * rng.standard_normal((n_sims, k))
    ic_b = mu_baseline + sd_draw * z_b
    ic_t = mu_baseline + true_delta + sd_draw * z_t

    sd_aa = ic_b.std(axis=1, ddof=1)
    floor = np.round(sd_aa * math.sqrt(2.0 / k), DECISION_DECIMALS)
    invalid_noise = floor > t.noise_floor_max
    invalid_leak = (np.abs(ic_b) > t.leak_tripwire_abs_rank_ic).any(axis=1) | (
        np.abs(ic_t) > t.leak_tripwire_abs_rank_ic
    ).any(axis=1)
    invalid = invalid_noise | invalid_leak

    deltas = ic_t - ic_b
    d4 = np.round(deltas.mean(axis=1), DECISION_DECIMALS)
    d_k4 = np.round(deltas, DECISION_DECIMALS)
    st4 = np.round(ic_t.mean(axis=1), DECISION_DECIMALS)
    kill = (d4 <= t.kill_delta) & np.all(d_k4 < 0, axis=1)
    proceed_ex_st = (d4 >= t.proceed_delta) & np.all(d_k4 > 0, axis=1)
    proceed = proceed_ex_st & (st4 >= t.proceed_treatment_rank_ic)
    valid = ~invalid
    kill_v, proceed_v, proceed_ex_v = kill & valid, proceed & valid, proceed_ex_st & valid
    hold_v = valid & ~kill_v & ~proceed_v
    n_valid = int(valid.sum())

    def cond(mask: np.ndarray) -> float:
        return float(mask.sum() / n_valid) if n_valid else float("nan")

    return {
        "P_INVALID_noise": float(invalid_noise.mean()),
        "P_INVALID_leak": float((invalid_leak & ~invalid_noise).mean()),
        "P_INVALID": float(invalid.mean()),
        "P_KILL": float(kill_v.mean()),
        "P_PROCEED": float(proceed_v.mean()),
        "P_PROCEED_ex_ST": float(proceed_ex_v.mean()),
        "P_HOLD": float(hold_v.mean()),
        "P_KILL_given_valid": cond(kill_v),
        "P_PROCEED_given_valid": cond(proceed_v),
        "P_PROCEED_ex_ST_given_valid": cond(proceed_ex_v),
        "P_HOLD_given_valid": cond(hold_v),
        "n_sims": float(n_sims),
        "seed": float(seed),
    }
