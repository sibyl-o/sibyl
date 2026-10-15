"""Equities model trainer -- XGBoost with Boruta+SHAP feature selection.

Training pipeline:
1. Load price + fundamental + LLM + insider data from parquet store
2. Build feature matrix using EquitiesFeatureExtractor
3. Create target:
   - "binary" mode: outperforms cross-sectional median (XGBClassifier)
   - "cross_sectional" mode: percentile rank regression (XGBRegressor)
4. Feature selection via BorutaSHAPSelector
5. Train XGBoost with walk-forward validation
6. Calibrate with VennAbers (binary) or evaluate with Rank IC (cross_sectional)
7. Save model artifacts

Usage:
    from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig
    config = EquitiesTrainerConfig(mode="cross_sectional", output_dir="models/equities_v4")
    trainer = EquitiesModelTrainer(config=config)
    trainer.train()
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.build import build_sha_pinned

logger = logging.getLogger(__name__)

#: HOW the metrics in this trainer's `metadata.json` were measured. Stamped into
#: `metrics.basis` so `sibyl.autopilot.equities_gate.decide` can refuse to compare a
#: candidate against an incumbent measured a different way (ADR-028).
#:
#: A metric is a claim about a basis, and a basis that is not recorded alongside it
#: cannot be checked — v7's metadata recorded `n_periods` and `n_test`, the two
#: numbers whose ratio exposed this, and nobody divided them for four months.
#:
#: CHANGE THIS STRING whenever the sampling or scoring construction changes in a way
#: that makes old numbers non-comparable. That is the entire point: the gate keys off
#: string equality, so a silent change of method with an unchanged label re-creates
#: exactly the defect ADR-028 exists to end.
SAMPLING_BASIS = "shared_calendar_cross_section"

#: What the weights are FIT on, and what they are SCORED on. Equal today, and
#: named separately on purpose: `autopilot/equities_gate.py` refuses to use an
#: artifact's rank_ic as a promotion bar when these two differ, because that is
#: what depresses v7's 0.0474 against its own 0.0563 recipe bar.
#:
#: Stamped from ONE constant, the producer could only ever emit the
#: not-handicapped value — so a future change that scores on a different basis
#: than it fits would keep asserting "clean" and the gate would accept a
#: handicapped artifact. That is the metadata-that-does-not-describe-reality
#: failure the gate exists to prevent. Splitting them here makes such a change
#: a one-line edit the gate can actually see.
TRAINING_BASIS = SAMPLING_BASIS
SCORING_BASIS = SAMPLING_BASIS

#: Probability of Backtest Overfitting must sit below this to certify a
#: model. Documented as a HARD REQUIREMENT (see the crypto retrain
#: checklist) and consumed downstream by ``autopilot.overfitting_gate``.
PBO_GATE_THRESHOLD = 0.50

#: Metric keys this trainer stamps its PBO verdict under. The autopilot reads
#: them back through ``autopilot.overfitting_gate.pbo_verdict_reason`` (whose
#: ``PBO_VERDICT_KEY`` / ``PBO_VERDICT_REASON_KEY`` must stay identical — bound
#: by ``tests/unit/domains/equities/test_pbo_gate.py::TestVerdictKeyContract``).
#: Named constants rather than inline literals precisely because the two halves
#: live in different packages: a silent rename here would disarm the gate there
#: with nothing failing.
PBO_GATE_PASSED_KEY = "pbo_gate_passed"
PBO_GATE_REASON_KEY = "pbo_gate_reason"


def evaluate_pbo_gate(
    pbo: float | None,
    n_splits: int,
    *,
    threshold: float = PBO_GATE_THRESHOLD,
    min_splits: int | None = None,
) -> tuple[bool, str]:
    """Fail-CLOSED PBO gate: ``(passed, reason)``.

    Absence of evidence is not evidence of absence. A CPCV run that
    scored fewer than ``min_splits`` folds reports ``pbo=None`` (it used
    to report ``0.0`` — the single most favourable value — which
    certified a model on zero folds), and that case must FAIL, not pass.

    ``pbo == 0.0`` over real folds is still a genuine pass: "no evidence"
    and "good evidence" stay distinguishable.
    """
    from sibyl.domains.shared.cpcv import MIN_PBO_SPLITS

    floor = MIN_PBO_SPLITS if min_splits is None else min_splits

    if pbo is None:
        return False, (
            f"PBO GATE FAILED (no evidence): CPCV scored {n_splits} fold(s); "
            f"a PBO needs at least {floor}. An unmeasured PBO is not a pass."
        )
    if n_splits < floor:
        return False, (
            f"PBO GATE FAILED (no evidence): PBO {pbo:.3f} rests on {n_splits} "
            f"fold(s), below the {floor} required."
        )
    if float(pbo) >= threshold:
        return False, (
            f"PBO GATE FAILED: {pbo:.3f} >= {threshold:.2f} over {n_splits} folds "
            "— model may be overfit."
        )
    return True, f"PBO {pbo:.3f} < {threshold:.2f} over {n_splits} folds."


def _pit_utc_ts(dt: Any) -> pd.Timestamp:
    """Coerce ``dt`` (naive datetime, tz-aware datetime, str, or
    ``pd.Timestamp``) to a UTC-aware ``pd.Timestamp``.

    Pandas 2.x strictness: ``pd.Timestamp(dt, tz="UTC")`` raises
    ``ValueError: Cannot pass a datetime or Timestamp with tzinfo with
    the tz parameter. Use tz_convert instead.`` when ``dt`` is already
    tz-aware. The training panel uses dates from heterogeneous sources
    (parquet files, runtime ``datetime.now(UTC)``, point-in-time iter
    walk), so the input can be either flavor. This helper handles both.
    """
    ts = pd.Timestamp(dt)
    return ts.tz_localize("UTC") if ts.tz is None else ts.tz_convert("UTC")


class PurgeInfeasibleError(ValueError):
    """A walk-forward purge could not be carried out, or could not be verified.

    Raised instead of returning a split the embargo did not actually clean.
    A purge that cannot demonstrate its own effect is indistinguishable from
    no purge at all, and a caller that asked for an embargo and silently got
    none is the fail-open shape this repo refuses everywhere else.

    Subclasses ``ValueError`` to match the two sibling RAISE SITES in
    ``_walk_forward_split`` (empty train, empty val), so a caller narrowed to
    ``ValueError`` — e.g. ``sibyl train equities``, which turns any exception
    out of ``train()`` into ``typer.Exit(1)`` — cannot let this one past. The
    distinct name stays greppable and catchable on its own. Mirrors
    ``sibyl.domains.equities.labeling.BasisMismatchError``.

    One in-tree caller does NOT honour it: the multi-horizon sibling loop
    wraps a nested ``train()`` in ``except Exception: logger.warning(...)``,
    so under ``multi_horizon=True`` this refusal degrades to warn-and-continue.
    That loop is default-off and pre-dates this guard; tightening it is a
    behaviour change to an unrelated path, not a ride-along.
    """


@dataclass
class EquitiesTrainerConfig:
    """Configuration for the equities model trainer.

    mode:
        "binary" - original binary classification (outperform median)
        "cross_sectional" - regression on percentile rank (Gu, Kelly & Xiu 2020)
    """

    data_dir: str = "data/equities"
    output_dir: str = "models/equities_v1"
    # ADR-021 flywheel truth-instrument: max training as_of (ISO date). When set, the
    # (ticker, date) panel is clipped to date <= data_end_date BEFORE any split, so a
    # tournament-scored variant cannot train on rows whose forward-return LABEL overlaps
    # its out-of-sample scoring window. The caller sets this to score_as_of - horizon
    # (a full label-horizon embargo). None -> use all available history (production).
    data_end_date: str | None = None
    universe_file: str | None = None  # optional fixed ticker list (one per line)
    feature_allowlist_file: str | None = None  # optional feature list (one per line)
    mode: str = "cross_sectional"  # "binary" or "cross_sectional"
    target_horizon_days: int = 21  # 21 trading days ≈ 1 month
    sample_frequency_days: int = 5  # sample every Nth trading day (5=weekly)
    # Purge/embargo gap (calendar days) at walk-forward seams to prevent
    # overlapping-label leakage. None -> computed from the trading-day horizon
    # as ceil(target_horizon_days * 7 / 5). This is a correctness fix, not a
    # tunable lever; override only for experiments. Under `window_purge` it is
    # floored at WINDOW_PURGE_MIN_EMBARGO_DAYS (370): an explicit value below 370 is
    # refused, an explicit value >= 370 is used as given, and a target_horizon_days
    # above WINDOW_PURGE_MEASURED_HORIZON_DAYS (252) is refused.
    purge_embargo_days: int | None = None
    # Walk-forward split algorithm (#2143). OFF (default) is today's split,
    # "val_cal_purge_v1": val = [test_start - val_years*365, test_start), only val_cal
    # is purged against test, and the val_es -> test seam that early stopping reads is
    # NOT purged (h=252, val_years=1 on gmk's 2026-10-12 panel: 13,553 of 13,553 val_es
    # rows sit within 370 days of test_start). ON is "window_purge_v1": the WHOLE
    # validation window ends E days before test_start and spans val_years*365 usable
    # days; train still ends E days before val_start, and train_years keeps its meaning
    # (measured back from val_start). E = max(purge_embargo_days if set else the
    # formula, 370) (WINDOW_PURGE_MIN_EMBARGO_DAYS): unset gives 370 for h <= 252, an
    # explicit value >= 370 is used as given. 370 is the longest 252-bar span on gmk's
    # SPY calendar. It is the STRUCTURAL cut, not the guarantee: labels are built per
    # ticker over that ticker's OWN bars, so a ticker with missing bars spans more
    # calendar days (all 455 tickers on gmk, bars 2020-07..2026-10-14: max 371, MTD
    # only, 8 start dates). After the E cut the split purges on each row's EFFECTIVE
    # label end: the per-date max of the label-end bar over the whole panel, because
    # every target is formed per date across the cross-section, so a row's target reads
    # its same-date peers' labels. Its post-condition `_assert_window_purged` checks the
    # same ends. The CPCV/PBO folds still purge on E only (a documented limit). Above
    # h=252 the split refuses, and so does
    # a multi-horizon sibling above 252. A different split: an artifact trained ON is not
    # comparable to a bar measured OFF, so metadata stamps `split_algorithm`,
    # `expanding_window` and `purge_embargo_days_effective`.
    window_purge: bool = False
    # Down-weight overlapping-label redundancy (AFML Ch.4) in training: compose
    # per-ticker sample-uniqueness with the exponential-decay weights. Opt-in /
    # ships dark — validate via the tournament before defaulting on (roadmap:
    # "enters as a challenger, never a default").
    use_sample_uniqueness: bool = False
    target_winsor_pct: float = 0.01  # clip per-date target tails before ranking
    sector_neutral: bool = True  # subtract sector median before ranking
    vol_adjust: bool = True  # divide returns by trailing vol before ranking
    nan_threshold: float = 0.50  # drop features with >50% NaN pre-Boruta
    model_type: str = "xgboost"  # "xgboost" or "lambdarank"
    train_years: int = 2  # shorter window adapts to regime shifts
    val_years: int = 1
    test_months: int = 12
    sample_weight_halflife_days: int = 90  # aggressive recency bias
    regime_weight_alpha: float = 0.0  # 0.0=disabled, 0.3-0.5=moderate regime upweight
    min_samples: int = 1000
    use_boruta: bool = True
    use_causal: bool = False  # PC algorithm post-Boruta pruning
    expanding_window: bool = False  # expanding vs fixed training window
    multi_horizon: bool = False  # train 63d+126d+252d ensemble
    multi_horizon_set: tuple[int, ...] | None = None  # explicit override for sibling set
    quality_gate_pct: float = 0.0  # drop bottom N% on quality_composite (AQR: 0.20)
    residualize_target: bool = False  # strip FF5+Mom factor exposure from target
    rank_normalize: bool = False  # cross-sectional rank normalize features per date
    use_meta_features: bool = False  # add z-score/trend/instability meta-features
    meta_feature_top_n: int = 30  # number of top features to compute meta-features for
    options_nan_threshold: float = 0.70  # separate (higher) NaN threshold for options features
    # Approach C-A: pointwise (name, formula) pairs computed by build_feature_row
    # at train (and the same list at score). None = no derived formulas (v7 default).
    derived_formulas: list[tuple[str, str]] | None = None
    compute_pbo: bool = False  # compute Probability of Backtest Overfitting post-training
    use_retrieval_features: bool = False  # RAFT: k-NN over historical cohorts
    retrieval_index_path: str = "models/raft_v1"  # where the FAISS index lives
    retrieval_k: int = 50  # neighbors per query

    # Deep learning expert toggles (Phase 2 alpha recovery plan)
    use_tft: bool = False  # Temporal Fusion Transformer expert
    use_autoencoder: bool = False  # Conditional autoencoder (Gu-Kelly-Xiu 2021)
    use_factor_timing: bool = False  # Factor timing macro overlay

    # Pillar 4 altdata toggle: when True, trainer hydrates BLS / AIS /
    # USPTO signals from their parquet stores (written by the
    # corresponding fetcher timers) and passes them into
    # EquitiesFeatureExtractor.extract(). When False (default), the
    # three signal dicts default to None and the new feature columns
    # are all NaN — production v7 retrains stay byte-identical.
    use_altdata_features: bool = False

    n_estimators: int = 500
    early_stopping_rounds: int = 50
    # Seed for EVERY stochastic fit in the pipeline: the LGBMRanker / XGB estimators
    # and the Boruta-SHAP shadow shuffles. 42 was hard-coded at all three sites, so it
    # is the value every registered artifact (v7, the weekly retrains, the ADR-028
    # gate-bar run) was trained with — the default keeps them byte-identical. The knob
    # exists for the VS-10 paired-lever trial, which pairs a baseline and a treatment
    # arm BY SEED and draws K seeds per arm so training-process noise is measured
    # rather than assumed. Boruta still consumes its RNG stream differently when an
    # arm has extra columns, so a shared seed pairs the estimators, not the selection.
    random_state: int = 42
    # Early stopping is part of the production recipe (patience 50 on val_es NDCG). On
    # the corrected basis it halts at 2-16 trees, so a ΔIC between two arms can be a
    # stopping-time artifact. The VS-10 trial's reporting-only sensitivity pair turns it
    # OFF and trains a fixed `n_estimators` instead; production never sets this False.
    use_early_stopping: bool = True
    # LightGBM `deterministic=True` (+ `force_row_wise`) makes same-data same-params fits
    # reproducible across thread schedules. OFF for production (recipe fidelity); the
    # VS-10 trial pins it ON so a same-seed re-run cannot be a fresh draw.
    lgbm_deterministic: bool = False
    xgb_params: dict[str, Any] = field(
        default_factory=lambda: {
            "max_depth": 6,
            "learning_rate": 0.05,
            "subsample": 0.8,
            "colsample_bytree": 0.8,
            "reg_alpha": 0.1,
            "reg_lambda": 1.5,
        }
    )

    @classmethod
    def value_preset(cls, **overrides: Any) -> EquitiesTrainerConfig:
        """Config preset for buy-and-hold value investing.

        126-day horizon (6 months), shallower trees, slower learning,
        and heavier regularization suited to fundamental value signals.
        """
        defaults = {
            "mode": "cross_sectional",
            "target_horizon_days": 126,
            "sample_frequency_days": 21,
            "sample_weight_halflife_days": 365,
            "sector_neutral": True,
            "vol_adjust": True,
            "train_years": 2,
            "val_years": 1,
            "test_months": 6,
            "n_estimators": 500,
            "early_stopping_rounds": 50,
            "xgb_params": {
                "max_depth": 4,
                "learning_rate": 0.03,
                "subsample": 0.7,
                "colsample_bytree": 0.7,
                "reg_alpha": 0.3,
                "reg_lambda": 2.0,
                "min_child_weight": 20,
            },
        }
        defaults.update(overrides)
        return cls(**defaults)  # type: ignore[arg-type]

    @classmethod
    def v8_alpha_preset(cls, **overrides: Any) -> EquitiesTrainerConfig:
        """Config preset for equities v8 — maximum alpha.

        Builds on v7's proven config (252d horizon, LambdaRank) and adds
        target residualization, rank normalization, and PBO validation.
        Meta-features and quality gate are off by default — enable
        individually after validating baseline IC lift.
        """
        defaults = {
            "mode": "cross_sectional",
            "target_horizon_days": 252,  # Match v7 production horizon
            "model_type": "lambdarank",
            "sample_frequency_days": 5,  # Match v7 (daily-ish sampling)
            "sample_weight_halflife_days": 365,
            "sector_neutral": True,
            "vol_adjust": True,
            "train_years": 2,  # Match v7
            "val_years": 1,
            "test_months": 12,
            "n_estimators": 500,  # Match v7
            "early_stopping_rounds": 50,
            "residualize_target": True,
            "rank_normalize": False,  # Enable after baseline validation
            "use_meta_features": False,  # Enable after baseline validation
            "meta_feature_top_n": 30,
            "quality_gate_pct": 0.0,  # Enable after baseline validation
            "options_nan_threshold": 0.70,
            "compute_pbo": True,
            "use_boruta": True,
            "use_causal": False,
            "xgb_params": {
                "max_depth": 6,  # Match v7
                "learning_rate": 0.05,  # Match v7
                "subsample": 0.8,  # Match v7
                "colsample_bytree": 0.8,  # Match v7
                "reg_alpha": 0.1,  # Match v7
                "reg_lambda": 1.5,  # Match v7
            },
        }
        defaults.update(overrides)
        return cls(**defaults)  # type: ignore[arg-type]


# The walk-forward split algorithm, stamped top-level into metadata.json as
# `split_algorithm`. The gate's geometry fingerprint compares these exact strings, so
# they are a contract: a change to either split's geometry gets a NEW name, never an
# edit of an old one.
SPLIT_ALGORITHM_VAL_CAL_PURGE = "val_cal_purge_v1"
SPLIT_ALGORITHM_WINDOW_PURGE = "window_purge_v1"

# The window purge's embargo floor, in calendar days, and the trading-day horizon it
# was measured at. The (h*7+4)//5 formula counts weekends only, so at h=252 it gives
# 353 while a 252-bar span on gmk's SPY calendar measures 365-370 calendar days (short
# in 2503/2503 start dates; see the PurgeInfeasibleError text in `_walk_forward_split`).
# 370 is the longest 252-bar span on gmk's SPY calendar (2020-07-27..2026-10-14). Under
# window_purge_v1, E = max(purge_embargo_days if set else the formula, 370): unset gives
# 370 for h <= 252 (the formula gives 353 at h=252), an explicit value >= 370 is used as
# given. E is the STRUCTURAL cut and does not by itself bound every label: labels are
# built per ticker over that ticker's OWN bars (`closes.shift(-horizon)` in
# `_build_feature_matrix`), so a ticker with missing bars spans more calendar days than
# the exchange calendar. Measured read-only on gmk's live price store (all 455 tickers,
# bars 2020-07..2026-10-14): the longest 252-bar span is 371 days, for MTD only (8
# start dates); every other ticker is <= 370. Any future data gap would exceed any fixed
# E, so `_walk_forward_split` also drops each row whose EFFECTIVE label end reaches the
# next window: the per-date max over the whole panel, since every target is formed per
# date across the cross-section. Its post-condition (`_assert_window_purged`) checks the
# same ends. The CPCV/PBO folds still purge on E only (a documented limit). Above h=252
# the window purge still REFUSES: the SPY span
# above ceil(h*370/252) was measured at 90 of h=1..759 (h=254: 374 > 373; h=260: 383 >
# 382), so neither the structural cut nor its scaling is measured there.
WINDOW_PURGE_MIN_EMBARGO_DAYS = 370
WINDOW_PURGE_MEASURED_HORIZON_DAYS = 252


def split_algorithm_for(config: EquitiesTrainerConfig) -> str:
    """The split ``_walk_forward_split`` runs for ``config``: the ONE selector.

    The split branch, the embargo floor and the metadata stamp all read the flag
    through this function, so the stamp cannot name a split that did not run.
    """
    return SPLIT_ALGORITHM_WINDOW_PURGE if config.window_purge else SPLIT_ALGORITHM_VAL_CAL_PURGE


# Columns of the assembled panel that are NEVER features: the row keys, the raw label,
# and each row's label-end date (`label_end`, read only by the window purge). Every
# feature column is selected as "not in this set" in `_build_feature_matrix`.
NON_FEATURE_COLUMNS = frozenset(
    {
        "_ticker",
        "_date",
        "_fwd_return",
        "_label_end",
        "ticker",
        "date",
        "fwd_return",
        "label_end",
    }
)


def _factor_window_end(row_dates: pd.Series, factor_index: pd.Index, horizon: int) -> pd.Series:
    """The session each row's residualization factor window closes on (NaT if empty).

    ``TargetGenerator.residualize_with_betas`` subtracts ``betas @ factor_cum``, where
    ``factor_cum`` compounds ``factors.loc[dt_day:].iloc[1 : horizon + 1]``: the
    ``horizon`` FACTOR sessions after the row's day, on the factor frame's own index.
    On a factor index that has every session, that window closes on the same bar as a
    full-calendar ticker's label. On one MISSING sessions (an ETF-constructed frame
    whose SPY/sector bars skip a day) it closes later. This is the same slice:
    ``start`` is where ``loc[dt_day:]`` begins, and the window is positions
    ``start+1 .. start+horizon``, truncated at the end of the frame.
    """
    from sibyl.civil import Basis, civil_day_index

    fidx = civil_day_index(pd.DatetimeIndex(factor_index), Basis.NYSE_SESSION).sort_values()
    days = civil_day_index(pd.DatetimeIndex(row_dates), Basis.NYSE_SESSION)
    start = np.asarray(fidx.searchsorted(days, side="left"))
    last = np.minimum(start + horizon, len(fidx) - 1)
    has_window = start + 1 <= len(fidx) - 1
    ends = pd.Series(pd.NaT, index=row_dates.index, dtype="datetime64[ns, UTC]")
    if has_window.any():
        ends.loc[has_window] = fidx[last[has_window]].tz_convert("UTC")
    return ends


def _effective_label_end(
    dates: pd.Series, own_label_end: pd.Series, factor_end: pd.Series | None
) -> pd.Series:
    """Each row's EFFECTIVE label end under window_purge_v1: the per-DATE max.

    Every equities target is formed per date across the cross-section, on the full
    panel, before the split. ``cross_sectional`` applies a per-date sector median,
    per-date winsor quantiles and a per-date percentile rank; ``binary`` compares to
    the per-date median. So a row's target reads every same-date peer's label, and in
    effect closes on the latest of them. Grouping by (date, sector) would be tighter
    for the sector median alone. The date max is simpler and conservative: it also
    covers the winsor and the rank, which span sectors. ``factor_end`` (residualization's
    factor window, ``_factor_window_end``) joins the max when given. The caller computes
    this on the panel the target was built from, BEFORE any row subset (data_end_date
    clip, quality gate), so a peer filtered out after the target was built still counts.
    """
    row_end = own_label_end
    if factor_end is not None:
        row_end = own_label_end.where(factor_end.isna() | (own_label_end >= factor_end), factor_end)
    return row_end.groupby(dates).transform("max")


def _refuse_unmeasured_sibling_horizons(config: EquitiesTrainerConfig) -> None:
    """Under window_purge_v1, refuse a multi-horizon sibling above 252 before training.

    Each sibling inherits the split and would refuse on its own, but only AFTER the
    primary model trained, and ``_train_multi_horizon_siblings`` swallows a sibling's
    exception into a warning, so the run would exit 0 without the sibling. Called at
    the top of ``train()``, before any data is loaded.
    """
    if split_algorithm_for(config) != SPLIT_ALGORITHM_WINDOW_PURGE:
        return
    if not (config.multi_horizon and config.multi_horizon_set):
        return
    above = sorted(
        h for h in config.multi_horizon_set if int(h) > WINDOW_PURGE_MEASURED_HORIZON_DAYS
    )
    if above:
        raise ValueError(
            f"window_purge refuses multi_horizon_set horizons {above}: the window purge "
            f"is measured only up to h={WINDOW_PURGE_MEASURED_HORIZON_DAYS}, so each of "
            f"these siblings would refuse after the primary model trained, and the sibling "
            f"loop would swallow the refusal. Drop them, or train without window_purge."
        )


def _best_iteration_of(model: Any) -> int | None:
    """Early-stopping iteration of a fitted estimator, or None.

    LightGBM's sklearn API exposes ``best_iteration_``; XGBoost's exposes
    ``best_iteration``. Recorded per artifact because on the shared-calendar basis the
    v7 recipe stops at 2-16 trees, so a candidate-vs-incumbent ΔIC can be a
    ``best_iteration`` artifact rather than a feature effect — a paired trial must
    read this before it reads ΔIC (VS-10 pre-registration).
    """
    for attr in ("best_iteration_", "best_iteration"):
        value = getattr(model, attr, None)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


class EquitiesModelTrainer:
    """Train XGBoost model for stock outperformance prediction.

    Produces artifacts:
    - model.json: XGBClassifier for outperformance probability
    - feature_names.json: Ordered feature names used in training
    - feature_importance.json: Sorted feature importance
    - venn_abers.json: Venn-ABERS conformal calibrator
    - beta_cal.json: 3-param beta calibrator
    - metadata.json: Hyperparams, metrics, training info
    """

    MAX_WORKERS = 8

    def __init__(self, config: EquitiesTrainerConfig | None = None) -> None:
        self.config = config or EquitiesTrainerConfig()
        self.output_dir = Path(self.config.output_dir)
        # VS-10 sidecar stash — filled by `_evaluate_cross_sectional`, persisted by
        # `_save_artifacts`. Reset here so a reused instance cannot carry one run's
        # series into another's artifact directory.
        self._rank_ic_series: dict[str, list[Any]] | None = None
        self._test_predictions: pd.DataFrame | None = None
        self._best_iteration: int | None = None
        # Provenance the VS-10 trial validates: the exact meta columns this run
        # appended (so a consumer never has to guess them from a name suffix) and the
        # FeatureStore-adopted columns injected from PG (a live dependency that must be
        # identical across the arms of a paired trial).
        self._meta_feature_columns: list[str] = []
        self._injected_adopted_features: list[str] = []

    def train(self, *, progress_cb: Any = None) -> dict[str, Any]:
        """Run the full training pipeline.

        Args:
            progress_cb: Optional callback(current, total) for progress.

        Returns:
            Dictionary with evaluation metrics.
        """
        _refuse_unmeasured_sibling_horizons(self.config)

        import xgboost as xgb

        start_time = time.time()
        cfg = self.config
        is_cross_sectional = cfg.mode == "cross_sectional"

        # Step 1: Load data
        logger.info("Step 1/8: Loading data from parquet store...")
        from sibyl.domains.equities.data.store import EquityDataStore
        from sibyl.domains.equities.data.universe import EquityUniverse

        store = EquityDataStore(cfg.data_dir)
        universe = EquityUniverse()
        fixed_tickers: list[str] | None = None
        if cfg.universe_file:
            path = Path(cfg.universe_file)
            if not path.exists():
                raise ValueError(f"Universe file not found: {path}")
            fixed_tickers = [
                line.strip().upper()
                for line in path.read_text().splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            if not fixed_tickers:
                raise ValueError(f"Universe file is empty: {path}")
            logger.info("Using fixed universe from %s (%d tickers)", path, len(fixed_tickers))

        # Step 2: Build feature matrix + targets
        logger.info("Step 2/8: Building feature matrix (mode=%s)...", cfg.mode)
        feature_df, target_series = self._build_feature_matrix(
            store,
            universe,
            progress_cb=progress_cb,
            tickers=fixed_tickers,
        )

        # Leakage cutoff (ADR-021 flywheel truth-instrument). When a tournament scores
        # this variant OUT-OF-SAMPLE at score_as_of, it must not have trained on any row
        # whose 252d forward-return LABEL overlaps the scoring window. The caller sets
        # cfg.data_end_date = score_as_of - horizon, so the newest kept label realizes at
        # exactly score_as_of (no overlap). The (ticker, date) panel is the single conduit
        # for every feature + target, so clipping it here embargoes ALL of them at once.
        if cfg.data_end_date:
            _dates = feature_df.index.get_level_values("date")
            _cutoff = pd.Timestamp(cfg.data_end_date)
            _tz = getattr(_dates, "tz", None)
            if _tz is not None and _cutoff.tzinfo is None:
                _cutoff = _cutoff.tz_localize(_tz)
            elif _tz is None and _cutoff.tzinfo is not None:
                _cutoff = _cutoff.tz_localize(None)
            _keep = _dates <= _cutoff
            _before = len(feature_df)
            feature_df = feature_df[_keep]
            target_series = target_series[_keep]
            self._keep_label_end_rows(feature_df.index)
            logger.info(
                "Leakage embargo: data_end_date=%s clipped %d -> %d training rows",
                _cutoff.date(),
                _before,
                len(feature_df),
            )
            if len(feature_df) < cfg.min_samples:
                raise ValueError(
                    f"data_end_date={cfg.data_end_date} leaves {len(feature_df)} training "
                    f"rows (< min_samples={cfg.min_samples}); cutoff too aggressive for the "
                    f"available history"
                )

        if cfg.feature_allowlist_file:
            path = Path(cfg.feature_allowlist_file)
            if not path.exists():
                raise ValueError(f"Feature allowlist file not found: {path}")
            allow = [
                line.strip()
                for line in path.read_text().splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
            if not allow:
                raise ValueError(f"Feature allowlist file is empty: {path}")
            before = len(feature_df.columns)
            allow_set = set(allow)
            keep_cols = [c for c in feature_df.columns if c in allow_set]
            if len(keep_cols) < 10:
                raise ValueError(f"Allowlist kept too few features ({len(keep_cols)}).")
            feature_df = feature_df[keep_cols]
            logger.info(
                "Applied feature allowlist %s: %d -> %d features",
                path,
                before,
                len(keep_cols),
            )

        # Quality exclusion gate (AQR: "avoiding the worst > distinguishing good from great")
        if cfg.quality_gate_pct > 0 and "quality_composite" in feature_df.columns:
            before = len(feature_df)
            # Per-date quality threshold: exclude bottom N% within each date slice
            qc = feature_df["quality_composite"]
            # Group by date level of the MultiIndex (ticker, date)
            date_level = (
                feature_df.index.get_level_values("date")
                if "date" in feature_df.index.names
                else None
            )
            if date_level is not None:
                thresholds = feature_df.groupby(level="date")["quality_composite"].transform(
                    lambda s: s.quantile(cfg.quality_gate_pct)
                )
                mask = qc >= thresholds
            else:
                threshold = qc.quantile(cfg.quality_gate_pct)
                mask = qc >= threshold
            # Also keep rows where quality_composite is NaN (don't penalize missing data)
            mask = mask | qc.isna()
            feature_df = feature_df.loc[mask]
            target_series = target_series.loc[feature_df.index]
            self._keep_label_end_rows(feature_df.index)
            after = len(feature_df)
            logger.info(
                "Quality gate (bottom %.0f%%): %d -> %d samples (dropped %d)",
                cfg.quality_gate_pct * 100,
                before,
                after,
                before - after,
            )

        if len(feature_df) < cfg.min_samples:
            raise ValueError(
                f"Insufficient data: {len(feature_df)} samples "
                f"(minimum {cfg.min_samples}). Ingest more data first."
            )

        logger.info(
            "Feature matrix: %d samples x %d features",
            len(feature_df),
            len(feature_df.columns),
        )

        # Step 3: Walk-forward split
        logger.info("Step 3/8: Walk-forward temporal split...")
        X_train, X_val_es, X_val_cal, X_test, y_train, y_val_es, y_val_cal, y_test = (
            self._walk_forward_split(
                feature_df, target_series, label_end=getattr(self, "_label_end", None)
            )
        )

        logger.info(
            "Split: %d train, %d val_es, %d val_cal, %d test",
            len(X_train),
            len(X_val_es),
            len(X_val_cal),
            len(X_test),
        )

        # Replace inf with NaN -- XGBoost handles NaN natively
        X_train = X_train.replace([np.inf, -np.inf], np.nan)
        X_val_es = X_val_es.replace([np.inf, -np.inf], np.nan)
        X_val_cal = X_val_cal.replace([np.inf, -np.inf], np.nan)
        X_test = X_test.replace([np.inf, -np.inf], np.nan)

        # Step 3b: Meta-features added BEFORE Boruta (needs raw values).
        # Rank normalization applied AFTER Boruta (preserves Boruta signal detection).

        # Step 3c: Feature meta-features (v8 alpha lever)
        if cfg.use_meta_features:
            logger.info(
                "Adding meta-features for top %d features...",
                cfg.meta_feature_top_n,
            )
            X_train, X_val_es, X_val_cal, X_test = self._add_meta_features(
                X_train,
                X_val_es,
                X_val_cal,
                X_test,
                top_n=cfg.meta_feature_top_n,
            )

        # Step 4: Sample weights (exponential decay + optional regime conditioning)
        logger.info("Step 4/8: Computing sample weights...")
        sample_weights = self._exponential_weights(
            X_train.index.get_level_values("date"),
            cfg.sample_weight_halflife_days,
        )

        # Regime-conditional weighting: upweight same-regime training samples
        if cfg.regime_weight_alpha > 0.0 and "regime_state" in X_train.columns:
            train_dates = X_train.index.get_level_values("date")
            # Build regime series from training data
            regime_col = X_train["regime_state"].copy()
            regime_col.index = train_dates
            regime_series = regime_col.dropna().astype(int)

            if not regime_series.empty:
                # Current regime = regime at test-period start
                test_dates = X_test.index.get_level_values("date")
                test_start = test_dates.min()

                # Get regime at test start from the regime column
                pre_test = regime_series[regime_series.index <= test_start]
                if not pre_test.empty:
                    current_regime = int(pre_test.iloc[-1])
                    regime_multipliers = self._compute_regime_weights(
                        train_dates,
                        regime_series,
                        current_regime,
                        cfg.regime_weight_alpha,
                    )
                    sample_weights = sample_weights * regime_multipliers

        # Compose per-ticker sample-uniqueness (AFML Ch.4) into the weights so
        # overlapping forward-return labels don't dominate training. Opt-in;
        # multiplicative with the decay/regime weights (preserves their shape).
        if cfg.use_sample_uniqueness:
            uniq = self._uniqueness_weights(X_train)
            sample_weights = sample_weights * uniq
            logger.info(
                "Applied per-ticker sample-uniqueness weights (mean=%.3f, min=%.3f, max=%.3f)",
                float(np.mean(uniq)),
                float(np.min(uniq)),
                float(np.max(uniq)),
            )

        # Step 5a: Pre-Boruta NaN column pruning
        # Drop features that are >nan_threshold NaN in training set.
        # Options/IV features use a separate, more permissive threshold
        # since many stocks lack liquid options data.
        OPTIONS_FEATURE_PREFIXES = (
            "iv_",
            "options_",
            "uw_premium",
            "uw_max_pain",
            "uw_oi_",
            "uw_options_",
            "uw_gamma",
            "uw_seasonality",
            "pc_ratio",
        )
        feature_names = list(X_train.columns)
        nan_frac = X_train.isna().mean()

        sparse_cols = []
        for col in feature_names:
            frac = nan_frac[col]
            is_options = any(col.startswith(p) for p in OPTIONS_FEATURE_PREFIXES)
            threshold = cfg.options_nan_threshold if is_options else cfg.nan_threshold
            if frac > threshold:
                sparse_cols.append(col)

        # Capture per-feature health BEFORE pruning so the saved artifact
        # records the pre-prune state. Future runs compare this to detect
        # silent degradation — a feature that suddenly crosses from
        # <10% NaN to >50% NaN is the FMP-field-migration class of bug
        # (see #304 / task #66). Without this artifact the prune step's
        # INFO log was the only signal — too easy to miss.
        # Distribution stats per feature (#69 — catches the wrong-value
        # class of bug that NaN-rate alone misses). The 2026-05-21 PR
        # #304's 300x-scaled fmp_fcf_yield_ttm wasn't NaN — it was just
        # wrong-by-300x (FMP's per-share dollar amount substituted for
        # the yield). NaN-rate looked fine. Distribution-vs-prior would
        # have flagged it: a feature whose mean jumps from 0.03 to 8.78
        # between runs is suspicious regardless of NaN coverage.
        #
        # Skip stats for non-numeric columns (categoricals via dtype.kind
        # not in 'fc'). pandas describe() returns NaN for all-NaN cols;
        # bound the result to JSON-serializable floats only.
        sparse_cols_set = set(sparse_cols)
        self._feature_health: dict[str, dict[str, Any]] = {}
        for col in feature_names:
            entry: dict[str, Any] = {
                "nan_rate": float(nan_frac[col]),
                "kept": col not in sparse_cols_set,
                "is_options": any(col.startswith(p) for p in OPTIONS_FEATURE_PREFIXES),
            }
            # Distribution stats — only for numeric, non-all-NaN columns.
            series = X_train[col]
            if series.dtype.kind in ("f", "i") and series.notna().any():
                desc = series.describe(percentiles=[0.01, 0.5, 0.99])

                # describe() can return numpy scalars or NaN; coerce to
                # plain float and drop non-finite (else JSON serialization
                # fails or downstream diff math breaks).
                def _to_float(x: Any) -> float | None:
                    try:
                        v = float(x)
                    except (TypeError, ValueError):
                        return None
                    return v if v == v and v not in (float("inf"), float("-inf")) else None

                entry["mean"] = _to_float(desc.get("mean"))
                entry["std"] = _to_float(desc.get("std"))
                entry["min"] = _to_float(desc.get("min"))
                entry["max"] = _to_float(desc.get("max"))
                entry["p1"] = _to_float(desc.get("1%"))
                entry["p50"] = _to_float(desc.get("50%"))
                entry["p99"] = _to_float(desc.get("99%"))
            self._feature_health[col] = entry

        if sparse_cols:
            logger.info(
                "Pruning %d/%d features with >NaN threshold: %s",
                len(sparse_cols),
                len(feature_names),
                sparse_cols[:10],  # log first 10 as sample
            )
            keep_cols = [c for c in feature_names if c not in sparse_cols]
            X_train = X_train[keep_cols]
            X_val_es = X_val_es[keep_cols]
            X_val_cal = X_val_cal[keep_cols]
            X_test = X_test[keep_cols]
            feature_names = keep_cols

        # Step 5b: Feature selection via Boruta+SHAP
        boruta_result = None

        if cfg.use_boruta:
            logger.info("Step 5/8: Running Boruta+SHAP feature selection...")
            try:
                from sibyl.learning.boruta_shap import BorutaSHAPSelector

                selector = BorutaSHAPSelector(
                    n_iterations=20,
                    mode="regression" if is_cross_sectional else "classification",
                    random_state=cfg.random_state,
                )
                boruta_result = selector.run(
                    X_train.values,
                    y_train.values,
                    feature_names=feature_names,
                )
                selected = boruta_result.selected
                if len(selected) >= 10:
                    logger.info(
                        "Boruta selected %d/%d features (rejected %d, tentative %d)",
                        len(selected),
                        len(feature_names),
                        len(boruta_result.rejected),
                        len(boruta_result.tentative),
                    )
                    feature_names = selected
                    X_train = X_train[feature_names]
                    X_val_es = X_val_es[feature_names]
                    X_val_cal = X_val_cal[feature_names]
                    X_test = X_test[feature_names]
                else:
                    logger.warning(
                        "Boruta selected only %d features, keeping all %d",
                        len(selected),
                        len(feature_names),
                    )
            except Exception:
                logger.warning(
                    "Boruta feature selection failed, using all features",
                    exc_info=True,
                )
        else:
            logger.info("Step 5/8: Skipping Boruta (disabled)...")

        # Step 5b: Causal feature selection (optional post-Boruta pruning)
        if cfg.use_causal and len(feature_names) > 5:
            try:
                from sibyl.learning.causal_selector import CausalFeatureSelector

                logger.info(
                    "Step 5b: Causal feature selection (PC algorithm, %d features)...",
                    len(feature_names),
                )
                causal_selector = CausalFeatureSelector()
                causal_result = causal_selector.select(
                    X_train[list(feature_names)],
                    y_train,
                )
                causal_features = causal_result.causal_features
                if causal_features and len(causal_features) >= 5:
                    n_before = len(feature_names)
                    feature_names = list(causal_features)
                    X_train = X_train[feature_names]
                    X_val_es = X_val_es[feature_names]
                    X_test = X_test[feature_names]
                    X_val_cal = X_val_cal[feature_names]
                    logger.info(
                        "Causal selection: %d → %d features",
                        n_before,
                        len(feature_names),
                    )
                else:
                    logger.info("Causal selection returned < 5 features, keeping Boruta set")
            except Exception:
                logger.warning(
                    "Causal feature selection failed, keeping current set",
                    exc_info=True,
                )

        # Step 5c: Cross-sectional rank normalization (v8 alpha lever)
        # Applied AFTER Boruta so feature selection uses raw signal magnitudes.
        # Tree models (LightGBM/XGBoost) handle rank-normalized data natively.
        if cfg.rank_normalize:
            logger.info("Applying cross-sectional rank normalization (post-Boruta)...")
            for df_split in [X_train, X_val_es, X_val_cal, X_test]:
                if "date" in df_split.index.names:
                    cols = list(feature_names)
                    valid_cols = [c for c in cols if c in df_split.columns]
                    if valid_cols:
                        ranked = df_split[valid_cols].groupby(level="date").rank(pct=True)
                        df_split[valid_cols] = ranked

        # Step 6: Train model
        is_lambdarank = cfg.model_type == "lambdarank"

        if is_lambdarank and is_cross_sectional:
            logger.info("Step 6/8: Training LightGBM LambdaRank (NDCG)...")
            model = self._train_lambdarank(
                X_train,
                y_train,
                X_val_es,
                y_val_es,
                sample_weights,
                list(feature_names),
            )
        else:
            params = {
                **cfg.xgb_params,
                "n_estimators": cfg.n_estimators,
                "n_jobs": -1,  # use all CPU cores
                "tree_method": "hist",  # fastest for CPU training
            }

            if is_cross_sectional:
                logger.info("Step 6/8: Training XGBoost regressor (cross-sectional rank)...")
                model = xgb.XGBRegressor(
                    **params,
                    early_stopping_rounds=(
                        cfg.early_stopping_rounds if cfg.use_early_stopping else None
                    ),
                    random_state=cfg.random_state,
                    eval_metric="rmse",
                    objective="reg:squarederror",
                )
            else:
                logger.info("Step 6/8: Training XGBoost classifier (binary)...")
                model = xgb.XGBClassifier(
                    **params,
                    early_stopping_rounds=(
                        cfg.early_stopping_rounds if cfg.use_early_stopping else None
                    ),
                    random_state=cfg.random_state,
                    eval_metric="logloss",
                )

            self._fit_with_early_stopping(
                model,
                X_train,
                y_train,
                X_val_es,
                y_val_es,
                sample_weight=sample_weights,
            )

        # Step 7: Calibrate / Evaluate
        venn_abers = None
        beta_cal = None

        if is_cross_sectional:
            logger.info("Step 7/8: Computing Rank IC on validation set...")
            # No calibration needed for regression - evaluate with Rank IC
        else:
            logger.info("Step 7/8: Calibrating predictions...")
            val_cal_probs = model.predict_proba(X_val_cal)[:, 1]
            venn_abers = self._fit_venn_abers(val_cal_probs, y_val_cal.values)
            beta_cal = self._fit_beta_calibration(val_cal_probs, y_val_cal.values)

        # Step 8: Evaluate on test set
        logger.info("Step 8/8: Evaluating on test set...")
        if is_cross_sectional:
            metrics = self._evaluate_cross_sectional(model, X_test, y_test)
        else:
            metrics = self._evaluate(model, X_test, y_test)

        # Feature importance
        feature_importance = {
            f: float(v) for f, v in zip(feature_names, model.feature_importances_)
        }

        # PBO validation (v8: hard gate against overfitting)
        if cfg.compute_pbo:
            logger.info("Computing PBO (Probability of Backtest Overfitting)...")
            pbo_result = self._compute_pbo(
                model,
                X_train,
                y_train,
                list(feature_names),
                sample_weights,
            )
            pbo_val = pbo_result.get("pbo")
            pbo_n_splits = int(pbo_result.get("n_splits", 0) or 0)
            metrics["pbo"] = pbo_val
            metrics["pbo_n_splits"] = pbo_n_splits
            # FAIL CLOSED: a PBO that was never measured is not a pass.
            # These two keys are the gate's SHIPPING SURFACE — the autopilot
            # promotion path reads them back out of the artifact and refuses to
            # promote on a False (or absent) verdict.
            pbo_passed, pbo_reason = evaluate_pbo_gate(pbo_val, pbo_n_splits)
            metrics[PBO_GATE_PASSED_KEY] = pbo_passed
            metrics[PBO_GATE_REASON_KEY] = pbo_reason
            if pbo_passed:
                logger.info("%s", pbo_reason)
            else:
                logger.warning("%s Model saved but flagged.", pbo_reason)

        # Record v8 config flags in metrics for provenance
        metrics["residualize_target"] = cfg.residualize_target
        metrics["rank_normalize"] = cfg.rank_normalize
        metrics["use_meta_features"] = cfg.use_meta_features
        metrics["quality_gate_pct"] = cfg.quality_gate_pct

        # Save artifacts
        self._save_artifacts(
            classifier=model,
            feature_names=feature_names,
            feature_importance=feature_importance,
            venn_abers=venn_abers,
            beta_cal=beta_cal,
            metrics=metrics,
            boruta_result=boruta_result,
            n_features_original=len(feature_df.columns),
            training_time=time.time() - start_time,
        )

        # roadmap B2: save the feature-drift reference (PSI) over the final
        # training features (X_train is pruned to feature_names above), so the
        # model's predict_full can de-lever Kelly under drift. Fail-soft.
        from sibyl.monitoring.psi_monitor import save_psi_reference

        save_psi_reference(self.output_dir, X_train, feature_names)

        # Slice E1: dump the cross-sectional panel for downstream consumers
        # (DL-expert orchestrator at sibyl.domains.equities.dl_experts.train_all).
        # Best-effort — failures here don't break v7 retrain.
        self._dump_training_panel(feature_df, store)

        if is_cross_sectional:
            logger.info(
                "Training complete (cross-sectional): Rank IC=%.4f, "
                "IC IR=%.2f, NDCG=%.4f, L/S=%.4f, %d features, saved to %s",
                metrics.get("rank_ic", 0.0),
                metrics.get("rank_ic_ir", 0.0),
                metrics.get("ndcg", 0.0),
                metrics.get("long_short_return", 0.0),
                len(feature_names),
                self.output_dir,
            )
        else:
            logger.info(
                "Training complete: accuracy=%.1f%%, AUC=%.3f, Brier=%.4f, "
                "%d features, saved to %s",
                metrics["accuracy"] * 100,
                metrics["auc"],
                metrics["brier"],
                len(feature_names),
                self.output_dir,
            )

        # Phase 2: Train optional deep learning experts
        self._train_dl_experts(X_train, y_train, feature_names)

        # Multi-horizon blend: train additional horizon models as siblings
        if cfg.multi_horizon:
            self._train_multi_horizon_siblings(store, universe, fixed_tickers)

        return metrics

    def _train_multi_horizon_siblings(
        self,
        store: Any,
        universe: Any,
        tickers: list[str] | None,
    ) -> None:
        """Train companion horizon models for ensemble blending.

        When the primary model is 252d (value backbone), trains a 63d
        model (earnings catalyst overlay) as a sibling directory.
        The HorizonEnsemble auto-discovers these at inference time.
        """
        cfg = self.config
        primary_h = cfg.target_horizon_days

        # Define sibling horizons. Explicit override > heuristic.
        # Paper-trading workflows pass multi_horizon_set explicitly (e.g.
        # (30, 60, 90, 120) for the 5-horizon paper book per the
        # 2026-05-21 audit G2); training-only callers fall through to
        # the E2 shadow slate ([21, 63]) for offline IC comparison.
        if cfg.multi_horizon_set:
            siblings = [h for h in cfg.multi_horizon_set if h != primary_h]
        elif primary_h >= 252:
            siblings = [21, 63]  # E2 shadow slate
        elif primary_h >= 126:
            siblings = [21, 252]
        else:
            siblings = [63, 126, 252]

        base_dir = Path(cfg.output_dir)

        for horizon in siblings:
            sibling_dir = base_dir.parent / f"{base_dir.name}_{horizon}d"
            logger.info(
                "Multi-horizon: training %dd sibling model -> %s",
                horizon,
                sibling_dir,
            )

            try:
                sibling_config = EquitiesTrainerConfig(
                    data_dir=cfg.data_dir,
                    output_dir=str(sibling_dir),
                    universe_file=cfg.universe_file,
                    feature_allowlist_file=cfg.feature_allowlist_file,
                    mode=cfg.mode,
                    target_horizon_days=horizon,
                    model_type=cfg.model_type,
                    use_boruta=cfg.use_boruta,
                    expanding_window=cfg.expanding_window,
                    use_causal=cfg.use_causal,
                    quality_gate_pct=cfg.quality_gate_pct,
                    # The run's validation window carries to its siblings: without it a
                    # `--val-years 3` run trained 252d siblings at the default 1 year, which
                    # refuses (PurgeInfeasibleError) and the except below swallows (#2531).
                    val_years=cfg.val_years,
                    # The split algorithm carries for the same reason (#2143).
                    window_purge=cfg.window_purge,
                    multi_horizon=False,  # prevent recursion
                )
                sibling_trainer = EquitiesModelTrainer(config=sibling_config)
                sibling_metrics = sibling_trainer.train()
                logger.info(
                    "Multi-horizon %dd done: Rank IC=%.4f",
                    horizon,
                    sibling_metrics.get("rank_ic", 0.0),
                )
            except Exception:
                logger.warning("Multi-horizon %dd training failed", horizon, exc_info=True)

    def _keep_label_end_rows(self, index: pd.Index) -> None:
        """Subset ``self._label_end`` to the rows ``train()`` kept, in lockstep with them.

        Only a subset: the values were fixed by the build on the FULL panel (ON, the
        per-date max over every row the target was built from), so a row dropped here
        still counts in the end of every peer on its date. ``_aligned_label_end``
        refuses a series whose keys differ from the feature rows', so a row subset that
        forgot this call fails closed instead of purging on a stale panel.
        """
        label_end = getattr(self, "_label_end", None)
        if label_end is not None:
            self._label_end = label_end.reindex(index)

    def _build_feature_matrix(
        self,
        store: Any,
        universe: Any,
        *,
        progress_cb: Any = None,
        tickers: list[str] | None = None,
    ) -> tuple[pd.DataFrame, pd.Series]:
        """Build (ticker x date) feature matrix with forward-return targets.

        Args:
            store: EquityDataStore instance.
            universe: EquityUniverse instance.
            progress_cb: Optional callback for progress.
            tickers: Optional override for tickers to process.

        Returns:
            (feature_df, target_series) with MultiIndex (ticker, date).
        """
        from sibyl.domains.equities.extractor import EquitiesFeatureExtractor

        extractor = EquitiesFeatureExtractor()
        tickers = tickers if tickers is not None else universe.get_tickers()
        horizon = self.config.target_horizon_days

        # E1-OP-4: the per-(ticker, date) feature assembly lives in the shared
        # module equity_feature_assembly so the offline scorer (ValueScorer,
        # used by the tournament/soak) builds the SAME feature vector this
        # trainer does. These calls are byte-identical to the former inline
        # blocks -- proven by the golden test (scripts/_e4_golden_baseline.py).
        from sibyl.domains.equities import equity_feature_assembly as _efa

        ctx = _efa.build_shared_context(store, self.config)
        ctx.update(_efa.build_peer_context(store, tickers))

        all_rows: list[dict[str, Any]] = []
        ticker_returns: dict[str, pd.Series] = {}  # ticker -> date-indexed fwd returns
        ticker_daily_vol: dict[str, pd.Series] = {}  # ticker -> date-indexed trailing vol

        total = len(tickers)

        # ── SHARED SAMPLING CALENDAR (2026-08-02) ──────────────────────────────
        # Subsampling must be phased on ONE calendar, not per ticker.
        #
        # This used to be `all_dates[::step]` computed inside the loop below, from
        # each ticker's OWN date index starting at its OWN first date. Tickers with
        # different listing dates or different trading-day gaps therefore landed in
        # different phase classes and never co-occurred, so the "cross-sections" a
        # CROSS-SECTIONAL ranker trains and is scored on were an emergent accident
        # of listing dates and halt patterns.
        #
        # Measured on the live store before the fix: the median sampled date carried
        # 27 names out of 439, and `cross_sectional.compute_rank_ic` skips any date
        # with fewer than 10 — so rank IC was being averaged over hundreds of small,
        # easy ranking problems while the model is DEPLOYED to rank the full ~439.
        # Swapping the price store re-phased every ticker and moved the headline IC
        # from +0.124 to -0.044, which is what exposed this.
        #
        # The decorrelation intent is preserved exactly: every ticker still advances
        # `step` trading days between samples. Only the phase is now common.
        _cal: set[pd.Timestamp] = set()
        for _t in tickers:
            try:
                _p = store.load_prices(_t)
            except Exception:  # noqa: BLE001 — a ticker we cannot read simply
                continue  # contributes no dates; the main loop logs the skip
            if _p is None or _p.empty:
                continue
            # `utc=True` on BOTH sides of the eventual membership test. Without it a
            # universe whose frames disagree — one ticker tz-naive, the rest tz-aware
            # — makes `sorted(_cal)` below raise "Cannot compare tz-naive and
            # tz-aware timestamps" and takes down the whole training run, and the
            # `except` above does not cover it (it guards the LOAD, not the sort).
            # UTC is not an arbitrary choice: `_build_feature_matrix` already
            # normalises to `pd.to_datetime(df["_date"], utc=True)` further down, so
            # this makes the sampling key agree with the key the frame ends up with.
            _cal.update(pd.to_datetime(_p["date"], utc=True).tolist())
        _step = max(1, self.config.sample_frequency_days)
        # UNION, not intersection: an intersection collapses toward the
        # least-covered ticker and would silently shrink the calendar to whichever
        # name has the worst history. A ticker missing a bar on a shared date is
        # simply absent from that cross-section, which is what a real cross-section
        # looks like.
        _shared_calendar = set(sorted(_cal)[::_step])
        logger.info(
            "Shared sampling calendar: %d dates (every %d trading days) from a "
            "union of %d; per-ticker phasing retired",
            len(_shared_calendar),
            _step,
            len(_cal),
        )
        #: Tickers that matched NO shared date. A handful is normal (a name whose
        #: whole usable history post-dates the last sampled date). A large share is
        #: the signature of a key mismatch, and the cross-section would silently
        #: shrink rather than fail — the exact class of defect this fix ends.
        _no_shared_dates: list[str] = []

        for i, ticker in enumerate(tickers):
            if progress_cb:
                progress_cb(i, total)

            prices = store.load_prices(ticker)
            if prices.empty or len(prices) < horizon + 30:
                logger.debug(
                    "Skipping %s: insufficient price data (%d rows, horizon=%d)",
                    ticker,
                    len(prices),
                    horizon,
                )
                continue

            # E1-OP-4: per-ticker source frames (shared with the offline scorer).
            frames = _efa.load_ticker_frames(store, ticker)

            # Compute forward returns for target creation
            prices_sorted = prices.sort_values("date").reset_index(drop=True)
            closes = prices_sorted.set_index("date")["close"]
            fwd_return = closes.shift(-horizon) / closes - 1.0
            # The date of the bar each label closes on: `horizon` rows ahead on THIS
            # ticker's own bars, the same shift as the close above. A ticker with missing
            # bars spans more calendar days than the exchange calendar, so the window
            # purge reads this per row instead of trusting its fixed embargo.
            label_end_of = pd.Series(closes.index, index=closes.index).shift(-horizon)
            fwd_return = fwd_return.dropna()
            if fwd_return.empty:
                logger.warning(
                    "Skipping %s: no forward returns (len=%d, horizon=%d)",
                    ticker,
                    len(closes),
                    horizon,
                )
                continue
            ticker_returns[ticker] = fwd_return

            # Pre-compute trailing 60-day realized vol for vol-adjustment
            if self.config.vol_adjust:
                daily_ret = closes.pct_change().dropna()
                ticker_daily_vol[ticker] = daily_ret.rolling(60, min_periods=10).std()

            # Sample dates: subsample to reduce autocorrelation. With a
            # `horizon`-day forward return, consecutive daily samples overlap by
            # (horizon-1)/horizon, so sampling every N-th trading day yields
            # informationally independent observations.
            #
            # Phased on the SHARED calendar built above, so every ticker samples the
            # same days and a cross-section is a cross-section. Intersected with this
            # ticker's own valid forward-return index, so a name without a bar (or
            # without a complete label window) on a shared date is simply absent from
            # that cross-section rather than shifting its own phase to compensate.
            #
            # NORMALISED ON BOTH SIDES BEFORE THE MEMBERSHIP TEST. The calendar was
            # built through `pd.to_datetime`; this index was NOT — it inherits
            # whatever dtype `prices["date"]` happens to carry. Today both are
            # datetime64, so a raw comparison works. If one ticker's frame ever
            # arrives object-dtype, its keys stop hashing equal to the calendar's and
            # it contributes ZERO rows — silently, because a ticker with no shared
            # dates is indistinguishable from a ticker with a short history. The
            # post-loop `if not all_rows: raise` only catches the case where EVERY
            # ticker mismatches; a PARTIAL mismatch just deletes those names from the
            # cross-section, which is the defect this whole change exists to end.
            # Converting both sides removes the hazard instead of detecting it.
            #
            # `dt` stays the ORIGINAL index value: it is used for `fwd_return.loc[dt]`
            # and passed to `build_feature_row`, both of which want the frame's key.
            _keys = pd.to_datetime(fwd_return.index, utc=True)
            sample_dates = [
                d for d, k in zip(fwd_return.index, _keys, strict=True) if k in _shared_calendar
            ]
            if not sample_dates:
                # Legitimate for a name whose history post-dates the last sampled
                # date; a symptom when it happens broadly. Counted, so the summary
                # after the loop can state the scale instead of each name whispering.
                _no_shared_dates.append(ticker)

            for dt in sample_dates:
                row = _efa.build_feature_row(
                    store,
                    ctx,
                    frames,
                    ticker,
                    dt,
                    extractor=extractor,
                    prices=prices,
                    derived_formulas=self.config.derived_formulas,
                )
                if row is None:
                    continue
                features = row
                features["_ticker"] = ticker
                features["_date"] = dt
                features["_fwd_return"] = float(fwd_return.loc[dt])
                features["_label_end"] = label_end_of.loc[dt]
                all_rows.append(features)

        # Same shape as the shrinkage report below. `build_feature_row` logs the
        # FIRST gkx failure of each kind with its traceback and only COUNTS the
        # rest, so the tally has to be stated somewhere or the scale of a systemic
        # break is lost. End of the loop, so the count belongs to the run that
        # produced it.
        _efa.flush_gkx_failure_summary()

        # STATE THE SHRINKAGE. `if not all_rows` below catches only a TOTAL failure;
        # this names a partial one, which is the shape that actually happened (the
        # median cross-section carried 27 of 439 names and nothing said so for four
        # months). Reported as a proportion, because the number that matters is how
        # much of the universe reached the ranker, not how many names were odd.
        if _no_shared_dates:
            _share = len(_no_shared_dates) / max(1, len(tickers))
            logger.log(
                logging.WARNING if _share > 0.10 else logging.INFO,
                "%d/%d tickers (%.1f%%) matched NO shared sampling date%s",
                len(_no_shared_dates),
                len(tickers),
                100.0 * _share,
                (
                    " — above 10%, check that every price frame carries datetime "
                    f"dates; first few: {_no_shared_dates[:5]}"
                    if _share > 0.10
                    else " (short histories; expected)"
                ),
            )

        if not all_rows:
            raise ValueError("No samples extracted. Check that data is ingested.")

        # Build DataFrame
        df = pd.DataFrame(all_rows)
        df["date"] = pd.to_datetime(df["_date"], utc=True)
        df["ticker"] = df["_ticker"]
        df["fwd_return"] = df["_fwd_return"]
        # NOT a feature (dropped with the internal columns below): read only by the
        # window purge, through `self._label_end`.
        df["label_end"] = pd.to_datetime(df["_label_end"], utc=True)
        # Under window_purge_v1: the session each row's residualization factor window
        # closes on, when residualization ran (it can outrun the date's own label ends
        # only on a factor index that misses sessions; see `_factor_window_end`).
        factor_end_of_row: pd.Series | None = None

        # Residualize target: strip FF5+momentum factor exposure (v8 alpha lever)
        if self.config.residualize_target:
            logger.info("Residualizing forward returns against FF5+Mom factors...")
            try:
                from sibyl.domains.equities.data.factor_fetcher import (
                    FactorReturnFetcher,
                    construct_factors_from_etfs,
                )
                from sibyl.domains.equities.labeling import (
                    BasisMismatchError,
                    TargetGenerator,
                )

                tgt_gen = TargetGenerator(data_dir=self.config.data_dir)

                # Try Kenneth French data first, fall back to ETF construction
                try:
                    factor_fetcher = FactorReturnFetcher(cache_dir=self.config.data_dir)
                    factor_df = factor_fetcher.get_factors()
                except Exception:
                    logger.info("French data unavailable, constructing from sector ETFs")
                    factor_df = construct_factors_from_etfs(
                        ctx["spy_prices"], ctx["sector_etf_dict"]
                    )

                if not factor_df.empty:
                    # Build daily prices dict for per-stock beta estimation
                    daily_price_dict: dict[str, pd.DataFrame] = {}
                    for t in df["ticker"].unique():
                        p = store.load_prices(t)
                        if not p.empty:
                            daily_price_dict[t] = p

                    returns_for_resid = df[["date", "ticker", "fwd_return"]].copy()
                    residualized = tgt_gen.residualize_with_betas(
                        returns_for_resid,
                        daily_price_dict,
                        factor_df,
                        horizon=self.config.target_horizon_days,
                        window=252,
                    )
                    df["fwd_return"] = residualized["fwd_return"].values
                    if split_algorithm_for(self.config) == SPLIT_ALGORITHM_WINDOW_PURGE:
                        factor_end_of_row = _factor_window_end(
                            df["date"], factor_df.index, self.config.target_horizon_days
                        )
                    _n_moved = int(
                        (
                            residualized["fwd_return"].to_numpy()
                            != returns_for_resid["fwd_return"].to_numpy()
                        ).sum()
                    )
                    logger.info(
                        "Target residualized: %d/%d rows moved, mean shift %.4f",
                        _n_moved,
                        len(returns_for_resid),
                        residualized["fwd_return"].mean() - returns_for_resid["fwd_return"].mean(),
                    )
                    if _n_moved == 0:
                        # `train()` stamps `metrics["residualize_target"] =
                        # cfg.residualize_target` — the CONFIG, not the outcome —
                        # so an artifact trained on raw returns still reports the
                        # lever as on, and nothing downstream can tell.
                        # A mean shift of 0.0000 is what that looks like from the
                        # log, and it looked like that for five months (#2108).
                        logger.warning(
                            "residualize_target=True but residualization moved 0 of %d "
                            "rows — the target is the RAW forward return. Any ablation "
                            "against a non-residualized arm is comparing a model with "
                            "itself; see the tally logged by residualize_with_betas.",
                            len(returns_for_resid),
                        )
                else:
                    logger.warning("Empty factor returns, skipping residualization")
            except BasisMismatchError:
                # FAIL CLOSED. `raise` in the callee is only as loud as the
                # handler below lets it be, and that handler turns every
                # exception into raw targets under a residualized name — the
                # #2108 outcome, reached through the `except` instead of through
                # the silent `continue` it replaced. Raw returns are a
                # legitimate fallback for a factor download that failed; they
                # are not a fallback for two indexes that disagree about what a
                # day is, because nothing about the run makes that true. The
                # config flag stays on either way (`train()` line ~880 stamps
                # `metrics["residualize_target"] = cfg.residualize_target`), so
                # a swallowed mismatch is undetectable downstream.
                logger.error(
                    "Residualization basis mismatch — aborting instead of training on "
                    "raw targets that would be recorded as residualized. See #2108."
                )
                raise
            except Exception:
                logger.warning(
                    "Factor residualization failed, using raw returns",
                    exc_info=True,
                )

        # Compute target based on mode
        if self.config.mode == "cross_sectional":
            # Cross-sectional percentile rank: continuous [0, 1]
            from sibyl.domains.equities.cross_sectional import (
                build_regression_target,
            )

            returns_for_target = df[["date", "ticker", "fwd_return"]].copy()

            # Industry neutralization: subtract sector median per date
            sector_map_arg = None
            if self.config.sector_neutral:
                sector_map_arg = universe.sector_map
                logger.info(
                    "Applying sector neutralization (%d sectors)",
                    len(set(sector_map_arg.values())),
                )

            # Volatility adjustment: normalize by trailing 60-day realized vol
            vol_series = None
            if self.config.vol_adjust:
                vol_rows: list[float] = []
                for _, row in df.iterrows():
                    t = row["ticker"]
                    if t in ticker_daily_vol:
                        vol_s = ticker_daily_vol[t]
                        # Point-in-time: use vol as of this date
                        mask = vol_s.index <= row["date"]
                        trailing = vol_s.loc[mask]
                        if not trailing.empty and not np.isnan(trailing.iloc[-1]):
                            vol_rows.append(float(trailing.iloc[-1]))
                        else:
                            vol_rows.append(1.0)
                    else:
                        vol_rows.append(1.0)
                vol_series = pd.Series(vol_rows, index=df.index)
                logger.info(
                    "Applying vol adjustment: median vol=%.4f",
                    vol_series.median(),
                )

            target = build_regression_target(
                returns_for_target,
                sector_map=sector_map_arg,
                vol_series=vol_series,
                winsor_pct=self.config.target_winsor_pct,
            )
            target.index = df.index  # Align index
            if target.isna().any():
                raise ValueError("Cross-sectional target contains NaN values.")
            if float(target.min()) < -1e-9 or float(target.max()) > 1.0 + 1e-9:
                raise ValueError(
                    f"Cross-sectional target out of range: [{target.min()}, {target.max()}]"
                )
            logger.info(
                "Cross-sectional target: mean=%.3f, std=%.3f, winsor=%.3f",
                target.mean(),
                target.std(),
                self.config.target_winsor_pct,
            )
        else:
            # Binary target: outperform cross-sectional median
            grouped = df.groupby("date")["fwd_return"].transform("median")
            target = (df["fwd_return"] > grouped).astype(int)

        # Sector-relative fundamental features (Step 2)
        df = self._add_sector_relative_features(df, universe.sector_map)

        # Inject FeatureStore-adopted candidates (Path 1C, 2026-05-01).
        # Closes the alpha-discovery loop's last hop: features promoted
        # to "adopted" by Wedge 3A's auto_promote rule are re-evaluated
        # against current training data here and join the feature pool.
        # Soft-fails per feature; FS outage / missing formulas drop a
        # column but never block the retrain. Same wiring as the crypto
        # trainer (path 1B) and all other domain trainers (path 1D).
        from sibyl.learning.feature_injection import inject_adopted_features

        df, _injected = inject_adopted_features(df, domain="equities")
        self._injected_adopted_features = sorted(str(n) for n in _injected.injected)
        if _injected.injected:
            logger.info(
                "FS-injected adopted features: %s",
                _injected.injected,
            )

        # Drop internal columns
        feature_cols = [c for c in df.columns if c not in NON_FEATURE_COLUMNS]
        feature_df = df[feature_cols].copy()

        # Set multi-index (ticker, date) for temporal splitting
        feature_df.index = pd.MultiIndex.from_arrays(
            [df["ticker"], df["date"]],
            names=["ticker", "date"],
        )
        target.index = feature_df.index
        # Each row's label-end date, aligned to the feature rows but carried OUTSIDE the
        # feature frame, so no model can ever be fit on it. `_walk_forward_split` reads it
        # under window_purge_v1 only. OFF it is the row's OWN label end (unchanged). ON
        # it is the EFFECTIVE one: the per-date max over the whole panel the target was
        # built from (`_effective_label_end`), because every target mode is formed per
        # date across the cross-section. `train()` subsets it in lockstep with the rows.
        if split_algorithm_for(self.config) == SPLIT_ALGORITHM_WINDOW_PURGE:
            if factor_end_of_row is not None:  # built on the same rows, in the same order
                factor_end_of_row = pd.Series(factor_end_of_row.to_numpy(), index=df.index)
            label_end = _effective_label_end(df["date"], df["label_end"], factor_end_of_row)
        else:
            label_end = df["label_end"].copy()
        label_end.index = feature_df.index
        self._label_end = label_end

        logger.info(
            "Built feature matrix: %d samples, %d features, %d tickers, target mean=%.3f",
            len(feature_df),
            len(feature_cols),
            len(ticker_returns),
            target.mean(),
        )

        return feature_df, target

    # ------------------------------------------------------------------ #
    #  Sector-relative features                                          #
    # ------------------------------------------------------------------ #

    SECTOR_RELATIVE_BASES: list[str] = [
        "pe_ratio",
        "pb_ratio",
        "ev_ebitda",
        "roic",
        "roe",
        "gross_margin",
        "operating_margin",
        "debt_to_equity",
        "revenue_growth_yoy",
        "ret_3m",
    ]

    @staticmethod
    def _add_sector_relative_features(
        df: pd.DataFrame,
        sector_map: dict[str, str],
    ) -> pd.DataFrame:
        """Add sector-relative fundamental features.

        For each base feature, compute ``feature - median(sector, date)``.
        Sectors with <5 tickers on a given date are skipped (NaN).

        Args:
            df: Feature matrix with ``ticker`` and ``date`` columns.
            sector_map: ticker -> GICS sector name.

        Returns:
            DataFrame with 10 additional ``sr_*`` columns.
        """
        df = df.copy()
        df["_sector"] = df["ticker"].map(sector_map)

        for base in EquitiesModelTrainer.SECTOR_RELATIVE_BASES:
            col_name = f"sr_{base}"
            df[col_name] = np.nan

            if base not in df.columns:
                continue

            # Only compute for rows that have both a sector and a value
            mask = df["_sector"].notna() & df[base].notna()
            if not mask.any():
                continue

            # Sector-date group median, only for groups with ≥5 tickers
            grouped = df.loc[mask].groupby(["date", "_sector"])[base]
            sector_median = grouped.transform(
                lambda g: g.median() if len(g) >= 5 else np.nan,
            )
            df.loc[sector_median.index, col_name] = (
                df.loc[sector_median.index, base] - sector_median
            )

        df.drop(columns=["_sector"], inplace=True)
        logger.info(
            "Added %d sector-relative features",
            len(EquitiesModelTrainer.SECTOR_RELATIVE_BASES),
        )
        return df

    def _walk_forward_split(
        self,
        feature_df: pd.DataFrame,
        target: pd.Series,
        *,
        label_end: pd.Series | None = None,
    ) -> tuple[
        pd.DataFrame,
        pd.DataFrame,
        pd.DataFrame,
        pd.DataFrame,
        pd.Series,
        pd.Series,
        pd.Series,
        pd.Series,
    ]:
        """Walk-forward temporal split: train / val_es / val_cal / test.

        Split boundaries based on dates, not random:
        - test: most recent test_months
        - val: val_years before test
        - train: train_years before val

        The val set is further split 60/40 into val_es (early stopping)
        and val_cal (calibration), matching the NHL/MLB pattern.

        Two algorithms (``split_algorithm_for``; E is the purge embargo):
        - ``val_cal_purge_v1`` (default): val = [test_start - val_years*365,
          test_start); only val_cal is purged against test (#2185), val_es is not.
        - ``window_purge_v1`` (``window_purge=True``): val = [test_start - E -
          val_years*365, test_start - E), so no val_es or val_cal row is dated
          within E of test. E (370 unless ``purge_embargo_days`` > 370 is set) is the
          STRUCTURAL cut: 370 is the longest 252-bar span on gmk's SPY calendar, but a
          ticker with missing bars spans longer (all 455 tickers on gmk: max 371 days,
          MTD, 8 start dates). So after the E cut, each row's EFFECTIVE ``label_end``
          is read: the per-date max of the label-end bar over every row the target
          was built from (``_build_feature_matrix``; plus the residualization factor
          window when that ran), because every target mode is formed per date across
          the cross-section, so a row's target reads its same-date peers' labels. A
          train row whose effective label_end >= val_start and a val row whose
          effective label_end >= test_start are dropped too.
          ``_assert_window_purged`` checks the dates against E and the effective label
          ends against the boundaries. ``label_end`` is required ON (refused if
          missing, misaligned or carrying keys the rows lack) and ignored OFF. h above
          252 is refused when E is computed, before anything is cut. The CPCV/PBO
          folds still purge on E only (a documented limit).
        Both end train E days before val_start.
        """
        cfg = self.config
        algorithm = split_algorithm_for(cfg)
        dates = feature_df.index.get_level_values("date")
        max_date = dates.max()

        test_start = max_date - pd.Timedelta(days=cfg.test_months * 30)

        # Purge/embargo: the target is a `target_horizon_days`-TRADING-day
        # forward return, so a train sample dated within ~horizon of val_start
        # has a label window overlapping the validation period — textbook
        # overlapping-label leakage. Same span the CPCV folds purge with.
        embargo_days = self._purge_embargo_calendar_days()
        embargo = pd.Timedelta(days=embargo_days)

        if algorithm == SPLIT_ALGORITHM_WINDOW_PURGE:
            # The val -> test seam is purged at the WINDOW: validation ends one embargo
            # before test_start, and val_years counts the usable days before that.
            val_end = test_start - embargo
            val_start = val_end - pd.Timedelta(days=cfg.val_years * 365)
        else:
            val_end = test_start
            val_start = test_start - pd.Timedelta(days=cfg.val_years * 365)

        if cfg.expanding_window:
            train_start = dates.min()  # expanding: use all available history
        else:
            train_start = val_start - pd.Timedelta(days=cfg.train_years * 365)

        if algorithm == SPLIT_ALGORITHM_WINDOW_PURGE:
            logger.info(
                "Split %s: train < %s, val [%s, %s), test >= %s (embargo %dd)",
                algorithm,
                (val_start - embargo).isoformat(),
                val_start.isoformat(),
                val_end.isoformat(),
                test_start.isoformat(),
                embargo_days,
            )

        # Masks (train tail purged by `embargo` before val_start)
        train_mask = (dates >= train_start) & (dates < val_start - embargo)
        val_mask = (dates >= val_start) & (dates < val_end)
        test_mask = dates >= test_start

        row_label_end: pd.Series | None = None
        if algorithm == SPLIT_ALGORITHM_WINDOW_PURGE:
            # Label-end purge, AFTER the structural E cut. E is a calendar span; a
            # label closes `horizon` bars later on its OWN ticker, and a ticker with
            # missing bars spans more calendar days than E covers. The target is formed
            # per date across the cross-section, so each row is purged on its
            # EFFECTIVE end, the per-date max (built in `_build_feature_matrix`). A row
            # whose effective end is ON the next window's start is a leak
            # (`_assert_window_purged`).
            row_label_end = self._aligned_label_end(feature_df, label_end)
            ends = pd.DatetimeIndex(row_label_end)
            train_late = train_mask & np.asarray(ends >= val_start)
            val_late = val_mask & np.asarray(ends >= test_start)
            dropped = {"train": int(train_late.sum()), "val": int(val_late.sum())}
            train_mask = train_mask & ~train_late
            val_mask = val_mask & ~val_late
            self._window_purge_label_end_dropped = dropped
            logger.info(
                "Split %s: effective (per-date max) label-end purge dropped %d train and "
                "%d val rows beyond the %dd embargo",
                algorithm,
                dropped["train"],
                dropped["val"],
                embargo_days,
            )

        X_train = feature_df.loc[train_mask]
        y_train = target.loc[train_mask]
        X_val = feature_df.loc[val_mask]
        y_val = target.loc[val_mask]
        X_test = feature_df.loc[test_mask]
        y_test = target.loc[test_mask]

        if len(X_train) == 0:
            raise ValueError(
                f"Training set is empty after {embargo_days}-day purge embargo. "
                f"Need data before {(val_start - embargo).date()} "
                f"(val_start={val_start.date()}, embargo={embargo_days}d). "
                f"Available dates: {dates.min().date()} to {max_date.date()}"
            )
        if len(X_val) == 0 and algorithm == SPLIT_ALGORITHM_WINDOW_PURGE:
            raise ValueError(
                f"Validation set is empty under {algorithm}. Need data in "
                f"[{val_start.isoformat()}, {val_end.isoformat()}): the validation window "
                f"ends {embargo_days} days before test_start={test_start.isoformat()}"
            )
        if len(X_val) == 0:
            raise ValueError(
                f"Validation set is empty. Need data between "
                f"{val_start.date()} and {test_start.date()}"
            )

        # 3-way split of val: 60% for early stopping, 40% for calibration.
        # Use UNIQUE dates (not row count) so the cutoff is temporal, not
        # inflated by the number of tickers per date.
        val_dates_all = X_val.index.get_level_values("date").sort_values()
        unique_val_dates = val_dates_all.unique().sort_values()
        n_unique = len(unique_val_dates)
        val_es_date_idx = int(n_unique * 0.6)

        if val_es_date_idx == 0 or val_es_date_idx >= n_unique:
            logger.warning(
                "Insufficient val data for 3-way split (%d unique dates), "
                "using full val for both ES and calibration",
                n_unique,
            )
            X_val_es, y_val_es = X_val, y_val
            X_val_cal, y_val_cal = X_val, y_val
        else:
            # Sort by date, split temporally using the unique date cutoff
            val_sorted = X_val.sort_index(level="date")
            val_target_sorted = y_val.loc[val_sorted.index]

            es_cutoff_date = unique_val_dates[val_es_date_idx]
            es_mask = val_sorted.index.get_level_values("date") <= es_cutoff_date
            X_val_es = val_sorted[es_mask]
            y_val_es = val_target_sorted[es_mask]
            X_val_cal = val_sorted[~es_mask]
            y_val_cal = val_target_sorted[~es_mask]

            logger.info(
                "Val split: %d val_es (60%%), %d val_cal (40%%)",
                len(X_val_es),
                len(X_val_cal),
            )

        if algorithm == SPLIT_ALGORITHM_WINDOW_PURGE:
            # Check that the window did the purging, on the PRE-purge val_cal. If this
            # ran after the val_cal filter below, a window that leaked into val_cal
            # would be silently rescued by that filter and never seen.
            if row_label_end is None:  # an explicit raise, so `python -O` cannot strip it
                raise PurgeInfeasibleError(
                    f"{SPLIT_ALGORITHM_WINDOW_PURGE}: no label ends reached the "
                    f"post-condition, so the window purge cannot be verified."
                )
            self._assert_window_purged(
                train_dates=X_train.index.get_level_values("date"),
                val_es_dates=X_val_es.index.get_level_values("date"),
                val_cal_dates=X_val_cal.index.get_level_values("date"),
                train_label_end=pd.DatetimeIndex(row_label_end.reindex(X_train.index)),
                val_es_label_end=pd.DatetimeIndex(row_label_end.reindex(X_val_es.index)),
                val_cal_label_end=pd.DatetimeIndex(row_label_end.reindex(X_val_cal.index)),
                val_start=val_start,
                test_start=test_start,
                embargo=embargo,
            )

        # Purge val_cal tail: the calibration map (isotonic / beta / Venn-Abers)
        # must not be fit on labels whose forward-return window reaches into the
        # test period, or it learns from test-period outcomes and inflates test
        # calibration/IC.
        #
        # This purge FAILS CLOSED (#2185). It used to log a warning and return
        # val_cal UNPURGED whenever nothing would survive — and under the
        # production geometry (252-trading-day horizon -> 353-calendar-day
        # embargo, val_years=1) that fallback was the ONLY reachable branch, so
        # the purge was vacuous: it reported success while 100% of the
        # calibration rows still carried test-overlapping labels.
        #
        # val_cal is the LATER 40% of the val window, so the purge is feasible
        # only when the earliest val_cal date precedes test_start - embargo.
        # The val_es->test seam is the other half of the same geometry and is
        # tracked separately in #2143; it is NOT fixed here, and the older claim
        # that "early stopping is robust to it" was an unevidenced assertion
        # about the val_es->val_cal seam, not about the val_es->test seam that
        # actually matters. `window_purge=True` (window_purge_v1) is the #2143 fix:
        # its validation window ends at this cutoff, so under it this filter keeps
        # every row and the infeasible branch below cannot be reached.
        cal_dates = X_val_cal.index.get_level_values("date")
        cal_cutoff = test_start - embargo
        cal_keep = cal_dates < cal_cutoff
        n_cal = len(cal_dates)
        geometry = (
            f"Geometry: target_horizon_days={cfg.target_horizon_days} "
            f"(embargo={embargo_days}d), val_years={cfg.val_years}, "
            f"test_months={cfg.test_months}."
        )
        if algorithm == SPLIT_ALGORITHM_WINDOW_PURGE:
            geometry += f" split_algorithm={algorithm}."
        if n_cal == 0:
            # Reachable BEFORE the purge does anything: with few unique val
            # dates the 60/40 cut can leave val_cal empty (e.g. 2 unique dates
            # -> int(2*0.6)=1 -> es_mask covers both -> ~es_mask is empty).
            # The pre-#2185 code returned that empty set with a warning. Keep
            # this message separate: the infeasible-purge text below reports a
            # measured span and shortfall, and there is nothing here to measure.
            raise PurgeInfeasibleError(
                f"val_cal is EMPTY before the val_cal->test purge runs: the 60/40 "
                f"val split left no calibration rows (val window has too few unique "
                f"dates). {geometry} Refusing to return an empty calibration set."
            )
        if not cal_keep.any():
            shortfall = (cal_dates.min() - cal_cutoff).days  # measured, not derived
            raise PurgeInfeasibleError(
                f"val_cal->test purge is INFEASIBLE under this split geometry: all "
                f"{n_cal} calibration rows are dated at/after the purge cutoff, so "
                f"their forward-return label windows reach into the test period and "
                f"no row survives the purge. val_cal spans "
                f"{cal_dates.min().isoformat()}..{cal_dates.max().isoformat()}; the "
                f"purge cutoff is {cal_cutoff.isoformat()} "
                f"(test_start={test_start.isoformat()} minus the trainer's "
                f"{embargo_days}-calendar-day embargo), i.e. the earliest val_cal "
                f"date is {shortfall} days PAST the cutoff. {geometry} "
                f"NOTE: {embargo_days}d is the trainer's embargo, NOT a measurement "
                f"of the label window — `(h*7+4)//5` counts weekends only. At "
                f"h=252 the true window measures 365-370 calendar days against the "
                f"formula's 353 (short in 2503/2503 start dates, by up to 17: each "
                f"holiday costs a weekday AND its week-fraction, so the gap exceeds "
                f"the holiday count). The embargo is therefore a LOWER bound at long "
                f"horizons; at small h, in a window with no holidays, it can instead "
                f"over-purge. "
                f"Refusing to return a calibration set the embargo did not clean "
                f"(this was a logger.warning that fell through and kept the leaky "
                f"set). Ways out, all explicit: widen the val window so val_cal's "
                f"later 40% starts before the cutoff; shorten target_horizon_days; "
                f"set purge_embargo_days=0 to declare NO embargo at any seam (an "
                f"experiment knob, never production); or land the structural fix "
                f"that makes val_cal the EARLIER val slice "
                f"(docs/superpowers/plans/2026-06-15-v1.1-purge-gap.md Follow-up 0), "
                f"which is a modeling change requiring a paired retrain and gate."
            )

        X_val_cal = X_val_cal[cal_keep]
        y_val_cal = y_val_cal[cal_keep]
        self._assert_val_cal_purged(X_val_cal, y_val_cal, cal_cutoff)

        return X_train, X_val_es, X_val_cal, X_test, y_train, y_val_es, y_val_cal, y_test

    @staticmethod
    def _assert_val_cal_purged(
        X_val_cal: pd.DataFrame,
        y_val_cal: pd.Series,
        cal_cutoff: pd.Timestamp,
    ) -> None:
        """Post-condition of the val_cal->test purge — prove the effect, or raise.

        The filter above is one expression; this is the independent check that
        the expression did what it claims. Three ways it can be wrong. Only the
        first was ever observed silently (it is #2185); the other two are shapes
        a future edit to the mask could introduce, and nothing downstream would
        notice them either:

        1. a surviving row still dated at/after ``cal_cutoff`` (the purge did
           not purge — the #2185 fail-open, now unreachable via the raise but
           still reachable through any future edit to the mask);
        2. an empty calibration set (nothing left to calibrate on);
        3. ``X_val_cal`` and ``y_val_cal`` out of sync. The calibration fit
           consumes them POSITIONALLY (``model.predict_proba(X_val_cal)`` zipped
           against ``y_val_cal.values``), so a mask applied to one and not the
           other silently fits the map on mismatched labels rather than failing.
        """
        cal_dates = X_val_cal.index.get_level_values("date")
        if len(cal_dates) == 0:
            raise PurgeInfeasibleError(
                f"val_cal->test purge left an EMPTY calibration set "
                f"(cutoff={pd.Timestamp(cal_cutoff).isoformat()}); refusing to return it."
            )
        leaked = cal_dates >= cal_cutoff
        n_leaked = int(leaked.sum())
        if n_leaked:
            raise PurgeInfeasibleError(
                f"val_cal->test purge did NOT take effect: {n_leaked}/{len(cal_dates)} "
                f"surviving calibration rows are dated at/after the cutoff "
                f"{pd.Timestamp(cal_cutoff).isoformat()} (latest surviving date "
                f"{cal_dates.max().isoformat()}). A purge that cannot verify its own "
                f"effect must not report success."
            )
        if len(y_val_cal) != len(X_val_cal) or not X_val_cal.index.equals(y_val_cal.index):
            raise PurgeInfeasibleError(
                f"val_cal purge desynchronised features and labels: "
                f"{len(X_val_cal)} feature rows vs {len(y_val_cal)} label rows "
                f"(index match={X_val_cal.index.equals(y_val_cal.index)}). The "
                f"calibration fit zips them positionally, so this would silently "
                f"calibrate against the wrong labels."
            )

    @staticmethod
    def _aligned_label_end(feature_df: pd.DataFrame, label_end: pd.Series | None) -> pd.Series:
        """Each feature row's label-end date, aligned to ``feature_df``, or raise.

        The window purge cannot run without it: a row whose label end is unknown cannot
        be shown to close before the next window, so a missing series, a non-unique
        (ticker, date) key or a row with no label end fails closed. So does a series
        carrying keys no feature row has: it came from another panel, or a row subset
        in ``train()`` did not subset it (``_keep_label_end_rows``), and the reindex
        would otherwise drop those keys silently.
        """
        if label_end is None:
            raise PurgeInfeasibleError(
                f"{SPLIT_ALGORITHM_WINDOW_PURGE} needs each row's label_end (the date of "
                f"the bar its label closes on, from _build_feature_matrix) and none was "
                f"given; without it the purge cannot see a label that outruns its embargo."
            )
        if not feature_df.index.is_unique or not label_end.index.is_unique:
            raise PurgeInfeasibleError(
                f"{SPLIT_ALGORITHM_WINDOW_PURGE} cannot align label_end: the (ticker, date) "
                f"key is not unique."
            )
        aligned = label_end.reindex(feature_df.index)
        n_missing = int(aligned.isna().sum())
        if n_missing:
            raise PurgeInfeasibleError(
                f"{SPLIT_ALGORITHM_WINDOW_PURGE}: {n_missing}/{len(aligned)} rows have no "
                f"label_end, so their labels cannot be shown to close before the next window."
            )
        # Both keys are unique and every feature key is present, so any surplus length
        # is keys the feature rows do not have.
        n_extra = len(label_end) - len(aligned)
        if n_extra:
            raise PurgeInfeasibleError(
                f"{SPLIT_ALGORITHM_WINDOW_PURGE}: {n_extra} label_end key(s) have no feature "
                f"row; the label_end key set must EQUAL the feature rows' (a stale panel, "
                f"or a row subset that did not subset label_end)."
            )
        return aligned

    @staticmethod
    def _assert_window_purged(
        *,
        train_dates: pd.Index,
        val_es_dates: pd.Index,
        val_cal_dates: pd.Index,
        train_label_end: pd.Index,
        val_es_label_end: pd.Index,
        val_cal_label_end: pd.Index,
        val_start: pd.Timestamp,
        test_start: pd.Timestamp,
        embargo: pd.Timedelta,
    ) -> None:
        """Post-condition of ``window_purge_v1``: check both seams, or raise.

        Checked against the window boundaries, independently of the masks that built
        the split, two ways:

        - the structural cut: no train row dated at/after ``val_start - embargo`` and
          no val_es or val_cal row dated at/after ``test_start - embargo``;
        - each row's EFFECTIVE label end, the per-date max over the panel the target
          was built from (targets are cross-sectional per date, so a row's target
          reads its same-date peers' labels): no train row whose end is at/after
          ``val_start`` and no val_es or val_cal row whose end is at/after
          ``test_start``. A missing label end (NaT) or a label-end index that does
          not match its rows fails closed. This covers the walk-forward split only;
          the CPCV/PBO folds still purge on E alone (a documented limit).

        A row ON a cut is a leak: its label closes exactly on the next window's start.
        Runs on the PRE-purge val_cal, so the val_cal filter cannot hide a window that
        leaked. The label-end check does not depend on E being long enough: a ticker
        with missing bars whose label outruns E (gmk's MTD spans 371 days over 252
        bars, against E = 370) is caught here whatever E is.
        """
        seams = (
            ("train", train_dates, val_start - embargo, "val_start"),
            ("val_es", val_es_dates, test_start - embargo, "test_start"),
            ("val_cal", val_cal_dates, test_start - embargo, "test_start"),
        )
        label_seams = (
            ("train", train_dates, train_label_end, val_start, "val_start"),
            ("val_es", val_es_dates, val_es_label_end, test_start, "test_start"),
            ("val_cal", val_cal_dates, val_cal_label_end, test_start, "test_start"),
        )
        for name, dates, cutoff, boundary in seams:
            n_leaked = int((dates >= cutoff).sum())
            if n_leaked:
                raise PurgeInfeasibleError(
                    f"window purge did NOT take effect on {name}: {n_leaked}/{len(dates)} "
                    f"rows are dated at/after {pd.Timestamp(cutoff).isoformat()}, i.e. "
                    f"within the {embargo.days}-day embargo of {boundary}, so their "
                    f"forward-return label windows reach into the next window (latest "
                    f"{pd.Timestamp(dates.max()).isoformat()}). A purge that cannot verify "
                    f"its own effect must not report success."
                )
        for name, dates, ends, boundary_at, boundary in label_seams:
            ends = pd.DatetimeIndex(ends)
            if len(ends) != len(dates) or bool(ends.isna().any()):
                raise PurgeInfeasibleError(
                    f"window purge cannot verify {name}: {len(ends)} label-end dates for "
                    f"{len(dates)} rows, {int(ends.isna().sum())} missing. A row whose "
                    f"label end is unknown cannot be shown to close before {boundary}."
                )
            n_late = int((ends >= boundary_at).sum())
            if n_late:
                raise PurgeInfeasibleError(
                    f"window purge did NOT take effect on {name}: {n_late}/{len(ends)} "
                    f"rows carry a label that closes at/after {boundary}="
                    f"{pd.Timestamp(boundary_at).isoformat()} (latest label end "
                    f"{pd.Timestamp(ends.max()).isoformat()}), so they read the next "
                    f"window's prices. A purge that cannot verify its own effect must not "
                    f"report success."
                )

    def _purge_embargo_calendar_days(self) -> int:
        """The label horizon as CALENDAR days — the one purge unit here.

        ``target_horizon_days`` counts TRADING days; every date axis in
        this trainer (the walk-forward seams, the CPCV folds) is a
        calendar axis. Converting once, here, is what keeps a purge from
        being silently measured in the wrong unit — or, worse, in rows:
        the panel is ticker-major (``for ticker: for date:``), so row
        distance encodes ticker, not time.

        5 trading days ~= 7 calendar; ceil via integer arithmetic.
        ``purge_embargo_days`` overrides for experiments.

        Under ``window_purge_v1``, E = max(purge_embargo_days if set else the formula,
        ``WINDOW_PURGE_MIN_EMBARGO_DAYS``), at every seam including the CPCV folds:
        unset gives 370 for h <= 252 (the formula gives 353 at h=252), an explicit
        value >= 370 is used as given, and an explicit value below 370 is refused, not
        silently raised. 370 is the longest 252-bar span on gmk's SPY calendar. It is
        the structural cut, NOT a bound on every label: labels close ``horizon`` bars
        later on their own ticker, and a ticker with missing bars spans longer (all 455
        tickers on gmk, 2020-07..2026-10-14: max 371 days, MTD, 8 start dates). The
        walk-forward split also purges on each row's effective label end (the per-date
        max, since targets are cross-sectional per date); the CPCV folds purge on E
        only, a documented limit. Above ``WINDOW_PURGE_MEASURED_HORIZON_DAYS`` (252) this
        REFUSES (370 scaled by h was measured short on SPY at 90 of h=1..759).
        """
        cfg = self.config
        horizon_td = max(1, int(cfg.target_horizon_days))
        embargo_days = (
            cfg.purge_embargo_days
            if cfg.purge_embargo_days is not None
            else (horizon_td * 7 + 4) // 5
        )
        if embargo_days < 0:
            raise ValueError(f"purge_embargo_days must be >= 0, got {embargo_days}")
        if split_algorithm_for(cfg) == SPLIT_ALGORITHM_WINDOW_PURGE:
            measured = WINDOW_PURGE_MIN_EMBARGO_DAYS
            at = WINDOW_PURGE_MEASURED_HORIZON_DAYS
            if horizon_td > at:
                raise ValueError(
                    f"window_purge refuses target_horizon_days={horizon_td}: its embargo "
                    f"is measured only up to h={at}, where the longest {at}-trading-day "
                    f"label window on gmk's SPY bars (2020-07-27..2026-10-14) spans "
                    f"{measured} calendar days. Above h={at} the label window is "
                    f"unmeasured, and {measured} scaled by h does not bound it: the "
                    f"measured span exceeds ceil(h*{measured}/{at}) at 90 of h=1..759 "
                    f"(h=260: 383 days against 382). Train with target_horizon_days <= "
                    f"{at}, or without window_purge."
                )
            if cfg.purge_embargo_days is not None and cfg.purge_embargo_days < measured:
                raise ValueError(
                    f"window_purge requires purge_embargo_days >= {measured} (got "
                    f"{cfg.purge_embargo_days}) at target_horizon_days={horizon_td}: "
                    f"{measured} calendar days is the longest {at}-bar span on gmk's SPY "
                    f"calendar, the window purge's structural cut. Leave "
                    f"purge_embargo_days unset to use max(formula, {measured}), or set "
                    f"it >= {measured} to use it as given."
                )
            embargo_days = max(embargo_days, measured)
        return int(embargo_days)

    def _exponential_weights(
        self,
        dates: pd.DatetimeIndex | pd.Index,
        halflife_days: int,
    ) -> np.ndarray:
        """Compute exponential-decay sample weights so recent data matters more.

        Args:
            dates: Sample timestamps.
            halflife_days: Weight halving period in days.

        Returns:
            Array of weights in [0, 1].
        """
        max_date = pd.Timestamp(dates.max())
        delta = max_date - pd.to_datetime(dates)
        # .values gives numpy timedelta64 for both TimedeltaIndex and Series
        days_ago = delta.values / np.timedelta64(1, "D")
        weights = 2.0 ** (-days_ago / halflife_days)
        logger.info(
            "Sample weights: min=%.4f (%.0f days ago), max=%.4f",
            weights.min(),
            days_ago.max(),
            weights.max(),
        )
        return np.asarray(weights)

    def _uniqueness_weights(self, X_train: pd.DataFrame) -> np.ndarray:
        """Per-ticker AFML average-uniqueness weights (sample_weights.py Ch.4).

        Overlapping forward-return labels within a single ticker are redundant
        and are down-weighted. Uniqueness is computed PER TICKER — many tickers
        on the same date are cross-sectional breadth, not redundancy, so they
        must not deflate each other. Label span = [sample date, sample date +
        ceil(horizon_trading_days * 7/5) calendar days] (the trading->calendar
        convention shared with the walk-forward embargo). Weights are clipped to
        [0.1, 3.0] to bound extreme concurrency (matches the crypto trainer).
        """
        from sibyl.learning.sample_weights import compute_uniqueness

        horizon_cal = (max(1, int(self.config.target_horizon_days)) * 7 + 4) // 5
        dates = X_train.index.get_level_values("date")
        tickers = X_train.index.get_level_values("ticker").to_numpy()
        ordinals = np.array([pd.Timestamp(d).toordinal() for d in dates], dtype=np.int64)
        out = np.ones(len(X_train), dtype=np.float64)
        for tkr in pd.unique(tickers):
            idx = np.flatnonzero(tickers == tkr)
            if idx.size < 2:
                continue  # a singleton cannot overlap; stays 1.0
            start = ordinals[idx]
            end = start + horizon_cal
            u = compute_uniqueness(start, end)
            out[idx] = np.clip(u, 0.1, 3.0)
        return out

    @staticmethod
    def _compute_regime_weights(
        train_dates: pd.Index,
        regime_series: pd.Series,
        current_regime: int,
        alpha: float,
    ) -> np.ndarray:
        """Compute regime-conditional weight multipliers.

        Same-regime samples get weight 1.0; different-regime samples
        get weight ``(1 - alpha)``.

        Args:
            train_dates: DatetimeIndex of training samples.
            regime_series: Date-indexed series of regime labels (int).
            current_regime: Regime label at test-period start.
            alpha: Blending strength. 0.0 = no regime weighting (all 1s).

        Returns:
            Array of multipliers in [(1-alpha), 1.0].
        """
        if alpha <= 0.0:
            return np.ones(len(train_dates))

        multipliers = np.full(len(train_dates), 1.0 - alpha)
        for i, dt in enumerate(train_dates):
            # Find the regime for this date (last known regime ≤ dt)
            mask = regime_series.index <= dt
            if mask.any():
                sample_regime = int(regime_series.loc[mask].iloc[-1])
                if sample_regime == current_regime:
                    multipliers[i] = 1.0

        n_same = int(np.sum(multipliers == 1.0))
        logger.info(
            "Regime weights: alpha=%.2f, %d/%d same-regime samples (regime=%d)",
            alpha,
            n_same,
            len(train_dates),
            current_regime,
        )
        return multipliers

    def _train_lambdarank(
        self,
        X_train: pd.DataFrame,
        y_train: pd.Series,
        X_val_es: pd.DataFrame,
        y_val_es: pd.Series,
        sample_weights: np.ndarray | None,
        feature_names: list[str],
    ) -> Any:
        """Train LightGBM LambdaRank model for cross-sectional ranking.

        Each date forms a "query group" - LambdaRank learns to rank stocks
        within each trading day by optimizing NDCG directly.

        Returns the fitted LGBMRanker model.
        """
        import lightgbm as lgb

        cfg = self.config

        # Sort by date so query groups are contiguous (LightGBM requirement).
        # Capture sort permutation for sample_weights (numpy array, not indexed).
        sort_order = X_train.index.sortlevel("date")[1]
        X_train = X_train.iloc[sort_order]
        y_train = y_train.iloc[sort_order]
        if sample_weights is not None:
            sample_weights = sample_weights[sort_order]

        val_sort = X_val_es.index.sortlevel("date")[1]
        X_val_es = X_val_es.iloc[val_sort]
        y_val_es = y_val_es.iloc[val_sort]

        # Build query groups: count of samples per date
        train_dates = X_train.index.get_level_values("date")
        train_groups = train_dates.value_counts().sort_index().values

        val_dates = X_val_es.index.get_level_values("date")
        val_groups = val_dates.value_counts().sort_index().values

        # Convert percentile rank target (0-1) to relevance labels (0-4)
        # LambdaRank expects integer relevance labels
        y_train_rank = np.clip((y_train.values * 4).astype(int), 0, 4)
        y_val_rank = np.clip((y_val_es.values * 4).astype(int), 0, 4)

        lgb_params = {
            "objective": "lambdarank",
            "metric": "ndcg",
            "ndcg_at": [5, 10],
            "n_estimators": cfg.n_estimators,
            "max_depth": cfg.xgb_params.get("max_depth", 6),
            "learning_rate": cfg.xgb_params.get("learning_rate", 0.05),
            "subsample": cfg.xgb_params.get("subsample", 0.8),
            "colsample_bytree": cfg.xgb_params.get("colsample_bytree", 0.8),
            "reg_alpha": cfg.xgb_params.get("reg_alpha", 0.1),
            "reg_lambda": cfg.xgb_params.get("reg_lambda", 1.5),
            "random_state": cfg.random_state,
            "verbose": -1,
            "num_leaves": 63,
            "min_child_samples": 50,
        }
        if cfg.lgbm_deterministic:
            lgb_params["deterministic"] = True
            lgb_params["force_row_wise"] = True

        model = lgb.LGBMRanker(**lgb_params)
        # Annotated because the inferred type is `list[_LogEvaluationCallback]`,
        # which rejects both the early-stopping insert below and `fit`'s own
        # `callbacks` parameter. Pre-existing on main and invisible to CI: the
        # diff-scoped typecheck only sees this file when someone edits it, so
        # the two errors surfaced when the draw-series hook was added far below.
        fit_callbacks: list[Callable[..., Any]] = [lgb.log_evaluation(50)]
        if cfg.use_early_stopping:
            fit_callbacks.insert(0, lgb.early_stopping(cfg.early_stopping_rounds))

        try:
            model.fit(
                X_train.values,
                y_train_rank,
                group=train_groups,
                eval_set=[(X_val_es.values, y_val_rank)],
                eval_group=[val_groups],
                eval_metric="ndcg",
                eval_at=[5, 10],
                sample_weight=sample_weights,
                feature_name=feature_names,
                callbacks=fit_callbacks,
            )
        except Exception as e:
            logger.warning(
                "LambdaRank early stopping failed (%s), retraining without",
                e,
            )
            model.fit(
                X_train.values,
                y_train_rank,
                group=train_groups,
                sample_weight=sample_weights,
                feature_name=feature_names,
            )

        logger.info(
            "LambdaRank training complete: best_iteration=%s",
            getattr(model, "best_iteration_", "N/A"),
        )
        return model

    def _fit_with_early_stopping(
        self,
        model: Any,
        X_tr: pd.DataFrame,
        y_tr: pd.Series,
        X_v: pd.DataFrame,
        y_v: pd.Series,
        *,
        sample_weight: np.ndarray | None = None,
    ) -> None:
        """Try fitting with early stopping; fall back to plain fit on failure."""
        try:
            model.fit(
                X_tr,
                y_tr,
                eval_set=[(X_v, y_v)],
                sample_weight=sample_weight,
                verbose=False,
            )
        except Exception as e:
            logger.warning(
                "Early stopping failed (%s), retraining without eval_set",
                e,
            )
            model.set_params(early_stopping_rounds=None)
            model.fit(X_tr, y_tr, sample_weight=sample_weight, verbose=False)

    @staticmethod
    def _evaluate(
        classifier: Any,
        X_test: pd.DataFrame,
        y_test: pd.Series,
    ) -> dict[str, Any]:
        """Evaluate classifier on test set.

        Returns dict with accuracy, AUC, Brier score, calibration curve.
        """
        from sklearn.metrics import accuracy_score, brier_score_loss, roc_auc_score

        probs = classifier.predict_proba(X_test)[:, 1]
        preds = (probs >= 0.5).astype(int)

        metrics: dict[str, Any] = {
            "accuracy": round(float(accuracy_score(y_test, preds)), 4),
            "auc": round(float(roc_auc_score(y_test, probs)), 4),
            "brier": round(float(brier_score_loss(y_test, probs)), 4),
            "n_test": int(len(y_test)),
            "test_positive_rate": round(float(y_test.mean()), 4),
        }

        # Calibration curve (5 bins)
        try:
            from sklearn.calibration import calibration_curve

            fraction_pos, mean_pred = calibration_curve(
                y_test,
                probs,
                n_bins=5,
                strategy="uniform",
            )
            metrics["calibration_curve"] = {
                "fraction_positive": [round(float(x), 4) for x in fraction_pos],
                "mean_predicted": [round(float(x), 4) for x in mean_pred],
            }
        except Exception:
            logger.debug("Calibration curve computation failed", exc_info=True)

        return metrics

    def _evaluate_cross_sectional(
        self,
        model: Any,
        X_test: pd.DataFrame,
        y_test: pd.Series,
    ) -> dict[str, Any]:
        """Evaluate cross-sectional regressor with Rank IC and portfolio metrics.

        Uses the actual forward returns (stored in the target as percentile
        ranks) and predicted scores to compute information coefficient.
        """
        from sibyl.domains.equities.cross_sectional import compute_rank_ic

        predicted = model.predict(X_test)
        dates = X_test.index.get_level_values("date").values

        # For rank IC we need actual returns, not percentile ranks.
        # Reconstruct from the percentile rank by noting that the target
        # preserves ordering. We use the target values themselves
        # (percentile ranks ∈ [0,1]) as a proxy for actual returns
        # since rank IC only cares about relative ordering.
        actual = y_test.values

        ic_result = compute_rank_ic(predicted, actual, dates)

        # VS-10 — KEEP WHAT THE AGGREGATE DISCARDS. `rank_ic` is the mean of a ~50-entry
        # per-period series that `compute_rank_ic` built and, until now, threw away
        # along with the test predictions. A paired comparison of two arms trained on
        # the identical calendar (the pre-registered use_meta_features trial) is a
        # statement about per-date DIFFERENCES, which cannot be recovered from two
        # means. Stashed on self; `_save_artifacts` writes the sidecars. Fail-soft: a
        # sidecar that cannot be assembled must never fail a training run.
        self._rank_ic_series = {
            "period_keys": list(ic_result.period_keys),
            "ics": list(ic_result.ics),
            "n_per_period": list(ic_result.n_per_period),
        }
        self._best_iteration = _best_iteration_of(model)
        try:
            self._test_predictions = pd.DataFrame(
                {
                    "ticker": X_test.index.get_level_values("ticker").astype(str).to_numpy(),
                    "date": dates,
                    "pred": np.asarray(predicted, dtype=float),
                    "actual": np.asarray(actual, dtype=float),
                }
            )
        except Exception:  # noqa: BLE001 — a diagnostic sidecar never fails training
            logger.warning("test_predictions sidecar not assembled", exc_info=True)
            self._test_predictions = None

        # NDCG: convert actual percentile ranks to relevance labels (0-4)
        # and compute NDCG per date, then average
        from sklearn.metrics import ndcg_score as _ndcg_score

        unique_dates = np.unique(dates)
        ndcg_scores = []
        for d in unique_dates:
            mask = dates == d
            if mask.sum() < 2:
                continue
            p, a = predicted[mask], actual[mask]
            ndcg_scores.append(float(_ndcg_score([a], [p])))
        avg_ndcg = float(np.mean(ndcg_scores)) if ndcg_scores else 0.0

        metrics: dict[str, Any] = {
            "rank_ic": ic_result.rank_ic,
            "rank_ic_std": ic_result.rank_ic_std,
            "rank_ic_ir": ic_result.rank_ic_ir,
            "ndcg": avg_ndcg,
            "n_periods": ic_result.n_periods,
            "hit_rate": ic_result.hit_rate,
            "long_short_return": ic_result.long_short_return,
            "long_return": ic_result.long_return,
            "short_return": ic_result.short_return,
            "monotonicity": ic_result.monotonicity,
            "n_test": int(len(y_test)),
            # RMSE for regression quality
            "rmse": round(float(np.sqrt(np.mean((predicted - actual) ** 2))), 6),
        }

        logger.info(
            "Cross-sectional eval: Rank IC=%.4f (std=%.4f), IR=%.2f, "
            "NDCG=%.4f, hit=%.1f%%, L/S=%.4f, mono=%.2f, %d periods",
            ic_result.rank_ic,
            ic_result.rank_ic_std,
            ic_result.rank_ic_ir,
            avg_ndcg,
            ic_result.hit_rate * 100,
            ic_result.long_short_return,
            ic_result.monotonicity,
            ic_result.n_periods,
        )

        # v8: Regime-conditional IC — how does model perform in each regime?
        if "regime_state" in X_test.columns:
            regime_ic = self._compute_regime_conditional_ic(
                model,
                X_test,
                y_test,
                dates,
            )
            if regime_ic:
                metrics["regime_ic"] = regime_ic
                logger.info("Regime-conditional IC: %s", regime_ic)

        return metrics

    def _compute_regime_conditional_ic(
        self,
        model: Any,
        X_test: pd.DataFrame,
        y_test: pd.Series,
        dates: np.ndarray,
    ) -> dict[str, float]:
        """Compute Rank IC per regime for regime-conditional Kelly sizing.

        Splits the test set by regime_state (0=bear, 1=neutral, 2=bull)
        and computes IC in each slice.  Saved to metadata so the
        portfolio can scale Kelly by regime-specific IC.
        """
        from scipy.stats import spearmanr

        regime_names = {0: "bull", 1: "neutral", 2: "bear"}
        regime_col = X_test["regime_state"]
        predicted = model.predict(X_test)
        actual = y_test.values

        result: dict[str, float] = {}
        for regime_id, regime_name in regime_names.items():
            mask = regime_col == regime_id
            if mask.sum() < 20:
                continue
            p = predicted[mask.values]
            a = actual[mask.values]
            corr, _ = spearmanr(p, a)
            if np.isfinite(corr):
                result[f"ic_{regime_name}"] = round(float(corr), 4)
                logger.info(
                    "Regime %s (%d samples): IC=%.4f",
                    regime_name,
                    mask.sum(),
                    corr,
                )

        return result

    def _train_dl_experts(
        self,
        X_train: Any,
        y_train: Any,
        feature_names: list[str],
    ) -> None:
        """Train optional deep learning experts after main model.

        Each expert is independent — failures don't affect the main model.
        Following crypto domain pattern (crypto/trainer.py lines 1274-1368).
        """
        from sibyl.log_config import log_timing

        cfg = self.config

        if cfg.use_tft:
            with log_timing(logger, "dl_expert_tft"):
                try:
                    from sibyl.domains.equities.temporal_fusion import (
                        EquitiesTFTConfig,
                        EquitiesTFTModel,
                    )

                    # Config dimensions must match actual inputs:
                    # static_dim=1 (dummy zeros), temporal_dim=n_features, seq_length=1
                    n_feat = len(feature_names)
                    tft = EquitiesTFTModel(
                        config=EquitiesTFTConfig(
                            seq_length=1,
                            static_dim=1,
                            temporal_dim=n_feat,
                            n_epochs=20,
                            batch_size=512,
                            patience=3,
                        )
                    )
                    import numpy as np

                    X_arr = np.nan_to_num(np.asarray(X_train, dtype=np.float32), nan=0.0)
                    y_arr = np.asarray(y_train, dtype=np.float32)
                    static = np.zeros((len(X_arr), 1), dtype=np.float32)
                    temporal = X_arr.reshape(len(X_arr), 1, n_feat)
                    labels = (y_arr > 0.5).astype(int) if y_arr.max() <= 1.0 else y_arr.astype(int)
                    tft.fit(static, temporal, labels)
                    tft_dir = str(self.output_dir / "tft")
                    tft.save(tft_dir)
                    logger.info("TFT expert saved to %s", tft_dir)
                except ImportError:
                    logger.warning("TFT requires torch")
                except Exception:
                    logger.warning("TFT training failed", exc_info=True)

        if cfg.use_autoencoder:
            with log_timing(logger, "dl_expert_autoencoder"):
                try:
                    from sibyl.domains.equities.conditional_autoencoder import (
                        ConditionalAEConfig,
                        ConditionalAutoencoder,
                    )

                    ae = ConditionalAutoencoder(config=ConditionalAEConfig(n_factors=5))
                    import numpy as np

                    X_arr = np.nan_to_num(np.asarray(X_train, dtype=np.float32), nan=0.0)
                    y_arr = np.nan_to_num(np.asarray(y_train, dtype=np.float32), nan=0.0)
                    # Reshape: (T=1, N, P) — single time step with all samples
                    chars = X_arr.reshape(1, *X_arr.shape)
                    rets = y_arr.reshape(1, -1)
                    ae.fit(chars, rets)
                    ae_dir = str(self.output_dir / "autoencoder")
                    ae.save(ae_dir)
                    logger.info("Autoencoder expert saved to %s", ae_dir)
                except ImportError:
                    logger.warning("Autoencoder requires torch")
                except Exception:
                    logger.warning("Autoencoder training failed", exc_info=True)

        if cfg.use_factor_timing:
            with log_timing(logger, "dl_expert_factor_timing"):
                try:
                    import json as _json
                    from pathlib import Path

                    ft_dir = Path(str(self.output_dir)) / "factor_timing"
                    ft_dir.mkdir(parents=True, exist_ok=True)
                    ft_config = {
                        "factors": ["value", "momentum", "quality", "size", "low_vol"],
                        "lookback": 252,
                    }
                    (ft_dir / "config.json").write_text(_json.dumps(ft_config, indent=2))
                    logger.info("Factor timing config saved to %s", ft_dir)
                except Exception:
                    logger.warning("Factor timing setup failed", exc_info=True)

    def _fit_venn_abers(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit Venn-ABERS conformal calibrator on validation predictions."""
        try:
            from sibyl.learning.venn_abers import VennAbersCalibrator

            cal = VennAbersCalibrator()
            cal.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
            logger.info("Venn-ABERS calibrator fitted on %d samples", len(y_val))
            return cal
        except Exception:
            logger.warning("Venn-ABERS calibration failed, skipping", exc_info=True)
            return None

    def _fit_beta_calibration(
        self,
        y_pred_proba: np.ndarray,
        y_val: np.ndarray,
    ) -> Any | None:
        """Fit 3-param beta calibration on validation predictions."""
        try:
            from sibyl.learning.beta_calibration import BetaCalibrator

            cal = BetaCalibrator()
            cal.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
            logger.info("Beta calibrator fitted on %d samples", len(y_val))
            return cal
        except Exception:
            logger.warning("Beta calibration failed, skipping", exc_info=True)
            return None

    def _dump_training_panel(self, feature_df: pd.DataFrame, store: Any) -> None:
        """Dump the cross-sectional feature panel to parquet.

        Consumed by the equities DL-expert orchestrator
        (``sibyl.domains.equities.dl_experts.train_all``), which trains 5
        DL experts on the same panel v7 was trained on.  The orchestrator
        derives 21d forward-return labels from the ``close`` column, so
        we have to materialize close alongside the features.

        Output: ``data/equities/training_panel.parquet`` with columns
        ``[as_of, ticker, close, <feature_cols...>]``.

        Best-effort: failures here log a warning but don't break v7
        retrain.  The downstream DL retrain timer will fail with a clear
        "panel parquet not found" message until this dump succeeds at
        least once.
        """
        try:
            # The trainer's feature_df has a (ticker, date) MultiIndex per
            # _build_feature_matrix's contract; flatten to columns.
            flat = feature_df.reset_index()
            # Normalize the date column name. Older code paths may emit
            # 'date' instead of 'as_of'.
            if "date" in flat.columns and "as_of" not in flat.columns:
                flat = flat.rename(columns={"date": "as_of"})
            if "as_of" not in flat.columns or "ticker" not in flat.columns:
                logger.warning(
                    "feature_df missing (ticker, date) MultiIndex (cols=%s); "
                    "skipping training_panel.parquet dump",
                    list(flat.columns)[:8],
                )
                return

            # Pull close prices per ticker — done as a list of DataFrames then
            # concat'd (cheaper than a per-row lookup).
            tickers = flat["ticker"].unique().tolist()
            price_frames: list[pd.DataFrame] = []
            for ticker in tickers:
                try:
                    pdf = store.load_prices(ticker)
                except Exception:
                    logger.debug("load_prices failed for %s in panel dump", ticker, exc_info=True)
                    continue
                if pdf.empty or "close" not in pdf.columns or "date" not in pdf.columns:
                    continue
                subset = pdf[["date", "close"]].copy()
                subset["ticker"] = ticker
                subset = subset.rename(columns={"date": "as_of"})
                price_frames.append(subset)

            if not price_frames:
                logger.warning("No tickers had price data; skipping training_panel.parquet dump")
                return

            prices_df = pd.concat(price_frames, ignore_index=True)

            # Inner-join on (ticker, as_of) so we drop feature rows missing
            # a close price — the DL trainer would skip them anyway when
            # computing forward-return labels.
            panel = flat.merge(prices_df, on=["ticker", "as_of"], how="inner")
            feature_cols = [c for c in panel.columns if c not in {"as_of", "ticker", "close"}]
            panel = panel[["as_of", "ticker", "close", *feature_cols]]

            # Default location matches train_all.py's --panel-parquet default.
            # Operators wanting a per-output-dir copy can re-dump from a notebook.
            out_dir = Path("data/equities")
            out_dir.mkdir(parents=True, exist_ok=True)
            out_path = out_dir / "training_panel.parquet"
            panel.to_parquet(out_path, index=False)
            logger.info(
                "Dumped training panel to %s (rows=%d, features=%d, tickers=%d)",
                out_path,
                len(panel),
                len(feature_cols),
                panel["ticker"].nunique(),
            )
        except Exception:
            logger.warning("Failed to dump training_panel.parquet", exc_info=True)

    def _save_artifacts(
        self,
        *,
        classifier: Any,
        feature_names: list[str],
        feature_importance: dict[str, float],
        venn_abers: Any | None,
        beta_cal: Any | None,
        metrics: dict[str, Any],
        boruta_result: Any | None,
        n_features_original: int,
        training_time: float,
    ) -> None:
        """Save all model artifacts to output directory."""
        self.output_dir.mkdir(parents=True, exist_ok=True)

        # Model — LightGBM and XGBoost have different save APIs
        if hasattr(classifier, "booster_"):
            # LightGBM LGBMRanker
            classifier.booster_.save_model(str(self.output_dir / "model.json"))
        else:
            # XGBoost
            classifier.save_model(str(self.output_dir / "model.json"))

        # Feature names
        with open(self.output_dir / "feature_names.json", "w") as f:
            json.dump(feature_names, f, indent=2)

        # Feature importance (sorted descending)
        sorted_importance = dict(
            sorted(feature_importance.items(), key=lambda x: x[1], reverse=True)
        )
        with open(self.output_dir / "feature_importance.json", "w") as f:
            json.dump(sorted_importance, f, indent=2)

        # Feature health (#66 — catch silent-NaN degradation).
        # Records pre-prune NaN rate + keep/drop decision per feature so
        # future trainer runs can diff to detect data-source drift. The
        # FMP field migration in #304 silently dropped 3 features for
        # ~2 weeks; this artifact would have surfaced it immediately.
        feature_health_summary = getattr(self, "_feature_health", None)
        if feature_health_summary is not None:
            n_kept = sum(1 for v in feature_health_summary.values() if v["kept"])
            n_pruned = len(feature_health_summary) - n_kept
            health_artifact = {
                "trained_at": datetime.now(UTC).isoformat(),
                "total_features": len(feature_health_summary),
                "kept": n_kept,
                "pruned": n_pruned,
                "nan_threshold": self.config.nan_threshold,
                "options_nan_threshold": self.config.options_nan_threshold,
                "per_feature": feature_health_summary,
            }
            with open(self.output_dir / "feature_health.json", "w") as f:
                json.dump(health_artifact, f, indent=2)

        # Venn-ABERS calibrator
        if venn_abers is not None:
            venn_abers.save(self.output_dir / "venn_abers.json")

        # Beta calibrator
        if beta_cal is not None:
            beta_cal.save(self.output_dir / "beta_cal.json")

        # Metadata
        metadata: dict[str, Any] = {
            "domain": "equities",
            "mode": self.config.mode,
            "target": (
                f"cross_sectional_rank_{self.config.target_horizon_days}d"
                if self.config.mode == "cross_sectional"
                else f"outperformance_{self.config.target_horizon_days}d"
            ),
            "n_features": len(feature_names),
            "n_features_original": n_features_original,
            "n_features_pruned": n_features_original - len(feature_names),
            "target_horizon_days": self.config.target_horizon_days,
            "sample_frequency_days": self.config.sample_frequency_days,
            "sector_neutral": self.config.sector_neutral,
            "vol_adjust": self.config.vol_adjust,
            "nan_threshold": self.config.nan_threshold,
            "model_type": self.config.model_type,
            "train_years": self.config.train_years,
            "val_years": self.config.val_years,
            "test_months": self.config.test_months,
            # Which walk-forward split cut train/val/test (`split_algorithm_for`, the
            # same selector the split branched on). val_years/test_months alone do not
            # say: window_purge_v1 moves the validation window back by the embargo, so
            # one val_years names two different geometries. The gate's fingerprint
            # matches this string.
            "split_algorithm": split_algorithm_for(self.config),
            # The rest of the split geometry, top-level for the same fingerprint, in
            # BOTH modes: expanding mode makes train_years inert, and the embargo is
            # what `_walk_forward_split` cut every seam with (the same function of the
            # same config), so one val_years under another E is another split.
            "expanding_window": bool(self.config.expanding_window),
            "purge_embargo_days_effective": self._purge_embargo_calendar_days(),
            # ON only (OFF's keys are unchanged): the rows the effective label-end purge
            # removed BEYOND the E cut, {"train": n, "val": n}, or None when no split ran
            # on this trainer. A count, not split geometry: the gate's fingerprint does
            # not read it.
            **(
                {
                    "window_purge_label_end_dropped": getattr(
                        self, "_window_purge_label_end_dropped", None
                    )
                }
                if split_algorithm_for(self.config) == SPLIT_ALGORITHM_WINDOW_PURGE
                else {}
            ),
            "xgb_params": self.config.xgb_params,
            "n_estimators": self.config.n_estimators,
            "use_boruta": self.config.use_boruta,
            # THE PRODUCER SIDE OF THE ADR-028 GATE. `equities_gate.decide` refuses to
            # compare two metrics unless BOTH declare a matching `basis`. Nothing
            # stamped one here, so every future candidate would have been rejected
            # forever with "basis missing" — an unclearable bar replaced by an
            # unopenable gate, which is the same four-month silence in politer
            # clothing. Found by an expert panel reviewing the CONSUMER half; the
            # producer half had no test at all, because I only wrote tests for the
            # side I had just changed.
            #
            # Stamped from a module constant tied to the sampling CODE, not from a
            # config value, so the label cannot drift from what actually happened:
            # the shared calendar is unconditional in `_build_feature_matrix`.
            # `artifact_*_on_basis` is the PRODUCER half of the handicap check in
            # `autopilot/equities_gate.py`, which refuses to use an artifact's
            # rank_ic as a promotion bar when the weights were FIT on one basis and
            # SCORED on another — v7's number is depressed exactly that way, which is
            # why its 0.0474 sits below its own 0.0563 recipe bar.
            #
            # Without this, those two keys existed ONLY in v7's metadata, hand-written
            # during the ADR-028 rebaseline, so the consumer would have been inert for
            # every future model: fields absent, handicap unprovable, fallback taken.
            # A freshly trained model fits and scores on the same basis, so stamping
            # both is not a formality — it is the positive evidence that this artifact
            # is NOT handicapped, which is what lets the gate fall back honestly.
            "metrics": {
                **metrics,
                "basis": SAMPLING_BASIS,
                "artifact_trained_on_basis": TRAINING_BASIS,
                "artifact_scored_on_basis": SCORING_BASIS,
            },
            "regime_weight_alpha": self.config.regime_weight_alpha,
            "training_time_seconds": round(training_time, 1),
            "trained_at": datetime.now(UTC).isoformat(),
            # VS-10 provenance: the seed every stochastic fit used, and where early
            # stopping halted. On the corrected basis the recipe trains 2-16 trees, so
            # two artifacts that differ in best_iteration are not comparable on
            # features alone; a paired trial reads this before it reads ΔIC.
            "random_state": self.config.random_state,
            "best_iteration": self._best_iteration,
            "use_early_stopping": self.config.use_early_stopping,
            "lgbm_deterministic": self.config.lgbm_deterministic,
            "meta_feature_columns": list(self._meta_feature_columns),
            "injected_adopted_features": list(self._injected_adopted_features),
            # WHICH FEATURE CODE COMPUTED THIS. `basis` above attests how the
            # metric was SAMPLED; nothing attested what the features WERE. PR
            # #2115 changes gkx market-relative values (beta / beta_squared /
            # coskewness / downside_beta gain a populated SPY block), so artifacts
            # either side of it are two different measurement processes — and the
            # draw series pools them into one `sd` unless a row says which. Read
            # by `draw_series.resolve_code_build`.
            #
            # `build_sha_pinned`, not `build_sha`: the display resolver falls back
            # to the deploy stamp file and `git rev-parse HEAD`, which describe THE
            # CHECKOUT, so a fit started before a deploy would stamp the sha that
            # landed during it. `None` is recorded honestly as unknown downstream
            # rather than defaulted to anything.
            #
            # The live draw-series hook below could read this from the env itself;
            # writing it INTO the artifact is what lets a later HARVEST of the same
            # directory recover it too. The live append is fail-soft, so the
            # harvester is the back-fill and must not be blind.
            "build_sha": build_sha_pinned(),
        }

        if boruta_result is not None:
            metadata["boruta"] = {
                "n_confirmed": len(boruta_result.confirmed),
                "n_rejected": len(boruta_result.rejected),
                "n_tentative": len(boruta_result.tentative),
                "shadow_threshold": boruta_result.shadow_threshold,
                "n_iterations": boruta_result.n_iterations,
            }

        metadata_path = self.output_dir / "metadata.json"
        with open(metadata_path, "w") as f:
            json.dump(metadata, f, indent=2, default=str)

        # VS-10 sidecars — the per-period IC series and the test predictions the
        # aggregate metrics are computed FROM. Written only for cross-sectional runs
        # that stashed them (binary mode has no per-date IC). The series carries the
        # basis stamp so a consumer can refuse to pair series from different calendars.
        # Both are written tmp-then-rename so a crash mid-write leaves no truncated
        # file that a consumer could mistake for a complete one.
        if self._rank_ic_series is not None:
            series_path = self.output_dir / "rank_ic_per_period.json"
            tmp = series_path.with_suffix(".json.tmp")
            with open(tmp, "w") as f:
                json.dump(
                    {
                        **self._rank_ic_series,
                        "basis": SAMPLING_BASIS,
                        "best_iteration": self._best_iteration,
                        "random_state": self.config.random_state,
                    },
                    f,
                    indent=2,
                )
            tmp.replace(series_path)
        if self._test_predictions is not None:
            try:
                preds_path = self.output_dir / "test_predictions.parquet"
                tmp = preds_path.with_suffix(".parquet.tmp")
                self._test_predictions.to_parquet(tmp, index=False)
                tmp.replace(preds_path)
            except Exception:  # noqa: BLE001 — a diagnostic sidecar never fails training
                logger.warning("test_predictions.parquet not written", exc_info=True)

        # feature_schema.json — predict-time drift guard (Phase B #22, audit F3).
        # Equities trainer post-prunes features (Boruta + NaN threshold), so the
        # `feature_names` list reflects the actual contract the predictor needs.
        # nullable=True: extractors always emit every key but legitimately
        # produce None for sparse signals (LLM analysis on quiet tickers,
        # insider data on small caps, etc.). The schema check catches
        # structural drift — a feature NAME missing from the predictor's
        # output dict — not value-level sparsity.
        from sibyl.models.feature_schema import (
            FeatureSchema,
            FeatureSpec,
            write_feature_schema,
        )

        schema = FeatureSchema(
            model_id=self.output_dir.name,
            model_version=str(self.config.target_horizon_days),
            features=[FeatureSpec(name=n, dtype="float", nullable=True) for n in feature_names],
        )
        write_feature_schema(self.output_dir, schema)

        n_artifacts = 6 + int(venn_abers is not None) + int(beta_cal is not None)
        logger.info("Saved %d artifacts to %s", n_artifacts, self.output_dir)

        # THE DRAW SERIES GROWS BY ITSELF FROM HERE.
        #
        # Every retrain wrote its headline `rank_ic` into its own metadata and
        # then nothing read it again, so the draws behind two live safety
        # decisions had to be reconstructed by hand out of a pre-registration —
        # which froze the count at whatever a human last transcribed. The
        # harvester back-fills that, but only when someone remembers to run it,
        # which is a smaller version of the same failure. This is the other half.
        #
        # PLACED LAST, deliberately. `append_live_row` reads the artifact back
        # off disk, so it must run after everything that writes to it — the
        # VS-10 sidecars land AFTER metadata.json, and a hook sitting between
        # them would read a directory state the harvester will never see. Today
        # the parser opens only metadata.json, so that would be latent rather
        # than live; placing the call here means it cannot become live if the
        # parser ever grows.
        #
        # WRAPPED, because "never raises" is a property of `append_live_row`,
        # not of reaching it. The import can raise after a partial deploy and
        # the log call can raise on a broken handler — both after a 10-40 minute
        # fit has already produced its artifact. A measurement writer must not
        # be able to fail the run it is measuring.
        try:
            from sibyl.domains.equities.draw_series import append_live_row

            drawn = append_live_row(self.output_dir / "metadata.json")
            if drawn:
                logger.info("draw series: appended %s for %s", drawn, self.output_dir.name)
        except Exception:  # noqa: BLE001 - never fail a retrain over its own bookkeeping
            logger.warning("draw series: live append hook failed", exc_info=True)

    @staticmethod
    def _summarize_insider(insider_df: pd.DataFrame) -> dict[str, Any] | None:
        """Summarize insider transactions into signal features.

        Normalizes FMP transaction types (P/S → buy/sell) and delegates to
        InsiderFetcher.compute_insider_signals() so the returned keys match
        what EquitiesFeatureExtractor._insider_features() expects.

        Args:
            insider_df: Filtered insider transactions (last 90 days).

        Returns:
            Dict with insider signal features, or None if no data.
        """
        if insider_df.empty:
            return None

        from sibyl.domains.equities.data.insider_fetcher import InsiderFetcher

        # Normalize FMP parquet format → InsiderFetcher expected format.
        # FMP uses "P"/"S" for purchase/sale; InsiderFetcher expects "buy"/"sell".
        txns: list[dict] = []
        for _, row in insider_df.iterrows():
            tt = str(row.get("transaction_type", ""))
            if tt.upper().startswith("P"):
                norm_type = "buy"
            elif tt.upper().startswith("S"):
                norm_type = "sell"
            else:
                norm_type = tt.lower()
            txns.append(
                {
                    "transaction_type": norm_type,
                    "title": str(row.get("title", "")),
                    "insider_name": str(row.get("insider_name", "")),
                    "date": str(row.get("date", ""))[:10],
                    "value": (
                        float(row["value"])
                        if "value" in row.index and pd.notna(row.get("value"))
                        else 0.0
                    ),
                }
            )

        signals = InsiderFetcher.compute_insider_signals(txns)

        # Add total_buy_value and recency_days (expected by extractor but
        # not in the base compute_insider_signals output).
        buy_txns = [t for t in txns if t["transaction_type"] == "buy"]
        signals["total_buy_value"] = sum(t["value"] for t in buy_txns)

        if buy_txns:
            from datetime import datetime as _dt

            buy_dates = []
            for b in buy_txns:
                try:
                    buy_dates.append(_dt.strptime(b["date"], "%Y-%m-%d"))
                except (ValueError, KeyError):
                    pass
            if buy_dates:
                most_recent = max(buy_dates)
                ref = insider_df["date"].max()
                ref_date: Any = ref
                mr_date: Any = most_recent
                if hasattr(ref, "date"):
                    ref_date = ref.date()
                    mr_date = most_recent.date()
                signals["recency_days"] = (ref_date - mr_date).days
            else:
                signals["recency_days"] = None
        else:
            signals["recency_days"] = None

        return signals

    # ------------------------------------------------------------------ #
    #  v8 Meta-features: z-score, trend, instability                      #
    # ------------------------------------------------------------------ #

    def _add_meta_features(
        self,
        X_train: pd.DataFrame,
        X_val_es: pd.DataFrame,
        X_val_cal: pd.DataFrame,
        X_test: pd.DataFrame,
        *,
        top_n: int = 30,
    ) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
        """Add time-series meta-features for top-N features by variance.

        For each selected feature F, computes per-ticker rolling stats:
        - F_zscore: (F - rolling_mean_252d) / rolling_std_252d
        - F_trend: linear slope over last 63 trading days
        - F_instability: rolling std over 252 days

        These capture dynamics: "P/E is low AND falling" is more
        informative than "P/E is low" alone.
        """
        # Select top features by cross-sectional variance in training set
        variances = X_train.var().dropna().sort_values(ascending=False)
        top_features = variances.head(top_n).index.tolist()

        if not top_features:
            logger.warning("No features with variance for meta-feature computation")
            return X_train, X_val_es, X_val_cal, X_test

        logger.info("Computing meta-features for %d features", len(top_features))

        # Combine all splits for per-ticker rolling computation, then split back
        all_dfs = [X_train, X_val_es, X_val_cal, X_test]
        split_sizes = [len(df) for df in all_dfs]
        combined = pd.concat(all_dfs, axis=0)

        new_cols: dict[str, pd.Series] = {}

        for feat in top_features:
            if feat not in combined.columns:
                continue

            # Group by ticker and compute rolling stats
            if "ticker" in combined.index.names:
                grouped = combined[feat].groupby(level="ticker")
            else:
                # Fallback: treat entire column as one group
                grouped = combined[feat]

            # Z-score: (value - rolling_mean) / rolling_std
            if hasattr(grouped, "transform"):
                roll_mean = grouped.transform(lambda s: s.rolling(252, min_periods=20).mean())
                roll_std = grouped.transform(lambda s: s.rolling(252, min_periods=20).std())
            else:
                roll_mean = grouped.rolling(252, min_periods=20).mean()
                roll_std = grouped.rolling(252, min_periods=20).std()

            zscore = (combined[feat] - roll_mean) / roll_std.clip(lower=1e-8)
            new_cols[f"{feat}_zscore"] = zscore

            # Trend: simplified as (current - value_63d_ago) / value_63d_ago
            if hasattr(grouped, "transform"):
                lagged = grouped.transform(lambda s: s.shift(63))
            else:
                lagged = grouped.shift(63)
            trend = (combined[feat] - lagged) / lagged.abs().clip(lower=1e-8)
            new_cols[f"{feat}_trend"] = trend

            # Instability: rolling std over 252 days
            new_cols[f"{feat}_instability"] = roll_std

        # Add new columns to combined DataFrame
        self._meta_feature_columns = list(new_cols)
        meta_df = pd.DataFrame(new_cols, index=combined.index)
        combined = pd.concat([combined, meta_df], axis=1)

        # Split back
        result = []
        offset = 0
        for size in split_sizes:
            result.append(combined.iloc[offset : offset + size])
            offset += size

        logger.info(
            "Added %d meta-features (%d original features -> %d total)",
            len(new_cols),
            len(X_train.columns),
            len(result[0].columns),
        )
        return tuple(result)  # type: ignore[return-value]

    # ------------------------------------------------------------------ #
    #  PBO: Probability of Backtest Overfitting                           #
    # ------------------------------------------------------------------ #

    def _compute_pbo(
        self,
        model: Any,
        X_train: pd.DataFrame,
        y_train: pd.Series,
        feature_names: list[str],
        sample_weights: np.ndarray | None = None,
    ) -> dict[str, Any]:
        """Compute PBO using Combinatorial Purged Cross-Validation.

        Uses CPCVSplitter from shared/cpcv.py to estimate the
        probability that the trained model is overfit to the training data.

        Returns:
            Dict with 'pbo' (``None`` when unmeasurable) and 'n_splits'.
        """
        from sibyl.domains.shared.cpcv import CPCVSplitter

        is_cross_sectional = self.config.mode == "cross_sectional"

        # Purge on the LABEL TIME axis, never on row count. The panel is
        # ticker-major, so `purge_window=target_horizon_days` (the old
        # setting) counted ROWS: with sample_frequency_days=5 that is
        # ~5x the horizon of the SAME ticker and zero days of any other.
        purge_days = self._purge_embargo_calendar_days()
        splitter = CPCVSplitter(
            n_groups=6,
            n_test_groups=2,
            purge_timedelta=np.timedelta64(purge_days, "D"),
            embargo_pct=0.01,
        )

        # Use dates for temporal splitting
        dates = X_train.index.get_level_values("date").values

        # Scorer: Rank IC for cross-sectional, accuracy for classification
        def _scorer(m: Any, X: np.ndarray, y: np.ndarray) -> float:
            if is_cross_sectional:
                pred = m.predict(X)
                from scipy.stats import spearmanr

                corr, _ = spearmanr(pred, y)
                return float(corr) if np.isfinite(corr) else 0.0
            else:
                pred = m.predict(X)
                return float(np.mean(pred.round() == y))

        try:
            result = splitter.evaluate(
                timestamps=dates,
                X=X_train[feature_names].values,
                y=y_train.values,
                model_factory=lambda: type(model)(**model.get_params()),
                scorer=_scorer,
            )

            pbo_val = result.pbo
            pbo_result: dict[str, Any] = {
                "pbo": pbo_val,
                "n_splits": result.n_splits,
            }

            if pbo_val is None:
                # NOT a pass — the caller's gate fails closed on this.
                logger.error(
                    "PBO NOT MEASURED over %d fold(s) (purge=%dd): %s",
                    result.n_splits,
                    purge_days,
                    result.insufficient_reason,
                )
            else:
                logger.info(
                    "PBO analysis: PBO=%.3f (threshold <%.2f), %d splits, purge=%dd",
                    pbo_val,
                    PBO_GATE_THRESHOLD,
                    result.n_splits,
                    purge_days,
                )
                if pbo_val >= PBO_GATE_THRESHOLD:
                    logger.warning(
                        "PBO >= %.2f (%.3f) — model may be overfit! "
                        "Consider reducing complexity or increasing training data.",
                        PBO_GATE_THRESHOLD,
                        pbo_val,
                    )

            return pbo_result

        except Exception:
            logger.warning("PBO computation failed", exc_info=True)
            return {"pbo": None, "n_splits": 0}
