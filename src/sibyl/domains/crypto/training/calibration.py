"""Calibration fitting helpers for crypto model training.

Extracted from CryptoModelTrainer to reduce trainer.py size.
These functions fit Platt scaling, Beta calibration, Venn-ABERS,
conformal predictors, and Dirichlet stackers.
"""

from __future__ import annotations

import logging
import math
from typing import Any

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def fit_platt(
    y_pred_proba: np.ndarray,
    y_val: np.ndarray,
) -> dict[str, float] | None:
    """Fit Platt scaling (logistic regression on XGBoost logits).

    Returns dict with 'coef' and 'intercept', or None if fitting fails.
    """
    from sklearn.linear_model import LogisticRegression

    # Convert probabilities to logits, clipping to avoid inf
    probs_clipped = np.clip(y_pred_proba, 1e-7, 1.0 - 1e-7)
    logits = np.log(probs_clipped / (1.0 - probs_clipped))

    try:
        platt = LogisticRegression(C=1e10, solver="lbfgs", max_iter=1000)
        platt.fit(logits.reshape(-1, 1), y_val)
        params = {
            "coef": float(platt.coef_[0, 0]),
            "intercept": float(platt.intercept_[0]),
        }
        logger.info(
            "Platt calibration: coef=%.4f, intercept=%.4f",
            params["coef"],
            params["intercept"],
        )
        return params
    except Exception:
        logger.warning("Platt calibration failed, skipping")
        return None


def fit_venn_abers(
    y_pred_proba: np.ndarray,
    y_val: np.ndarray,
) -> Any | None:
    """Fit Venn-ABERS conformal calibrator on validation predictions.

    Returns a VennAbersCalibrator, or None if fitting fails.
    """
    try:
        from sibyl.learning.venn_abers import VennAbersCalibrator

        cal = VennAbersCalibrator()
        cal.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
        logger.info("Venn-ABERS calibrator fitted on %d samples", len(y_val))
        return cal
    except Exception:
        logger.warning("Venn-ABERS calibration failed, skipping", exc_info=True)
        return None


def fit_beta_calibration(
    y_pred_proba: np.ndarray,
    y_val: np.ndarray,
) -> Any | None:
    """Fit 3-param beta calibration on validation predictions.

    Returns a BetaCalibrator, or None if fitting fails.
    """
    try:
        from sibyl.learning.beta_calibration import BetaCalibrator

        cal = BetaCalibrator()
        cal.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
        logger.info("Beta calibrator fitted on %d samples", len(y_val))
        return cal
    except Exception:
        logger.warning("Beta calibration failed, skipping", exc_info=True)
        return None


def fit_conformal(
    y_pred_proba: np.ndarray,
    y_val: np.ndarray,
) -> Any | None:
    """Fit split conformal predictor on validation predictions.

    Returns a SplitConformalPredictor, or None if fitting fails.
    """
    try:
        from sibyl.learning.conformal_prediction import SplitConformalPredictor

        scp = SplitConformalPredictor(alpha=0.1)
        scp.fit(y_pred_proba.tolist(), [int(v) for v in y_val.tolist()])
        logger.info("Conformal predictor fitted on %d samples", len(y_val))
        return scp
    except Exception:
        logger.warning("Conformal predictor fitting failed, skipping", exc_info=True)
        return None


def fit_dirichlet_stacker(
    ml_probs: np.ndarray,
    bs_probs: np.ndarray,
    y_val: np.ndarray,
) -> Any | None:
    """Fit Dirichlet stacker on ML + BS validation predictions.

    Returns a DirichletStacker, or None if fitting fails.
    """
    try:
        from sibyl.learning.dirichlet_stacker import DirichletStacker

        stacker = DirichletStacker(expert_names=["ml", "bs"])
        stacker.fit(
            {"ml": ml_probs.tolist(), "bs": bs_probs.tolist()},
            [int(v) for v in y_val.tolist()],
        )
        w = stacker.weights()
        logger.info(
            "Dirichlet stacker fitted on %d samples (ml=%.3f, bs=%.3f)",
            len(y_val),
            w["ml"],
            w["bs"],
        )
        return stacker
    except Exception:
        logger.warning("Dirichlet stacker fitting failed, skipping", exc_info=True)
        return None


def fit_catboost_stacker(
    ml_probs: np.ndarray,
    bs_probs: np.ndarray,
    y_val: np.ndarray,
    venn_abers: Any | None,
    val_df: pd.DataFrame,
) -> Any | None:
    """Fit CatBoost meta-stacker on ML + BS + context meta-features.

    Returns a CatBoostMetaStacker, or None if catboost is not installed
    or fitting fails.
    """
    try:
        from sibyl.learning.catboost_stacker import CatBoostMetaStacker

        rows = []
        for i in range(len(ml_probs)):
            # Compute interval width from Venn-ABERS
            interval_width = float("nan")
            if venn_abers is not None:
                try:
                    p_lo, p_hi = venn_abers.predict_interval(float(ml_probs[i]))
                    interval_width = p_hi - p_lo
                except Exception:
                    pass

            tte_years = float("nan")
            vol = float("nan")
            if "expiry_days" in val_df.columns:
                tte_years = float(val_df.iloc[i].get("expiry_days", 7)) / 365.25

            rows.append(
                {
                    "ml_prob": float(ml_probs[i]),
                    "bs_prob": float(bs_probs[i]),
                    "options_prob": float("nan"),
                    "ensemble_std": float("nan"),
                    "interval_width": interval_width,
                    "time_to_expiry": tte_years,
                    "vol": vol,
                    "hmm_regime": float("nan"),
                }
            )

        meta_df = pd.DataFrame(rows)
        stacker = CatBoostMetaStacker(
            n_estimators=200,
            max_depth=4,
            lr=0.03,
            seed=42,
        )
        stacker.fit(meta_df, [int(v) for v in y_val.tolist()])
        logger.info(
            "CatBoost meta-stacker fitted on %d samples",
            len(y_val),
        )
        return stacker
    except ImportError:
        logger.debug("catboost not installed, skipping meta-stacker")
        return None
    except Exception:
        logger.warning(
            "CatBoost meta-stacker fitting failed, skipping",
            exc_info=True,
        )
        return None


def compute_va_width_metrics(
    venn_abers: Any | None,
    y_pred_proba: np.ndarray,
) -> dict[str, float]:
    """Compute Venn-ABERS interval width statistics for monitoring.

    Returns metrics dict with median/q25/q75 widths.
    Logs warning if median width > 0.25 (overly conservative sizing).
    """
    metrics: dict[str, float] = {}
    if venn_abers is None:
        return metrics

    widths: list[float] = []
    for p in y_pred_proba:
        try:
            p_lo, p_hi = venn_abers.predict_interval(float(p))
            widths.append(p_hi - p_lo)
        except Exception:
            continue

    if not widths:
        return metrics

    width_arr = np.array(widths)
    metrics["va_width_median"] = float(np.median(width_arr))
    metrics["va_width_q25"] = float(np.percentile(width_arr, 25))
    metrics["va_width_q75"] = float(np.percentile(width_arr, 75))
    metrics["va_width_pct_over_030"] = float(np.mean(width_arr > 0.3))

    if metrics["va_width_median"] > 0.25:
        logger.warning(
            "Venn-ABERS intervals too wide: median=%.3f, q75=%.3f "
            "(>50%% of intervals exceed 0.3: %.1f%%). "
            "Consider using Beta calibration only for tighter sizing.",
            metrics["va_width_median"],
            metrics["va_width_q75"],
            metrics["va_width_pct_over_030"] * 100,
        )
    else:
        logger.info(
            "Venn-ABERS widths: median=%.3f, q25=%.3f, q75=%.3f",
            metrics["va_width_median"],
            metrics["va_width_q25"],
            metrics["va_width_q75"],
        )

    return metrics


def compute_bs_validation_probs(
    store: Any,
    interval: str,
    val_df: pd.DataFrame,
) -> np.ndarray:
    """Compute Black-Scholes N(d2) for each validation sample.

    Uses 30d realized vol from the sample's price history when available,
    falling back to asset-specific defaults. Requires 'spot', 'strike',
    'expiry_days', and optionally 'asset' columns in val_df.
    """
    from sibyl.domains.crypto.model import (
        DEFAULT_BTC_VOL,
        DEFAULT_ETH_VOL,
        DEFAULT_RISK_FREE,
        _normal_cdf,
    )

    default_vols = {"BTC": DEFAULT_BTC_VOL, "ETH": DEFAULT_ETH_VOL}
    r = DEFAULT_RISK_FREE

    # Pre-compute 30d realized vol per asset from training data
    realized_vols = compute_realized_vols(store, interval, val_df)

    probs = []
    for _, row in val_df.iterrows():
        spot = row.get("spot", 0)
        strike = row.get("strike", 0)
        days = row.get("expiry_days", 7)
        asset = row.get("asset", "BTC")

        if spot <= 0 or strike <= 0 or days <= 0:
            probs.append(0.5)
            continue

        tte = days / 365.25
        # Use realized vol if available, else asset default
        vol = realized_vols.get(asset, default_vols.get(asset, DEFAULT_BTC_VOL))

        d2 = (math.log(spot / strike) + (r - 0.5 * vol**2) * tte) / (vol * math.sqrt(tte))
        probs.append(max(0.01, min(0.99, _normal_cdf(d2))))

    return np.array(probs)


def compute_realized_vols(
    store: Any,
    interval: str,
    val_df: pd.DataFrame,
) -> dict[str, float]:
    """Compute 30d annualized realized vol per asset from stored price data.

    Returns dict of asset -> annualized_vol.
    """
    vols: dict[str, float] = {}
    assets = val_df["asset"].unique() if "asset" in val_df.columns else ["BTC"]

    for asset in assets:
        try:
            prices = store.load(asset, interval)
            if len(prices) >= 31:
                close = prices["close"].values[-31:]
                log_returns = np.diff(np.log(close))
                daily_vol = float(np.std(log_returns))
                # Annualize: daily_vol * sqrt(365) for crypto (trades 365 days)
                vols[asset] = daily_vol * math.sqrt(365)
        except Exception:
            pass  # Fall back to default

    return vols
