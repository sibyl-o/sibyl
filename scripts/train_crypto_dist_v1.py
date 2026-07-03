#!/usr/bin/env python3
"""Train the S4 distributional challenger (``crypto_dist_v1``) walk-forward.

LightGBM quantile ensemble (49 levels, pinball loss) over LOG-RETURN targets
``y = ln(settle_proxy / spot_at_decision)`` where the settle proxy is the
OHLCV close at the event hour. Walk-forward over the parquet store: rolling
train window → predict the next window with a strict chronological embargo
(``dist_training.make_walkforward_folds`` / ``fold_masks`` enforce the
settle-time discipline). Held-out per-fold quantile predictions are written
under ``models/crypto_dist_v1/walkforward/`` for
``scripts/eval_crypto_dist_v1.py`` to score (event-level RPS vs baselines).

Also runs the panel-required settle-proxy validation: the OHLCV-close proxy
is compared against actual Kalshi settled outcomes from ``alpha_event_ledger``
where available, and the tracking-error rate lands in the output JSON
(fail-soft: no DB → reported as unavailable, never fabricated).

Registers a ``ModelEntry`` (status ``experimental``, domain ``crypto``,
tags ``[s4_distributional]``) following ``scripts/train_crypto_v17_cohort.py``.

Designed to run on gmk post-merge (operator step):

.. code-block:: bash

    # Full pre-registered run (BTC+ETH hourly store, 1/6/24h horizons)
    uv run python scripts/train_crypto_dist_v1.py \\
        --samples-cache data/crypto/dist_v1_samples.parquet

    # Smoke run (tiny grid, no registration)
    uv run python scripts/train_crypto_dist_v1.py \\
        --stride 24 --max-folds 2 --quantile-subset 9 --no-register

Hyperparameters are PRE-REGISTERED (``dist_model.DEFAULT_LGBM_PARAMS``,
``QUANTILE_GRID``, the walk-forward geometry defaults below) — see the PR
body's evaluation spec. Changing them after seeing eval output invalidates
the pre-registration.
"""

from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from sibyl.domains.crypto.dist_model import (  # noqa: E402
    DEFAULT_LGBM_PARAMS,
    DIST_ARCHITECTURE,
    QUANTILE_GRID,
    CryptoDistModel,
    model_feature_names,
)
from sibyl.domains.crypto.dist_training import (  # noqa: E402
    DEFAULT_HORIZONS_HOURS,
    ProxyValidationResult,
    build_dist_samples,
    fold_masks,
    make_walkforward_folds,
    validate_settle_proxy,
)

logger = logging.getLogger(__name__)

MODEL_ID = "crypto_dist_v1"

# Pre-registered walk-forward geometry.
TRAIN_WINDOW_DAYS = 180
TEST_WINDOW_DAYS = 28
STEP_DAYS = 28
VAL_FRACTION = 0.1  # chronological tail of each train window, for early stop
MIN_AVAILABILITY_PCT = 50.0  # same NaN-floor cut as the v17 cohort trainer


def _git_sha() -> str | None:
    try:
        return (
            subprocess.run(
                ["git", "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                cwd=REPO_ROOT,
                check=True,
                timeout=10,
            ).stdout.strip()
            or None
        )
    except Exception:  # noqa: BLE001 — sha is provenance metadata, not load-bearing
        return None


def _filter_available(samples: pd.DataFrame, feature_cols: list[str], min_pct: float) -> list[str]:
    """Drop features below ``min_pct`` % non-null (v17 cohort NaN-floor cut)."""
    if min_pct <= 0:
        return feature_cols
    from sibyl.domains.crypto.training.sample_generation import feature_availability_report

    report = feature_availability_report(samples, feature_cols)
    kept = [c for c in feature_cols if report.get(c, {}).get("available_pct", 0.0) >= min_pct]
    dropped = len(feature_cols) - len(kept)
    if dropped:
        logger.info("availability filter: dropped %d/%d features", dropped, len(feature_cols))
    if not kept:
        raise RuntimeError(
            f"availability filter at {min_pct}% dropped ALL features — check the panel."
        )
    return kept


def _load_or_build_samples(args: argparse.Namespace) -> pd.DataFrame:
    cache = Path(args.samples_cache) if args.samples_cache else None
    if cache is not None and cache.is_file():
        logger.info("loading samples from cache: %s", cache)
        return pd.read_parquet(cache)

    from sibyl.domains.crypto.data.store import CryptoDataStore
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    store = CryptoDataStore(str(args.data_dir))
    extractor = CryptoFeatureExtractor(interval=args.interval)
    samples = build_dist_samples(
        store=store,
        extractor=extractor,
        interval=args.interval,
        assets=list(args.asset or ("BTC", "ETH")),
        horizons_hours=tuple(args.horizon or DEFAULT_HORIZONS_HOURS),
        stride_bars=args.stride,
        progress_cb=lambda a, k, n: logger.info("samples %s: %d/%d bars", a, k, n),
    )
    if samples.empty:
        raise RuntimeError(
            f"built 0 samples from {args.data_dir} (interval={args.interval}) — "
            "verify the parquet store has hourly bars."
        )
    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        samples.to_parquet(cache, compression="snappy", index=False)
        logger.info("samples cached to %s", cache)
    return samples


def _train_one(
    samples: pd.DataFrame,
    train_mask: pd.Series,
    feature_cols: list[str],
    extractor_names: list[str],
    quantiles: tuple[float, ...],
    interval: str,
) -> CryptoDistModel:
    """Fit on one train window with a chronological val tail for early stop."""
    train_df = samples[train_mask].sort_values("as_of")
    n_val = max(int(len(train_df) * VAL_FRACTION), 100)
    if len(train_df) <= 2 * n_val:
        raise RuntimeError(
            f"train window too small ({len(train_df)} rows) for a {n_val}-row val tail"
        )
    fit_df, val_df = train_df.iloc[:-n_val], train_df.iloc[-n_val:]
    return CryptoDistModel.fit(
        fit_df[feature_cols].to_numpy(dtype=float),
        fit_df["y_log_return"].to_numpy(dtype=float),
        val_df[feature_cols].to_numpy(dtype=float),
        val_df["y_log_return"].to_numpy(dtype=float),
        feature_names=feature_cols,
        extractor_feature_names=extractor_names,
        quantiles=quantiles,
        interval=interval,
    )


def _walkforward(
    samples: pd.DataFrame,
    feature_cols: list[str],
    extractor_names: list[str],
    quantiles: tuple[float, ...],
    args: argparse.Namespace,
) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Rolling train→predict; returns (held-out predictions, fold summaries)."""
    as_of = pd.to_datetime(samples["as_of"])
    folds = make_walkforward_folds(
        as_of.min(),
        as_of.max(),
        train_window_days=args.train_window_days,
        test_window_days=args.test_window_days,
        step_days=args.step_days,
        embargo_hours=int(max(args.horizon or DEFAULT_HORIZONS_HOURS)),
    )
    if args.max_folds is not None:
        folds = folds[-args.max_folds :]
    if not folds:
        raise RuntimeError(
            f"no walk-forward folds fit in [{as_of.min()}, {as_of.max()}] with a "
            f"{args.train_window_days}d train window — widen the data or shrink windows."
        )
    logger.info("walk-forward: %d folds", len(folds))

    pred_frames: list[pd.DataFrame] = []
    fold_meta: list[dict[str, Any]] = []
    for fold in folds:
        train_mask, test_mask = fold_masks(samples, fold)
        n_train, n_test = int(train_mask.sum()), int(test_mask.sum())
        if n_train < args.min_train_rows or n_test == 0:
            logger.warning("fold %d skipped: n_train=%d n_test=%d", fold.fold, n_train, n_test)
            continue
        logger.info(
            "fold %d: train=[%s..%s] n=%d → test=[%s..%s) n=%d",
            fold.fold,
            fold.train_start,
            fold.train_end,
            n_train,
            fold.test_start,
            fold.test_end,
            n_test,
        )
        model = _train_one(
            samples, train_mask, feature_cols, extractor_names, quantiles, args.interval
        )
        test_df = samples[test_mask]
        q_pred = model.predict_quantiles(test_df[feature_cols].to_numpy(dtype=float))
        out = test_df[["asset", "as_of", "horizon_hours", "spot", "y_log_return"]].reset_index(
            drop=True
        )
        if "vol_30d" in test_df.columns:
            out["vol_30d"] = test_df["vol_30d"].reset_index(drop=True)
        for j, tau in enumerate(quantiles):
            out[f"q_{tau:.4f}"] = q_pred[:, j]
        out["fold"] = fold.fold
        pred_frames.append(out)
        fold_meta.append(
            {
                "fold": fold.fold,
                "train_start": str(fold.train_start),
                "train_end": str(fold.train_end),
                "test_start": str(fold.test_start),
                "test_end": str(fold.test_end),
                "n_train": n_train,
                "n_test": n_test,
                "best_iterations": model.manifest.get("best_iterations"),
            }
        )
    if not pred_frames:
        raise RuntimeError("every fold was skipped — not enough data per window.")
    return pd.concat(pred_frames, ignore_index=True), fold_meta


def _proxy_validation(args: argparse.Namespace) -> ProxyValidationResult:
    """Settle-proxy tracking error vs real ledger settlements (fail-soft)."""
    if args.skip_proxy_validation:
        return ProxyValidationResult(0, 0, 0, note="skipped (--skip-proxy-validation)")
    try:
        from sibyl.db import get_db

        db = get_db()
        rows = db.fetch_all_dicts(
            """
            SELECT contract_id, strike_type, floor_strike, cap_strike,
                   outcome, settled_at
            FROM alpha_event_ledger
            WHERE domain = 'crypto'
              AND settled_at IS NOT NULL
              AND outcome IS NOT NULL
              AND strike_type IS NOT NULL
              AND NOT is_backtest
            ORDER BY settled_at DESC
            LIMIT %s
            """,
            (args.proxy_validation_limit,),
        )
    except Exception as exc:  # noqa: BLE001 — measurement fail-soft, reported not hidden
        return ProxyValidationResult(0, 0, 0, note=f"ledger unavailable: {exc}")

    from sibyl.domains.crypto.data.store import CryptoDataStore

    store = CryptoDataStore(str(args.data_dir))
    price_cache: dict[str, pd.DataFrame] = {}

    def _lookup(asset: str, ts: Any) -> float | None:
        df = price_cache.get(asset)
        if df is None:
            df = store.load(asset, args.interval)
            price_cache[asset] = df
        if df.empty:
            return None
        ts = pd.Timestamp(ts)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        col = df["timestamp"]
        if getattr(col.dt, "tz", None) is None:
            col = col.dt.tz_localize("UTC")
        idx = (col - ts).abs().idxmin()
        if abs(col.loc[idx] - ts) > pd.Timedelta(minutes=30):
            return None
        return float(df.loc[idx, "close"])

    return validate_settle_proxy(rows, _lookup)


def _register(args: argparse.Namespace, manifest: dict[str, Any], model_dir: Path) -> None:
    from sibyl.models.registry import ModelEntry, ModelRegistry

    registry = ModelRegistry(path=args.registry_path)
    now = datetime.now(UTC).isoformat()
    entry = ModelEntry(
        model_id=MODEL_ID,
        domain="crypto",
        version=1,
        path=str(model_dir),
        status="experimental",
        trained_at=now,
        registered_at=now,
        n_features=len(manifest["feature_names"]),
        features=list(manifest["feature_names"]),
        assets=list(args.asset or ("BTC", "ETH")),
        n_train=manifest.get("n_train"),
        n_val=manifest.get("n_val"),
        metrics={"walkforward_folds": manifest.get("n_folds")},
        hyperparams={
            "lgbm_params": DEFAULT_LGBM_PARAMS,
            "quantile_grid_size": len(QUANTILE_GRID),
            "train_window_days": args.train_window_days,
            "test_window_days": args.test_window_days,
        },
        description=(
            "S4 distributional challenger: LightGBM quantile CDF over log-returns "
            "(49-level pinball grid, RPS-native; ADR-021 measurement track). "
            "Bracket probs derived from the CDF with floor+renorm coherence gate."
        ),
        tags=["s4_distributional"],
    )
    registry.register(entry)
    logger.info("registered %s (experimental) at %s", MODEL_ID, model_dir)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--data-dir", default="data/crypto")
    p.add_argument("--interval", default="1h")
    p.add_argument("--asset", action="append", help="Repeatable; default BTC, ETH.")
    p.add_argument(
        "--horizon",
        action="append",
        type=int,
        help=f"Horizon hours (repeatable). Default: {list(DEFAULT_HORIZONS_HOURS)}.",
    )
    p.add_argument("--stride", type=int, default=1, help="Decision-bar stride (default 1).")
    p.add_argument("--samples-cache", default=None)
    p.add_argument("--samples-only", action="store_true")
    p.add_argument("--output-root", default="models")
    p.add_argument("--registry-path", default="models/registry.json")
    p.add_argument("--train-window-days", type=int, default=TRAIN_WINDOW_DAYS)
    p.add_argument("--test-window-days", type=int, default=TEST_WINDOW_DAYS)
    p.add_argument("--step-days", type=int, default=STEP_DAYS)
    p.add_argument("--max-folds", type=int, default=None, help="Keep only the last N folds.")
    p.add_argument(
        "--min-train-rows",
        type=int,
        default=1000,
        help="Skip folds with fewer train rows (default 1000; lower for smoke runs).",
    )
    p.add_argument(
        "--quantile-subset",
        type=int,
        default=None,
        help=(
            "SMOKE ONLY: train every k-th quantile of the 49-level grid (keeps "
            "endpoints). A subset run is NOT the pre-registered model — the "
            "manifest records the actual grid used."
        ),
    )
    p.add_argument("--no-register", action="store_true", help="Skip registry registration.")
    p.add_argument("--skip-proxy-validation", action="store_true")
    p.add_argument("--proxy-validation-limit", type=int, default=5000)
    p.add_argument("--json", action="store_true", help="Emit a final JSON summary line.")
    return p


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _build_parser().parse_args(argv)

    quantiles = QUANTILE_GRID
    if args.quantile_subset:
        idx = sorted(
            set(range(0, len(QUANTILE_GRID), max(1, len(QUANTILE_GRID) // args.quantile_subset)))
            | {0, len(QUANTILE_GRID) - 1}
        )
        quantiles = tuple(QUANTILE_GRID[i] for i in idx)
        logger.warning("SMOKE: quantile subset %d/%d levels", len(quantiles), len(QUANTILE_GRID))

    samples = _load_or_build_samples(args)
    logger.info("samples: n=%d", len(samples))
    if args.samples_only:
        return 0

    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

    extractor_names = list(CryptoFeatureExtractor(interval=args.interval).feature_names())
    candidate = [c for c in model_feature_names(extractor_names) if c in samples.columns]
    if not candidate:
        raise RuntimeError("no overlap between extractor features and sample columns.")
    feature_cols = _filter_available(samples, candidate, MIN_AVAILABILITY_PCT)
    samples = samples.dropna(subset=["y_log_return"]).reset_index(drop=True)

    predictions, fold_meta = _walkforward(samples, feature_cols, extractor_names, quantiles, args)

    # Final artifact: retrain on the LAST train window (most recent regime).
    as_of = pd.to_datetime(samples["as_of"])
    folds = make_walkforward_folds(
        as_of.min(),
        as_of.max(),
        train_window_days=args.train_window_days,
        test_window_days=args.test_window_days,
        step_days=args.step_days,
        embargo_hours=int(max(args.horizon or DEFAULT_HORIZONS_HOURS)),
    )
    last_train_mask, _ = fold_masks(samples, folds[-1])
    final_model = _train_one(
        samples, last_train_mask, feature_cols, extractor_names, quantiles, args.interval
    )

    model_dir = Path(args.output_root) / MODEL_ID
    proxy = _proxy_validation(args)
    crossing_rates = []
    for _, row in predictions.sample(n=min(500, len(predictions)), random_state=7).iterrows():
        q = np.array([row[f"q_{t:.4f}"] for t in quantiles], dtype=float)
        crossing_rates.append(float(np.mean(np.diff(q) < 0)))
    extra_manifest: dict[str, Any] = {
        "model_id": MODEL_ID,
        "git_sha": _git_sha(),
        "train_window_days": args.train_window_days,
        "test_window_days": args.test_window_days,
        "step_days": args.step_days,
        "horizons_hours": list(args.horizon or DEFAULT_HORIZONS_HOURS),
        "assets": list(args.asset or ("BTC", "ETH")),
        "stride_bars": args.stride,
        "n_folds": len(fold_meta),
        "folds": fold_meta,
        "quantile_subset_smoke": bool(args.quantile_subset),
        "mean_raw_crossing_rate_sampled": (
            float(np.mean(crossing_rates)) if crossing_rates else None
        ),
        "settle_proxy_validation": proxy.to_dict(),
    }
    final_model.save(model_dir, extra_manifest=extra_manifest)

    wf_dir = model_dir / "walkforward"
    wf_dir.mkdir(parents=True, exist_ok=True)
    predictions.to_parquet(wf_dir / "predictions.parquet", compression="snappy", index=False)
    (wf_dir / "folds.json").write_text(json.dumps(fold_meta, indent=2))
    logger.info(
        "saved %s: %d boosters, %d held-out predictions, proxy tracking-error=%s",
        model_dir,
        len(final_model.boosters),
        len(predictions),
        proxy.tracking_error_rate,
    )

    if not args.no_register:
        manifest = json.loads((model_dir / "manifest.json").read_text())
        _register(args, manifest, model_dir)

    if args.json:
        print(
            json.dumps(
                {
                    "model_id": MODEL_ID,
                    "architecture": DIST_ARCHITECTURE,
                    "model_dir": str(model_dir),
                    "n_samples": len(samples),
                    "n_folds": len(fold_meta),
                    "n_heldout_predictions": len(predictions),
                    "n_quantiles": len(quantiles),
                    "registered": not args.no_register,
                    "settle_proxy_validation": proxy.to_dict(),
                }
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
