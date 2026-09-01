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
  (seed, arm, basis), a value is non-finite, the persisted IC series does not agree
  with the ICs recomputed from the persisted predictions, the arms did not score the
  identical per-date ticker cohorts, an arm tripped the ADR-028 leak tripwire, or the
  pipeline's own seed-to-seed noise is too large for the rails to screen anything (the
  FEASIBILITY gate, measured on the baseline arms BEFORE any treatment arm trains, with
  one pre-registered K-extension). No verdict; the reasons are recorded.
* ``KILL`` — the recipe consistently HURTS: the paired ΔIC is at or below the kill
  rail AND every seed-pair is negative.
* ``PROCEED`` — the recipe consistently helps: the paired ΔIC is at or above the
  proceed rail, every seed-pair is positive, AND the treatment's mean rank IC clears
  the frozen ADR-028 gate bar. PROCEED licenses ONLY a promotion pre-registration for a
  freshly trained artifact of the recipe, judged solely by live confirmation.
* ``HOLD`` — everything else, including the pre-declared degenerate case in which
  Boruta KEPT no meta column in some treatment seed (the treatment is then the
  baseline recipe under a different selection draw). Pre-declared as MODAL.

Every rail is a PINNED VALUE in :class:`TrialThresholds`, statistics are rounded to
:data:`DECISION_DECIMALS` BEFORE comparison (round-half-even; the unrounded values are
published beside them), the primary statistic is UNFLOORED, and
:func:`simulate_branches` runs the EXACT classification path (:func:`classify`) on a
stylised generating model so the null is simulated once per gate — INVALID and the
K-extension included. Pre-registration:
``docs/preregistration/2026-09-01-equities-use-meta-features-paired-retrain.md``.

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

from sibyl.domains.equities.cross_sectional import compute_rank_ic, period_key

SHARED_CALENDAR_BASIS = "shared_calendar_cross_section"
META_FEATURE_SUFFIXES: tuple[str, ...] = ("_zscore", "_trend", "_instability")
ARMS: tuple[str, ...] = ("baseline", "treatment")
BRANCHES: tuple[str, ...] = ("INVALID", "KILL", "HOLD", "PROCEED")
DECISION_DECIMALS = 4

#: ADR-028's gate-bar information ratio. REPORTING ONLY — never gated.
REPORTED_GATE_BAR_IR = 1.88

#: Artifacts a scored arm-seed must carry. The predictions parquet is REQUIRED: the
#: per-date ticker cohorts AND the recomputed ICs come from it.
REQUIRED_ARTIFACTS: tuple[str, ...] = (
    "metadata.json",
    "feature_names.json",
    "rank_ic_per_period.json",
    "test_predictions.parquet",
)


@dataclass(frozen=True)
class TrialThresholds:
    """The pre-registered, pinned decision values (pre-registration §4)."""

    #: Seeds per arm; the k-th baseline seed pairs with the k-th treatment seed.
    seeds: tuple[int, ...] = (42, 7, 101)
    #: Pre-registered ONE-TIME extension: if the K=3 feasibility read lands in
    #: (noise_floor_max, noise_floor_extend_max], two more baseline seeds are trained
    #: and the gate is re-applied ONCE at K=5 with the same formula; the whole trial
    #: then runs at K=5. Never a second extension.
    extension_seeds: tuple[int, ...] = (2024, 3)
    noise_floor_extend_max: float = 0.0141
    n_periods_min: int = 45
    n_periods_max: int = 55
    basis_required: str = SHARED_CALENDAR_BASIS
    #: ADR-028's guilty-on-sight band edge, symmetric. Trips INVALID + mandatory audit.
    leak_tripwire_abs_rank_ic: float = 0.1200
    #: FEASIBILITY: sd(baseline seeds' rank IC, ddof=1) × sqrt(2/K) ≤ half the rail.
    noise_floor_max: float = 0.0100
    kill_delta: float = -0.0200
    proceed_delta: float = 0.0200
    #: The strict ADR-028 bar (NOT equities_gate's 0.95-ratio 0.0535).
    proceed_treatment_rank_ic: float = 0.0563
    #: The metadata aggregate must agree with the persisted series it is the mean of,
    #: and the persisted series must agree with the ICs recomputed from the persisted
    #: predictions (the trainer rounds each IC to 6 dp).
    aggregate_series_tolerance: float = 0.0001
    series_recompute_tolerance: float = 0.0001


PINNED = TrialThresholds()


def extended(thresholds: TrialThresholds = PINNED) -> TrialThresholds:
    """The thresholds after the pre-registered K-extension (same rails, K=5)."""
    from dataclasses import replace

    return replace(thresholds, seeds=(*thresholds.seeds, *thresholds.extension_seeds))


def base_of(thresholds: TrialThresholds) -> TrialThresholds | None:
    """Invert :func:`extended`: the pre-extension thresholds, or None if not extended.

    A K=5 verdict must be able to re-derive, from the bound K=3 artifacts alone, that the
    extension RULE fired — otherwise "train two more seeds and decide again" is a second
    look, not a rule.
    """
    from dataclasses import replace

    ext = tuple(thresholds.extension_seeds)
    seeds = tuple(thresholds.seeds)
    if ext and len(seeds) > len(ext) and seeds[-len(ext) :] == ext:
        return replace(thresholds, seeds=seeds[: -len(ext)])
    return None


@dataclass(frozen=True)
class ArmRun:
    """One trained arm-seed, as read back from its artifact directory.

    ``arm``/``seed`` are the SLOT the run was loaded into; ``random_state`` and
    ``use_meta_features`` are what the artifact SAYS it is. ``cohorts`` maps each
    period key to the sorted ticker tuple scored on that date and
    ``recomputed_ics`` is the per-date Spearman IC recomputed from the persisted
    predictions (both from ``test_predictions.parquet``); ``duplicate_rows`` counts
    repeated ``(date, ticker)`` rows in that file.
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
    meta_feature_columns: tuple[str, ...] | None
    best_iteration: int | None
    series_best_iteration: int | None
    configured_n_estimators: int | None
    random_state: int | None
    use_meta_features: bool | None
    injected_adopted_features: tuple[str, ...] | None
    cohorts: dict[str, tuple[str, ...]] | None
    recomputed_ics: dict[str, float] | None
    duplicate_rows: int
    artifact_sha256: dict[str, str] = field(default_factory=dict)
    predictions_error: str | None = None

    @property
    def n_meta_features(self) -> int:
        return count_meta_features(self.feature_names, self.meta_feature_columns or ())

    @property
    def base_feature_names(self) -> frozenset[str]:
        meta = set(self.meta_feature_columns or ()) or {
            n for n in self.feature_names if str(n).endswith(META_FEATURE_SUFFIXES)
        }
        return frozenset(n for n in self.feature_names if n not in meta)

    @property
    def effective_trees(self) -> int | None:
        """Trees actually used: ``best_iteration`` when early stopping fired, else the
        configured ``n_estimators`` (None means "the cap", not "unknown")."""
        if self.best_iteration is not None and self.best_iteration > 0:
            return self.best_iteration
        return self.configured_n_estimators


def count_meta_features(names: Iterable[str], meta_columns: Iterable[str] = ()) -> int:
    """How many of ``names`` are meta-feature columns (explicit list wins; suffix fallback)."""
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


def load_predictions(
    predictions_path: str | Path,
) -> tuple[dict[str, tuple[str, ...]] | None, dict[str, float] | None, int, str | None]:
    """``(cohorts, recomputed per-date ICs, duplicate (date, ticker) rows, error)``.

    Keys use :func:`period_key` — the SAME rule the trainer's IC series used — and the
    ICs are recomputed with the same :func:`compute_rank_ic` the trainer used, so the
    persisted series can be VERIFIED rather than trusted. A malformed file (unreadable,
    empty, NaT dates, non-finite predictions or returns) yields ``(None, None, 0, why)``;
    the caller records ``why`` as an INVALID reason — never a traceback, never a pass.
    """
    import pandas as pd

    try:
        df = pd.read_parquet(predictions_path, columns=["ticker", "date", "pred", "actual"])
        if df.empty:
            return None, None, 0, "empty"
        if df["date"].isna().any():
            return None, None, 0, f"{int(df['date'].isna().sum())} NaT date(s)"
        pred = df["pred"].to_numpy(dtype=float)
        actual = df["actual"].to_numpy(dtype=float)
        bad = int((~np.isfinite(pred)).sum() + (~np.isfinite(actual)).sum())
        if bad:
            return None, None, 0, f"{bad} non-finite pred/actual value(s)"
        keys = [period_key(d) for d in df["date"].to_numpy()]
    except Exception as exc:  # noqa: BLE001 — a malformed artifact is an INVALID reason
        return None, None, 0, f"{type(exc).__name__}: {exc}"
    cohorts: dict[str, list[str]] = {}
    for k, t in zip(keys, df["ticker"].to_numpy(), strict=True):
        cohorts.setdefault(k, []).append(str(t))
    dup = int(sum(len(v) - len(set(v)) for v in cohorts.values()))
    res = compute_rank_ic(pred, actual, np.array(keys))
    recomputed = dict(zip(res.period_keys, res.ics, strict=True))
    return {k: tuple(sorted(v)) for k, v in cohorts.items()}, recomputed, dup, None


def load_arm_run(output_dir: str | Path, *, arm: str, seed: int) -> ArmRun:
    """Read an arm-seed from the trainer's artifacts.

    Raises only on STRUCTURAL problems (a required artifact missing, or JSON that
    cannot be parsed). Everything about the run's IDENTITY and VALUES is carried on the
    :class:`ArmRun` and judged by :func:`validity_failures`, so a bad artifact becomes a
    recorded INVALID reason, not a traceback.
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
    rs = meta.get("random_state")
    umf = metrics.get("use_meta_features", meta.get("use_meta_features"))
    mfc = meta.get("meta_feature_columns")
    iaf = meta.get("injected_adopted_features")
    cohorts, recomputed, dup, perr = load_predictions(root / "test_predictions.parquet")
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
        meta_feature_columns=tuple(str(n) for n in mfc) if mfc is not None else None,
        best_iteration=int(meta["best_iteration"])
        if meta.get("best_iteration") is not None
        else None,
        series_best_iteration=(
            int(series["best_iteration"]) if series.get("best_iteration") is not None else None
        ),
        configured_n_estimators=(
            int(meta["n_estimators"]) if meta.get("n_estimators") is not None else None
        ),
        random_state=int(rs) if rs is not None else None,
        use_meta_features=bool(umf) if umf is not None else None,
        injected_adopted_features=tuple(sorted(str(n) for n in iaf)) if iaf is not None else None,
        cohorts=cohorts,
        recomputed_ics=recomputed,
        duplicate_rows=dup,
        artifact_sha256={n: sha256_of(root / n) for n in REQUIRED_ARTIFACTS},
        predictions_error=perr,
    )


@dataclass(frozen=True)
class PairedDelta:
    n_dates: int
    mean_delta: float
    deltas: tuple[float, ...]
    cohort_mismatch_dates: tuple[str, ...]
    date_set_equal: bool


def pair_runs(a: ArmRun, b: ArmRun) -> PairedDelta:
    """Per-date IC differences ``a − b`` over the periods BOTH runs scored (unrounded,
    unfloored). ``cohort_mismatch_dates`` lists shared dates whose TICKER sets differ; a
    run without cohorts mismatches on every date."""
    a_map = dict(zip(a.period_keys, a.ics, strict=True))
    b_map = dict(zip(b.period_keys, b.ics, strict=True))
    shared = sorted(set(a_map) & set(b_map))
    deltas = tuple(a_map[k] - b_map[k] for k in shared)
    if a.cohorts is None or b.cohorts is None:
        mismatched: tuple[str, ...] = tuple(shared)
    else:
        mismatched = tuple(k for k in shared if a.cohorts.get(k) != b.cohorts.get(k))
    mean = float(np.mean(deltas)) if deltas else float("nan")
    return PairedDelta(len(shared), mean, deltas, mismatched, set(a_map) == set(b_map))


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
    """``(sd_AA, implied null sd of D)``: sd(ddof=1) of the baseline seeds' rank ICs and
    that times sqrt(2/K). NaN when K < 2 or any value is non-finite."""
    vals = [r.rank_ic for r in baseline]
    if len(vals) < 2 or any(math.isnan(v) for v in vals):
        return float("nan"), float("nan")
    sd = float(np.std(vals, ddof=1))
    return sd, sd * math.sqrt(2.0 / len(vals))


def feasibility_report(
    baseline: Sequence[ArmRun], thresholds: TrialThresholds = PINNED
) -> dict[str, Any]:
    """The pre-treatment go/no-go, with the pre-registered one-time K-extension.

    ``decision`` is ``feasible`` / ``extend`` (only from the base K, only once) /
    ``infeasible`` / ``structural`` (wrong seed set or non-finite floor).
    """
    t = thresholds
    b, fails = _by_seed(baseline, "baseline")
    seeds = sorted(b)
    sd_aa, floor = noise_floor([b[s] for s in seeds])
    pairs = {f"{i}-{j}": _r(pair_runs(b[i], b[j]).mean_delta) for i, j in combinations(seeds, 2)}
    aa_abs = [abs(v) for v in pairs.values() if v is not None]
    base_k = set(t.seeds)
    ext_k = set(extended(t).seeds)
    floor4 = round(floor, DECISION_DECIMALS) if not math.isnan(floor) else float("nan")
    if fails or math.isnan(floor) or set(seeds) not in (base_k, ext_k):
        decision = "structural"
    elif floor4 <= t.noise_floor_max:
        decision = "feasible"
    elif set(seeds) == base_k and floor4 <= t.noise_floor_extend_max:
        decision = "extend"
    else:
        decision = "infeasible"
    return {
        "k": len(seeds),
        "seeds": seeds,
        "baseline_rank_ic": {str(s): _r(b[s].rank_ic) for s in seeds},
        "best_iteration": {str(s): b[s].best_iteration for s in seeds},
        "sd_AA": _r(sd_aa),
        "noise_floor": _r(floor),
        "noise_floor_max": t.noise_floor_max,
        "noise_floor_extend_max": t.noise_floor_extend_max,
        "D_AA_pairs": pairs,
        "D_AA_max": _r(max(aa_abs)) if aa_abs else None,
        "decision": decision,
        "feasible": decision == "feasible",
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
        # ---- identity ---------------------------------------------------------
        if run.random_state != run.seed:
            fails.append(f"{tag}: metadata random_state={run.random_state} != slot seed")
        expect_meta = run.arm == "treatment"
        if run.use_meta_features is None or run.use_meta_features != expect_meta:
            fails.append(
                f"{tag}: metadata use_meta_features={run.use_meta_features} != {expect_meta}"
            )
        declared = run.meta_feature_columns
        if declared is None:
            fails.append(f"{tag}: metadata carries no meta_feature_columns list")
        else:
            bad = [c for c in declared if not str(c).endswith(META_FEATURE_SUFFIXES)]
            if bad:
                fails.append(f"{tag}: declared meta columns without a meta suffix: {bad[:5]}")
            if len(set(declared)) != len(declared):
                fails.append(f"{tag}: duplicate declared meta columns")
            undeclared = [
                n
                for n in run.feature_names
                if str(n).endswith(META_FEATURE_SUFFIXES) and n not in declared
            ]
            if undeclared:
                fails.append(f"{tag}: meta-looking columns not declared: {undeclared[:5]}")
            if expect_meta and not declared:
                fails.append(
                    f"{tag}: treatment APPENDED 0 meta columns (the lever did not run — a "
                    "pipeline defect, not a degenerate selection)"
                )
            if not expect_meta and declared:
                fails.append(f"{tag}: baseline declared {len(declared)} meta columns")
        if run.arm == "baseline" and run.n_meta_features != 0:
            fails.append(f"{tag}: baseline carries {run.n_meta_features} meta columns")
        if run.injected_adopted_features is None:
            fails.append(f"{tag}: metadata carries no injected_adopted_features list")
        if run.basis != t.basis_required or run.series_basis != t.basis_required:
            fails.append(
                f"{tag}: basis metadata={run.basis!r} series={run.series_basis!r} "
                f"!= {t.basis_required!r}"
            )
        if (
            run.best_iteration is not None
            and run.series_best_iteration is not None
            and run.best_iteration != run.series_best_iteration
        ):
            fails.append(
                f"{tag}: best_iteration metadata={run.best_iteration} != "
                f"series={run.series_best_iteration}"
            )
        # ---- values -----------------------------------------------------------
        if math.isnan(run.rank_ic) or math.isnan(run.rank_ic_ir):
            fails.append(f"{tag}: non-finite aggregate metrics")
        if any(math.isnan(x) or math.isinf(x) for x in run.ics):
            fails.append(f"{tag}: non-finite per-period IC")
        if not (t.n_periods_min <= run.n_periods <= t.n_periods_max):
            fails.append(
                f"{tag}: n_periods {run.n_periods} outside [{t.n_periods_min}, {t.n_periods_max}]"
            )
        if len(run.ics) != run.n_periods or len(run.period_keys) != run.n_periods:
            fails.append(
                f"{tag}: series length {len(run.ics)}/{len(run.period_keys)} != "
                f"n_periods {run.n_periods}"
            )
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
        # ---- the predictions are authoritative --------------------------------
        if run.cohorts is None or run.recomputed_ics is None:
            fails.append(
                f"{tag}: test_predictions.parquet unusable ({run.predictions_error or 'unknown'})"
            )
        elif not all(math.isfinite(v) for v in run.recomputed_ics.values()):
            fails.append(f"{tag}: non-finite IC recomputed from the predictions")
        else:
            if run.duplicate_rows:
                fails.append(f"{tag}: {run.duplicate_rows} duplicate (date, ticker) rows")
            if set(run.recomputed_ics) != set(run.period_keys):
                fails.append(f"{tag}: dates recomputed from predictions != persisted series dates")
            else:
                worst = max(
                    abs(run.recomputed_ics[k] - ic)
                    for k, ic in zip(run.period_keys, run.ics, strict=True)
                )
                if worst > t.series_recompute_tolerance:
                    fails.append(
                        f"{tag}: persisted IC series disagrees with ICs recomputed from the "
                        f"predictions by up to {worst:.6f} > {t.series_recompute_tolerance}"
                    )
            for k, n in zip(run.period_keys, run.n_per_period, strict=True):
                if len(run.cohorts.get(k, ())) != n:
                    fails.append(f"{tag}: cohort size on {k} != series n_per_period")
                    break

    # ---- pairing: identical dates, tickers and PG injections across ALL runs ------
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
            if (
                run.injected_adopted_features is not None
                and ref.injected_adopted_features is not None
                and set(run.injected_adopted_features) != set(ref.injected_adopted_features)
            ):
                fails.append(
                    f"{run.arm}/seed={run.seed}: PG-injected adopted features differ from "
                    f"{ref.arm}/seed={ref.seed} (live dependency moved between arms)"
                )

    # ---- feasibility, re-applied at scoring (and the extension's own provenance) ------
    if set(b) == want:
        rep = feasibility_report([b[s] for s in sorted(b)], t)
        if rep["decision"] != "feasible":
            fails.append(
                f"feasibility gate: noise floor {rep['noise_floor']} (sd_AA {rep['sd_AA']} × "
                f"sqrt(2/{rep['k']})) > {t.noise_floor_max} — decision {rep['decision']!r}"
            )
        base = base_of(t)
        if base is not None:
            rep3 = feasibility_report([b[s] for s in base.seeds], base)
            if rep3["decision"] != "extend":
                fails.append(
                    f"K={len(t.seeds)} verdict without an 'extend' read at K={len(base.seeds)} "
                    f"(decision {rep3['decision']!r}, floor {rep3['noise_floor']}) — the "
                    "extension is a rule that fires on the K=3 data, not a second look"
                )
        elif set(t.extension_seeds) & set(t.seeds):
            fails.append(
                "extension seeds present in the seed set but not as the pre-registered "
                "suffix — an unrecognizable K cannot carry the extend-read re-derivation, "
                "so it fails closed (panel F15)"
            )
    return fails


def classify(
    deltas: Sequence[float], s_t: float, thresholds: TrialThresholds = PINNED
) -> tuple[str, dict[str, bool]]:
    """The branch for a VALID trial from the unrounded per-seed paired ΔICs and S_T —
    the single implementation :func:`decide` and :func:`simulate_branches` share."""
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
        "k": len(seeds),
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
        "effective_trees_per_seed": {
            str(s): {"baseline": b[s].effective_trees, "treatment": tr[s].effective_trees}
            for s in seeds
        },
        "max_abs_period_ic_per_run": {
            f"{r.arm}/{r.seed}": _r(max((abs(x) for x in r.ics), default=float("nan")))
            for r in [*b.values(), *tr.values()]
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
            "n_meta_declared": len(run.meta_feature_columns or ()),
            "best_iteration": run.best_iteration,
            "effective_trees": run.effective_trees,
            "random_state": run.random_state,
            "use_meta_features": run.use_meta_features,
            "output_dir": run.output_dir,
            "artifact_sha256": dict(run.artifact_sha256),
        }

    return {"baseline": [one(r) for r in baseline], "treatment": [one(r) for r in treatment]}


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

    A Gaussian seed-IC operating characteristic, NOT the Type-I rate of the real
    procedure: each arm-seed's aggregate rank IC is ``mu_arm + ε`` with ``(ε_b, ε_t)``
    bivariate normal per seed-pair (sd ``sd_draw``, within-pair correlation ``rho``),
    i.i.d. across seeds; the per-date structure is collapsed to its mean, which is what
    :func:`classify` compares. It applies the SAME rails, rounding, feasibility gate
    (including the one-time K-extension) and leak tripwire as the real decision.
    ``sd_draw`` is the WITHIN-TRIAL seed scatter, unknown until the baseline arms run.
    Returns unconditional branch probabilities plus rates conditional on validity.
    """
    if not (math.isfinite(sd_draw) and sd_draw >= 0.0):
        raise ValueError("sd_draw must be finite and >= 0")
    if not (-1.0 <= rho <= 1.0):
        raise ValueError("rho must be in [-1, 1]")
    if n_sims <= 0:
        raise ValueError("n_sims must be positive")
    t = thresholds
    k0, k1 = len(t.seeds), len(extended(t).seeds)
    rng = np.random.default_rng(seed)
    z_b = rng.standard_normal((n_sims, k1))
    z_t = rho * z_b + math.sqrt(max(0.0, 1.0 - rho * rho)) * rng.standard_normal((n_sims, k1))
    ic_b = mu_baseline + sd_draw * z_b
    ic_t = mu_baseline + true_delta + sd_draw * z_t

    floor0 = np.round(ic_b[:, :k0].std(axis=1, ddof=1) * math.sqrt(2.0 / k0), DECISION_DECIMALS)
    feasible0 = floor0 <= t.noise_floor_max
    extend = ~feasible0 & (floor0 <= t.noise_floor_extend_max)
    floor1 = np.round(ic_b.std(axis=1, ddof=1) * math.sqrt(2.0 / k1), DECISION_DECIMALS)
    feasible1 = extend & (floor1 <= t.noise_floor_max)
    invalid_noise = ~feasible0 & ~feasible1
    use_k = np.where(feasible1, k1, k0)

    # Leak tripwire over the seeds that actually took part.
    mask = np.arange(k1)[None, :] < use_k[:, None]
    leak_b = (np.abs(ic_b) > t.leak_tripwire_abs_rank_ic) & mask
    leak_t = (np.abs(ic_t) > t.leak_tripwire_abs_rank_ic) & mask
    invalid_leak = (leak_b | leak_t).any(axis=1)
    invalid = invalid_noise | invalid_leak

    deltas = np.where(mask, ic_t - ic_b, 0.0)
    d4 = np.round(deltas.sum(axis=1) / use_k, DECISION_DECIMALS)
    d_k4 = np.round(deltas, DECISION_DECIMALS)
    all_neg = np.all(np.where(mask, d_k4 < 0, True), axis=1)
    all_pos = np.all(np.where(mask, d_k4 > 0, True), axis=1)
    st4 = np.round(np.where(mask, ic_t, 0.0).sum(axis=1) / use_k, DECISION_DECIMALS)
    kill = (d4 <= t.kill_delta) & all_neg
    proceed_ex_st = (d4 >= t.proceed_delta) & all_pos
    proceed = proceed_ex_st & (st4 >= t.proceed_treatment_rank_ic)
    valid = ~invalid
    kill_v, proceed_v, proceed_ex_v = kill & valid, proceed & valid, proceed_ex_st & valid
    hold_v = valid & ~kill_v & ~proceed_v
    n_valid = int(valid.sum())

    def cond(m: np.ndarray) -> float:
        return float(m.sum() / n_valid) if n_valid else float("nan")

    return {
        "P_EXTEND": float(extend.mean()),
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
