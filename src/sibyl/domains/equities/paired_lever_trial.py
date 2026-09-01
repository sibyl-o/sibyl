"""VS-10 paired-lever trial — the decision half of a pre-registered two-arm retrain.

WHY THIS EXISTS
---------------
The equities ``shadow_production`` label ``equities_v8_use_meta_features_2026-05-31``
(registered IC 0.158) was minted on the per-ticker-phase basis ADR-028 retired, and
its artifact is gone from gmk and from every surviving backup — so the only honest
answer to "does ``use_meta_features`` add skill over the v7 recipe?" is a FRESH,
PAIRED retrain on the shared-calendar basis: a BASELINE arm (the ADR-028 gate-bar
recipe) and a TREATMENT arm (the same recipe with ``use_meta_features=True``), K seeds
each, paired BY SEED, on one pinned panel. This module is the pure decision logic that
reads the arms' artifacts and returns one of four pre-registered branches:

* ``INVALID`` — a validity precondition failed (wrong basis, wrong period count, a
  cohort mismatch, an arm above the ADR-028 "guilty on sight" ceiling, a treatment
  whose Boruta selection kept NO meta-feature). No verdict; diagnose and re-run.
* ``KILL`` — the lever consistently HURTS: the paired ΔIC is at or below the kill
  threshold, every seed-pair is negative, AND the harm exceeds the within-baseline
  (A/A) spread — the same evidentiary bar PROCEED faces, mirrored.
* ``PROCEED`` — the lever consistently helps: the paired ΔIC is at or above the
  proceed threshold, every seed-pair is positive, the gain exceeds the A/A spread,
  AND the treatment clears the frozen gate bar. PROCEED licenses ONLY a promotion
  pre-registration + a registered shadow trial — never a promotion.
* ``HOLD`` — everything else. Pre-declared as the MODAL outcome: with ~50 periods
  of 252-day overlapping labels the test window carries roughly two independent
  observations, so this design can screen a gross effect, not measure a small one.

Every threshold is a PINNED VALUE in :class:`TrialThresholds` (never a bare
inequality against a computed quantity — the float-dust lesson), the primary
statistic is UNFLOORED (it must be able to go negative or ``KILL`` is unreachable —
the floored-statistic lesson), and :func:`simulate_branches` lets the null be
simulated ONCE per gate before any real number is read. Pre-registration:
``docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md``.

DECISION-SUPPORT ONLY. Nothing here promotes, registers, or touches the registry.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from itertools import combinations
from pathlib import Path
from typing import Any

import numpy as np

#: The basis every arm must be scored on (mirrors ``trainer.SAMPLING_BASIS`` — kept as
#: a literal here so a trainer refactor cannot silently move the bar).
SHARED_CALENDAR_BASIS = "shared_calendar_cross_section"

#: Column-name suffixes ``EquitiesModelTrainer._add_meta_features`` appends.
META_FEATURE_SUFFIXES: tuple[str, ...] = ("_zscore", "_trend", "_instability")

ARMS: tuple[str, ...] = ("baseline", "treatment")
BRANCHES: tuple[str, ...] = ("INVALID", "KILL", "HOLD", "PROCEED")

#: Statistics are rounded to this many decimals BEFORE any comparison, so a threshold
#: is met by a real difference, never by 1e-17 of float dust.
DECISION_DECIMALS = 4


@dataclass(frozen=True)
class TrialThresholds:
    """The pre-registered, pinned decision values (see the pre-registration §4)."""

    #: Seeds drawn per arm; the k-th baseline seed pairs with the k-th treatment seed.
    seeds: tuple[int, ...] = (42, 7, 101)
    #: Every arm must score exactly this many periods (12-month window, 5-day step).
    n_periods_required: int = 50
    basis_required: str = SHARED_CALENDAR_BASIS
    #: Dates on which the two arms of a seed-pair scored different cohort sizes.
    max_cohort_mismatch_dates: int = 5
    #: ADR-028: a shared-calendar rank IC in the 0.12-0.14 band is "guilty on sight";
    #: anything above this is a leak/defect signal, not a success.
    invalid_rank_ic_ceiling: float = 0.1000
    #: KILL when the mean paired ΔIC is at/below this, every seed-pair is negative, AND
    #: |ΔIC| exceeds the A/A spread (the mirror of PROCEED's paired conditions).
    kill_delta: float = -0.0200
    #: PROCEED requires the mean paired ΔIC at/above this ...
    proceed_delta: float = 0.0200
    #: ... AND the treatment's mean rank IC at/above the frozen ADR-028 gate bar
    #: (the strict bar, NOT the 0.95-ratio 0.0535 ``equities_gate.decide`` applies).
    proceed_treatment_rank_ic: float = 0.0563
    #: Reporting only — no IR criterion is gated (``equities_gate`` has none either).
    gate_bar_rank_ic_ir: float = 1.88
    #: Fewer baseline seeds than this leaves the A/A null unmeasurable → INVALID.
    min_seeds: int = 2


PINNED = TrialThresholds()


@dataclass(frozen=True)
class ArmRun:
    """One trained arm-seed, as read back from its artifact directory."""

    arm: str
    seed: int
    output_dir: str
    rank_ic: float
    rank_ic_ir: float
    n_periods: int
    basis: str | None
    period_keys: tuple[str, ...]
    ics: tuple[float, ...]
    n_per_period: tuple[int, ...]
    feature_names: tuple[str, ...]
    best_iteration: int | None

    @property
    def n_meta_features(self) -> int:
        return count_meta_features(self.feature_names)


def count_meta_features(names: Iterable[str]) -> int:
    """How many of ``names`` are meta-feature columns (by trainer suffix)."""
    return sum(1 for n in names if str(n).endswith(META_FEATURE_SUFFIXES))


def load_arm_run(output_dir: str | Path, *, arm: str, seed: int) -> ArmRun:
    """Read an arm-seed from the trainer's artifacts.

    Requires ``metadata.json``, ``rank_ic_per_period.json`` (the VS-10 sidecar) and
    ``feature_names.json``. A missing sidecar is a hard error: a run without the
    per-period series cannot be paired, and silently falling back to the aggregate
    would turn a paired design into two unpaired means.
    """
    if arm not in ARMS:
        raise ValueError(f"arm must be one of {ARMS}, got {arm!r}")
    root = Path(output_dir)
    meta = json.loads((root / "metadata.json").read_text())
    series_path = root / "rank_ic_per_period.json"
    if not series_path.exists():
        raise FileNotFoundError(
            f"{series_path} missing — the arm was trained without the per-period IC "
            "sidecar; the paired statistic cannot be computed from the aggregate"
        )
    series = json.loads(series_path.read_text())
    names = json.loads((root / "feature_names.json").read_text())
    metrics = meta.get("metrics") or {}
    ics = tuple(float(x) for x in series.get("ics", ()))
    keys = tuple(str(k) for k in series.get("period_keys", ()))
    n_per = tuple(int(n) for n in series.get("n_per_period", ()))
    if not (len(ics) == len(keys) == len(n_per)):
        raise ValueError(
            f"{series_path}: misaligned series (ics={len(ics)} keys={len(keys)} n={len(n_per)})"
        )
    basis = metrics.get("basis") or series.get("basis")
    best_it = series.get("best_iteration", meta.get("best_iteration"))
    return ArmRun(
        arm=arm,
        seed=int(seed),
        output_dir=str(root),
        rank_ic=float(metrics.get("rank_ic", float("nan"))),
        rank_ic_ir=float(metrics.get("rank_ic_ir", float("nan"))),
        n_periods=int(metrics.get("n_periods", len(ics))),
        basis=str(basis) if basis is not None else None,
        period_keys=keys,
        ics=ics,
        n_per_period=n_per,
        feature_names=tuple(str(n) for n in names),
        best_iteration=int(best_it) if best_it is not None else None,
    )


@dataclass(frozen=True)
class PairedDelta:
    """``a − b`` per shared period, for two runs scored on (nominally) one calendar."""

    n_dates: int
    mean_delta: float
    deltas: tuple[float, ...]
    cohort_mismatch_dates: int
    date_set_equal: bool


def pair_runs(a: ArmRun, b: ArmRun) -> PairedDelta:
    """Per-date IC differences ``a − b`` over the periods BOTH runs scored.

    ``date_set_equal`` is False when either run scored a date the other did not — the
    pairing precondition. ``cohort_mismatch_dates`` counts shared dates on which the
    two runs ranked a different number of names (a different universe on that date).
    ``mean_delta`` is UNFLOORED: it is negative whenever ``a`` is worse than ``b``.
    """
    a_map = {k: (ic, n) for k, ic, n in zip(a.period_keys, a.ics, a.n_per_period, strict=True)}
    b_map = {k: (ic, n) for k, ic, n in zip(b.period_keys, b.ics, b.n_per_period, strict=True)}
    shared = sorted(set(a_map) & set(b_map))
    deltas = tuple(round(a_map[k][0] - b_map[k][0], 6) for k in shared)
    mismatches = sum(1 for k in shared if a_map[k][1] != b_map[k][1])
    mean = float(np.mean(deltas)) if deltas else float("nan")
    return PairedDelta(
        n_dates=len(shared),
        mean_delta=mean,
        deltas=deltas,
        cohort_mismatch_dates=mismatches,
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


def _by_seed(runs: Sequence[ArmRun], arm: str) -> dict[int, ArmRun]:
    out: dict[int, ArmRun] = {}
    for run in runs:
        if run.arm != arm:
            raise ValueError(f"expected arm={arm!r}, got {run.arm!r} in {run.output_dir}")
        if run.seed in out:
            raise ValueError(f"duplicate seed {run.seed} for arm {arm!r}")
        out[run.seed] = run
    return out


def validity_failures(
    baseline: Sequence[ArmRun],
    treatment: Sequence[ArmRun],
    thresholds: TrialThresholds = PINNED,
) -> list[str]:
    """Every pre-registered validity precondition that does NOT hold (empty = valid)."""
    t = thresholds
    fails: list[str] = []
    b = _by_seed(baseline, "baseline")
    tr = _by_seed(treatment, "treatment")
    want = set(t.seeds)
    if set(b) != want:
        fails.append(f"baseline seeds {sorted(b)} != pre-registered {sorted(want)}")
    if set(tr) != want:
        fails.append(f"treatment seeds {sorted(tr)} != pre-registered {sorted(want)}")
    if len(b) < t.min_seeds:
        fails.append(f"baseline has {len(b)} seeds < min_seeds={t.min_seeds} (A/A null)")

    for run in [*b.values(), *tr.values()]:
        tag = f"{run.arm}/seed={run.seed}"
        if run.basis != t.basis_required:
            fails.append(f"{tag}: basis {run.basis!r} != {t.basis_required!r}")
        if run.n_periods != t.n_periods_required:
            fails.append(f"{tag}: n_periods {run.n_periods} != {t.n_periods_required}")
        if len(run.ics) != run.n_periods:
            fails.append(f"{tag}: series length {len(run.ics)} != n_periods {run.n_periods}")
        if run.rank_ic > t.invalid_rank_ic_ceiling:
            fails.append(
                f"{tag}: rank_ic {run.rank_ic:.4f} > ceiling {t.invalid_rank_ic_ceiling} "
                "(ADR-028 guilty-on-sight — a leak/defect signal, not a success)"
            )
    for run in tr.values():
        if run.n_meta_features == 0:
            fails.append(
                f"treatment/seed={run.seed}: Boruta kept 0 meta-feature columns — the "
                "treatment is the baseline up to selection noise; ΔIC would be vacuous"
            )

    # Pairing preconditions: identical date sets everywhere, bounded cohort mismatch.
    runs = [*b.values(), *tr.values()]
    if runs:
        ref = runs[0]
        for run in runs[1:]:
            if set(run.period_keys) != set(ref.period_keys):
                fails.append(
                    f"{run.arm}/seed={run.seed}: scored dates differ from "
                    f"{ref.arm}/seed={ref.seed} (panel or split not pinned)"
                )
    for seed in sorted(set(b) & set(tr)):
        pd_ = pair_runs(tr[seed], b[seed])
        if pd_.cohort_mismatch_dates > t.max_cohort_mismatch_dates:
            fails.append(
                f"seed={seed}: cohort mismatch on {pd_.cohort_mismatch_dates} dates > "
                f"{t.max_cohort_mismatch_dates}"
            )
    return fails


def decide(
    baseline: Sequence[ArmRun],
    treatment: Sequence[ArmRun],
    thresholds: TrialThresholds = PINNED,
) -> TrialVerdict:
    """Apply the pre-registered rule set. See the module docstring for the branches."""
    t = thresholds
    thr = asdict(t)
    fails = validity_failures(baseline, treatment, t)
    b = _by_seed(baseline, "baseline") if not fails else {}
    tr = _by_seed(treatment, "treatment") if not fails else {}
    if fails:
        return TrialVerdict(
            branch="INVALID",
            reasons=tuple(fails),
            stats=_descriptives(baseline, treatment),
            thresholds=thr,
        )

    seeds = sorted(b)
    per_seed = {s: pair_runs(tr[s], b[s]) for s in seeds}
    deltas = [per_seed[s].mean_delta for s in seeds]
    d_mean = float(np.mean(deltas))
    # The A/A null instrument: the largest |mean ΔIC| between two BASELINE seeds —
    # what "no effect" looks like on this exact panel with this exact recipe.
    aa = [abs(pair_runs(b[i], b[j]).mean_delta) for i, j in combinations(seeds, 2)]
    d_aa_max = float(max(aa))
    s_t = float(np.mean([tr[s].rank_ic for s in seeds]))
    s_b = float(np.mean([b[s].rank_ic for s in seeds]))

    d4 = round(d_mean, DECISION_DECIMALS)
    aa4 = round(d_aa_max, DECISION_DECIMALS)
    st4 = round(s_t, DECISION_DECIMALS)
    d_k4 = [round(x, DECISION_DECIMALS) for x in deltas]

    stats = _descriptives(baseline, treatment)
    stats.update(
        {
            "D": d4,
            "D_per_seed": {str(s): _r(per_seed[s].mean_delta) for s in seeds},
            "D_AA_max": aa4,
            "D_AA_pairs": {
                f"{i}-{j}": _r(pair_runs(b[i], b[j]).mean_delta) for i, j in combinations(seeds, 2)
            },
            "S_T": st4,
            "S_B": round(s_b, DECISION_DECIMALS),
            "n_dates_paired": {str(s): per_seed[s].n_dates for s in seeds},
        }
    )

    all_neg = all(x < 0 for x in d_k4)
    all_pos = all(x > 0 for x in d_k4)
    reasons: list[str] = []
    kill_checks = {
        f"D={d4:+.4f} <= kill_delta {t.kill_delta:+.4f}": d4 <= t.kill_delta,
        "every seed-pair negative": all_neg,
        f"-D={-d4:.4f} > D_AA_max={aa4:.4f} (harm exceeds the A/A spread)": -d4 > aa4,
    }
    if all(kill_checks.values()):
        return TrialVerdict("KILL", tuple(kill_checks), stats, thr)

    proceed_checks = {
        f"D={d4:+.4f} >= proceed_delta {t.proceed_delta:+.4f}": d4 >= t.proceed_delta,
        "every seed-pair positive": all_pos,
        f"D={d4:+.4f} > D_AA_max={aa4:.4f} (exceeds the A/A spread)": d4 > aa4,
        f"S_T={st4:.4f} >= gate bar {t.proceed_treatment_rank_ic:.4f}": (
            st4 >= t.proceed_treatment_rank_ic
        ),
    }
    if all(proceed_checks.values()):
        return TrialVerdict("PROCEED", tuple(proceed_checks), stats, thr)

    failed = [k for k, ok in proceed_checks.items() if not ok]
    reasons.append("HOLD (modal branch): PROCEED not met on: " + "; ".join(failed))
    if d4 <= t.kill_delta:
        failed_kill = [k for k, ok in kill_checks.items() if not ok]
        reasons.append(
            f"D={d4:+.4f} is at/below kill_delta but KILL not met on: " + "; ".join(failed_kill)
        )
    return TrialVerdict("HOLD", tuple(reasons), stats, thr)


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
            "output_dir": run.output_dir,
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
    thresholds: TrialThresholds = PINNED,
    n_sims: int = 20_000,
    seed: int = 0,
) -> dict[str, float]:
    """Branch frequencies under a stylised generating model — the null, simulated once.

    Model: each arm-seed's rank IC is ``mu_arm + ε`` with ``ε ~ N(0, sd_draw)`` i.i.d.
    across arm-seeds (``mu_treatment = mu_baseline + true_delta``); the per-date
    structure is collapsed to its mean, which is exactly what ``decide`` compares.
    ``sd_draw`` is the across-draw scatter of the recipe (the corrected-basis retrains
    on gmk gave ≈0.03-0.04). Returns P(KILL), P(PROCEED), P(PROCEED_ex_ST) (the
    PROCEED rule without the absolute gate bar, i.e. the paired part alone), P(HOLD).
    Validity failures are not modelled (they are diagnostics, not chance).
    """
    t = thresholds
    k = len(t.seeds)
    rng = np.random.default_rng(seed)
    eps_b = rng.normal(0.0, sd_draw, size=(n_sims, k))
    eps_t = rng.normal(0.0, sd_draw, size=(n_sims, k))
    ic_b = mu_baseline + eps_b
    ic_t = mu_baseline + true_delta + eps_t
    d_k = np.round(ic_t - ic_b, DECISION_DECIMALS)
    d = np.round(d_k.mean(axis=1), DECISION_DECIMALS)
    pairs = list(combinations(range(k), 2))
    aa = np.round(np.max(np.abs(np.stack([ic_b[:, i] - ic_b[:, j] for i, j in pairs], 1)), 1), 4)
    s_t = np.round(ic_t.mean(axis=1), DECISION_DECIMALS)

    kill = (d <= t.kill_delta) & np.all(d_k < 0, axis=1) & (-d > aa)
    proceed_ex_st = (d >= t.proceed_delta) & np.all(d_k > 0, axis=1) & (d > aa)
    proceed = proceed_ex_st & (s_t >= t.proceed_treatment_rank_ic)
    hold = ~kill & ~proceed
    return {
        "P_KILL": float(kill.mean()),
        "P_PROCEED": float(proceed.mean()),
        "P_PROCEED_ex_ST": float(proceed_ex_st.mean()),
        "P_HOLD": float(hold.mean()),
    }
