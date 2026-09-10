#!/usr/bin/env python
"""Planted-signal harness for the equities LambdaRank early-stopping question.

WHY THIS EXISTS
---------------
On the ADR-028 shared-calendar basis the v7 recipe stops at 2-16 trees
(``docs/preregistration/2026-09-01-...-paired-retrain.md`` §2), and §5-d records
that as a confound: "a delta-IC can be a stopping-time artifact". Nothing could
test it, because the only instrument was the real store, where the true signal is
unknown and every draw also moves the data.

This harness supplies the missing control: a synthetic panel with the SAME SHAPE
as the corrected-basis run and a signal of KNOWN strength, so "the recipe stopped
early" and "the recipe found what was there" become separately measurable. It
runs the REAL code — ``build_regression_target``, ``_walk_forward_split``,
``compute_rank_ic`` — and ``--self-check`` proves the parametrised trainer below
reproduces ``EquitiesModelTrainer._train_lambdarank`` bit-for-bit under
production settings, so an arm differs from production in exactly its one knob.

It is a DIAGNOSTIC. It measures the recipe; it does not propose one. Nothing here
is imported by the trainer and no arm but ``production`` describes a deployed
model. Any recipe change it motivates belongs in a pre-registration, because the
ADR-028 gate bar (0.0563) was measured under the production arm.

SHAPE (matches the deployed run: 50 test periods x 431 names)
    1433 business days -> every 5th sampled -> 252-trading-day forward label
    -> ~52 train dates / ~31 val_es dates / 50 test dates, 431 names, 113 features

The label is built as a rolling 252-day sum of daily shocks, so adjacent sampled
dates share 247/252 of their label window: the overlapping-label structure that
makes ~50 cross-sections worth ~2 independent observations (§5-e) is reproduced,
not assumed away.

USAGE
    uv run python scripts/repro_equities_lambdarank_earlystop.py --self-check
    # sd across model seeds on ONE panel (the trial's sd_AA):
    uv run python scripts/repro_equities_lambdarank_earlystop.py --panel-seed 0
    # the null: no signal exists, so any spread is the instrument's own noise
    uv run python scripts/repro_equities_lambdarank_earlystop.py --panel-seed 0 --signal 0.0
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sibyl.domains.equities.cross_sectional import (  # noqa: E402
    build_regression_target,
    compute_rank_ic,
)
from sibyl.domains.equities.trainer import (  # noqa: E402
    EquitiesModelTrainer,
    EquitiesTrainerConfig,
)

N_TICKERS = 431  # metadata.json: names_per_period
N_FEATURES = 113  # post-Boruta count of the ADR-028 gate-bar run
N_DAYS = 1433  # daily calendar of the live price store
HORIZON = 252  # trading days
STEP = 5  # sample_frequency_days
QUALITY_HALFLIFE = 60  # trading days; AR(1) persistence of the latent signal


def make_panel(
    panel_seed: int,
    signal_strength: float,
    n_features: int = N_FEATURES,
) -> tuple[pd.DataFrame, pd.Series]:
    """A (ticker, date) panel whose feature 0 predicts the forward label.

    ``signal_strength`` is the per-day loading of a slow AR(1) latent "quality"
    on the daily excess return. 0.0 plants nothing (the null); ~0.02-0.04 puts
    the achievable rank IC in the band ADR-028 calls plausible for a 252-day
    ranker on ~440 US names. Every other feature is an AR(1) with the same
    persistence and no relation to the label, so a selector cannot separate the
    real one by its autocorrelation alone.
    """
    rng = np.random.default_rng(panel_seed)
    cal = pd.bdate_range("2019-06-20", periods=N_DAYS, tz="UTC")
    phi = 0.5 ** (1.0 / QUALITY_HALFLIFE)
    shock = float(np.sqrt(1.0 - phi**2))

    def _ar1() -> np.ndarray:
        z = np.empty((N_DAYS, N_TICKERS))
        z[0] = rng.standard_normal(N_TICKERS)
        for t in range(1, N_DAYS):
            z[t] = phi * z[t - 1] + shock * rng.standard_normal(N_TICKERS)
        return z

    quality = _ar1()
    daily = signal_strength * quality + rng.standard_normal((N_DAYS, N_TICKERS))

    # forward HORIZON-day sum; the last HORIZON rows have no label
    cum = np.vstack([np.zeros((1, N_TICKERS)), np.cumsum(daily, axis=0)])
    fwd = cum[HORIZON:N_DAYS] - cum[0 : N_DAYS - HORIZON]

    idx = np.arange(0, N_DAYS, STEP)
    idx = idx[idx < N_DAYS - HORIZON]

    feat = np.empty((len(idx), N_TICKERS, n_features))
    # feature 0 observes `quality` through measurement noise
    feat[:, :, 0] = quality[idx] + 0.5 * rng.standard_normal((len(idx), N_TICKERS))
    for j in range(1, n_features):
        feat[:, :, j] = _ar1()[idx]

    dates = np.repeat(cal[idx].values, N_TICKERS)
    tickers = np.tile(np.array([f"T{i:04d}" for i in range(N_TICKERS)]), len(idx))
    X = pd.DataFrame(
        feat.reshape(-1, n_features),
        columns=[f"f{j:03d}" for j in range(n_features)],
        index=pd.MultiIndex.from_arrays(
            [tickers, pd.DatetimeIndex(dates)], names=["ticker", "date"]
        ),
    )
    returns = pd.DataFrame({"date": dates, "ticker": tickers, "fwd_return": fwd[idx].reshape(-1)})
    target = build_regression_target(returns, sector_map=None, vol_series=None, winsor_pct=0.01)
    target.index = X.index
    return X, target


def train_arm(
    trainer: EquitiesModelTrainer,
    X_train: pd.DataFrame,
    y_train: pd.Series,
    X_val_es: pd.DataFrame,
    y_val_es: pd.Series,
    sample_weights: np.ndarray | None,
    feature_names: list[str],
    *,
    eval_at: tuple[int, ...] = (5, 10),
    use_early_stopping: bool = True,
    stop_on_rank_ic: bool = False,
    first_metric_only: bool = False,
) -> Any:
    """``_train_lambdarank`` with ONLY the eval configuration parametrised.

    Kept as a copy rather than a refactor of the trainer on purpose: the
    production path must not grow a knob for a diagnostic. ``--self-check``
    is what makes the copy trustworthy.
    """
    import lightgbm as lgb
    from scipy.stats import spearmanr

    cfg = trainer.config

    sort_order = X_train.index.sortlevel("date")[1]
    X_train = X_train.iloc[sort_order]
    y_train = y_train.iloc[sort_order]
    if sample_weights is not None:
        sample_weights = sample_weights[sort_order]
    val_sort = X_val_es.index.sortlevel("date")[1]
    X_val_es = X_val_es.iloc[val_sort]
    y_val_es = y_val_es.iloc[val_sort]

    train_dates = X_train.index.get_level_values("date")
    train_groups = train_dates.value_counts().sort_index().values
    val_dates = X_val_es.index.get_level_values("date")
    val_groups = val_dates.value_counts().sort_index().values

    y_train_rank = np.clip((y_train.values * 4).astype(int), 0, 4)
    y_val_rank = np.clip((y_val_es.values * 4).astype(int), 0, 4)

    params: dict[str, Any] = {
        "objective": "lambdarank",
        "metric": "ndcg",
        "ndcg_at": list(eval_at),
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
        params["deterministic"] = True
        params["force_row_wise"] = True
    if stop_on_rank_ic:
        params["metric"] = "None"
        params.pop("ndcg_at")

    model = lgb.LGBMRanker(**params)
    callbacks = [lgb.log_evaluation(0)]
    if use_early_stopping:
        callbacks.insert(
            0,
            lgb.early_stopping(
                cfg.early_stopping_rounds,
                first_metric_only=first_metric_only,
                verbose=False,
            ),
        )

    val_date_values = val_dates.values

    def _rank_ic_metric(y_true: np.ndarray, y_pred: np.ndarray) -> tuple[str, float, bool]:
        """Mean per-date Spearman IC — the quantity the promotion gate reads."""
        ics: list[float] = []
        for day in np.unique(val_date_values):
            mask = val_date_values == day
            if mask.sum() < 10:  # compute_rank_ic's own cohort floor
                continue
            corr, _ = spearmanr(y_pred[mask], y_true[mask])
            if not np.isnan(corr):
                ics.append(float(corr))
        return "val_rank_ic", (float(np.mean(ics)) if ics else 0.0), True

    fit_kwargs: dict[str, Any] = {
        "group": train_groups,
        "eval_set": [(X_val_es.values, y_val_rank)],
        "eval_group": [val_groups],
        "sample_weight": sample_weights,
        "feature_name": feature_names,
        "callbacks": callbacks,
    }
    if stop_on_rank_ic:
        fit_kwargs["eval_metric"] = _rank_ic_metric
    else:
        fit_kwargs["eval_metric"] = "ndcg"
        fit_kwargs["eval_at"] = list(eval_at)

    model.fit(X_train.values, y_train_rank, **fit_kwargs)
    return model


#: production is the DEPLOYED recipe; the rest are diagnostic contrasts.
ARMS: dict[str, dict[str, Any]] = {
    "production": {"eval_at": (5, 10), "use_early_stopping": True},
    "ndcg_full_group": {"eval_at": (500,), "use_early_stopping": True},
    "stop_on_rank_ic": {"use_early_stopping": True, "stop_on_rank_ic": True},
    "no_early_stopping": {"use_early_stopping": False},
}


def _prepare(panel_seed: int, model_seed: int, signal: float) -> tuple[Any, ...]:
    cfg = EquitiesTrainerConfig(
        mode="cross_sectional",
        model_type="lambdarank",
        target_horizon_days=HORIZON,
        sample_frequency_days=STEP,
        train_years=2,
        val_years=1,
        test_months=12,
        random_state=model_seed,
        lgbm_deterministic=True,
    )
    trainer = EquitiesModelTrainer(cfg)
    X, y = make_panel(panel_seed, signal)
    splits = trainer._walk_forward_split(X, y)
    X_train, X_val_es, _, X_test, y_train, y_val_es, _, y_test = splits
    weights = trainer._exponential_weights(
        X_train.index.get_level_values("date"), cfg.sample_weight_halflife_days
    )
    return trainer, X_train, y_train, X_val_es, y_val_es, X_test, y_test, weights


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, nargs="+", default=[42, 7, 101, 2024, 3, 11, 77, 505])
    parser.add_argument("--signal", type=float, default=0.04)
    parser.add_argument("--arms", nargs="+", default=list(ARMS), choices=list(ARMS))
    parser.add_argument(
        "--panel-seed",
        type=int,
        default=None,
        help="fix the panel to this seed so ONLY random_state varies (the trial's "
        "sd_AA). Omit to redraw the panel per seed (the weekly across-draw scatter).",
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="assert train_arm('production') == EquitiesModelTrainer._train_lambdarank",
    )
    args = parser.parse_args()

    if args.self_check:
        ok = True
        for seed in args.seeds[:2]:
            trainer, X_tr, y_tr, X_es, y_es, X_te, _, w = _prepare(
                args.panel_seed if args.panel_seed is not None else seed, seed, args.signal
            )
            names = list(X_tr.columns)
            real = trainer._train_lambdarank(X_tr, y_tr, X_es, y_es, w, names)
            copy = train_arm(trainer, X_tr, y_tr, X_es, y_es, w, names, **ARMS["production"])
            same = real.best_iteration_ == copy.best_iteration_ and np.allclose(
                real.predict(X_te), copy.predict(X_te)
            )
            ok = ok and same
            print(
                json.dumps(
                    {
                        "self_check_seed": seed,
                        "identical": bool(same),
                        "best_iteration": [real.best_iteration_, copy.best_iteration_],
                    }
                )
            )
        return 0 if ok else 1

    results: dict[str, list[dict[str, Any]]] = {arm: [] for arm in args.arms}
    for seed in args.seeds:
        panel = args.panel_seed if args.panel_seed is not None else seed
        trainer, X_tr, y_tr, X_es, y_es, X_te, y_te, w = _prepare(panel, seed, args.signal)
        names = list(X_tr.columns)
        test_dates = X_te.index.get_level_values("date").values
        for arm in args.arms:
            model = train_arm(trainer, X_tr, y_tr, X_es, y_es, w, names, **ARMS[arm])
            ic = compute_rank_ic(model.predict(X_te), y_te.values, test_dates)
            row = {
                "arm": arm,
                "seed": seed,
                "trees": int(model.booster_.num_trees()),
                "rank_ic": round(float(ic.rank_ic), 4),
                "ir": round(float(ic.rank_ic_ir), 3),
                "n_periods": int(ic.n_periods),
            }
            results[arm].append(row)
            print(json.dumps(row), flush=True)

    print(
        f"\nSUMMARY  signal={args.signal}  K={len(args.seeds)}  "
        f"panel_seed={args.panel_seed}  (None = panel redrawn per seed)"
    )
    for arm in args.arms:
        ics = np.array([r["rank_ic"] for r in results[arm]])
        trees = sorted(r["trees"] for r in results[arm])
        print(
            f"  {arm:<20} trees={str(trees):<34} mean_IC={ics.mean():+.4f}  "
            f"sd_IC={ics.std(ddof=1):.4f}  min={ics.min():+.4f}  max={ics.max():+.4f}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
