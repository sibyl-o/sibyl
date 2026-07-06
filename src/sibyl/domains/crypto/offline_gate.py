"""Phase-2 standing offline fail-fast gate for crypto directional forecast skill.

Pure scorer over the trainer's persisted leakage-safe OOS directional predictions
(<model_dir>/walkforward/directional_oos.parquet). Renders a fail-closed verdict:
does the candidate beat a climatological naive baseline on held-out directional
Brier by a margin, at min_folds, with a one-sided CI? Instant (no model inference).
The live stage-2 RPS paired gate remains the final arbiter; this is the FLOOR.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from sibyl.research.backtest_gate import evaluate_delta_brier

logger = logging.getLogger(__name__)

_ARTIFACT_REL = "walkforward/directional_oos.parquet"

_GATED_STATUSES = frozenset({"shadow_production", "production"})


@dataclass(frozen=True)
class OfflineGateVerdict:
    admitted: bool
    reason: str
    n_folds: int
    mean_delta_brier: float | None
    ci_low: float | None


def naive_base_rate_prob(trailing_log_returns: np.ndarray, log_moneyness: float) -> float:
    """Climatological P(S_T > K) = trailing fraction of h-horizon log-returns
    exceeding log(K/spot). Clipped to [0.01, 0.99]. Empty input => NaN sentinel
    (caller applies a base-rate fallback)."""
    r = np.asarray(trailing_log_returns, dtype=float)
    r = r[np.isfinite(r)]
    if r.size == 0:
        return float("nan")
    frac = float(np.mean(r > log_moneyness))
    return min(0.99, max(0.01, frac))


#: Memoizes _load_price_history by (asset, interval) — but ONLY on success. A
#: cached None (transient load failure / wrong cwd) is NOT memoized, so a later
#: gate invocation re-attempts the load; FIX 3 (below) makes a persistently
#: degraded/missing price store fail-CLOSED instead of silently rubber-stamping
#: a base-rate fallback, so there's no longer a "sticky lenient baseline" risk.
_PRICE_CACHE: dict[tuple[str, str], pd.DataFrame] = {}


def _load_price_history(asset: str, interval: str) -> pd.DataFrame | None:
    """Loads (and memoizes on success only) price history for (asset, interval)."""
    key = (asset, interval)
    cached = _PRICE_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        from sibyl.domains.crypto.data.store import CryptoDataStore

        prices = CryptoDataStore().load(asset, interval)
    except Exception as exc:
        logger.warning(
            "offline_gate: price history load failed asset=%s interval=%s: %r — "
            "naive baseline will fall back to base rate",
            asset,
            interval,
            exc,
        )
        return None
    if prices is None or prices.empty:
        logger.warning(
            "offline_gate: no price history asset=%s interval=%s — "
            "naive baseline will fall back to base rate",
            asset,
            interval,
        )
        return None
    if "timestamp" not in prices.columns or "close" not in prices.columns:
        logger.warning(
            "offline_gate: price history missing timestamp/close columns asset=%s interval=%s — "
            "naive baseline will fall back to base rate",
            asset,
            interval,
        )
        return None
    out = prices.copy()
    out["timestamp"] = pd.to_datetime(out["timestamp"], utc=True)
    _PRICE_CACHE[key] = out
    return out


def _trailing_returns_for_row(
    asset: str, as_of: pd.Timestamp, horizon_days: int, trailing_days: int, interval: str
) -> np.ndarray:
    """Leakage-safe trailing realized ``horizon_days`` log-returns strictly before
    ``as_of`` over ``trailing_days``. Returns empty array if no price store/history."""
    prices = _load_price_history(asset, interval)
    if prices is None:
        return np.array([])
    lower = as_of - pd.Timedelta(days=trailing_days)
    window = prices[(prices["timestamp"] < as_of) & (prices["timestamp"] >= lower)]
    close = window["close"].to_numpy(dtype=float)
    step = max(1, int(horizon_days))
    if close.size <= step:
        return np.array([])
    r = np.log(close[step:] / close[:-step])
    return np.asarray(r[np.isfinite(r)], dtype=float)


def _partition_chronological_folds(df: pd.DataFrame, n_folds: int) -> list[pd.DataFrame]:
    df = df.sort_values("as_of").reset_index(drop=True)
    if len(df) < n_folds:
        return []
    return [f for f in np.array_split(df, n_folds) if len(f) > 0]


def evaluate_crypto_offline_gate(
    model_dir: str, *, min_folds: int = 4, trailing_days: int = 30, interval: str = "1d"
) -> OfflineGateVerdict:
    """Fail-closed offline directional-skill gate for a crypto candidate.

    Reads the candidate's persisted leakage-safe OOS directional predictions,
    partitions them into non-overlapping chronological folds, and scores
    per-fold delta = naive_climatology_brier - challenger_brier (positive =>
    challenger better). Never raises: any failure mode (missing/unreadable/
    empty artifact, bad schema, too few usable folds, or any exception) yields
    admitted=False with a loud logged reason.
    """
    try:
        return _evaluate_crypto_offline_gate_inner(
            model_dir, min_folds=min_folds, trailing_days=trailing_days, interval=interval
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed, never raise out of the gate
        logger.warning(
            "offline_gate: unexpected error for %s: %r — fail-closed BLOCK", model_dir, exc
        )
        return OfflineGateVerdict(False, f"offline_gate:error:{exc}", 0, None, None)


def _evaluate_crypto_offline_gate_inner(
    model_dir: str, *, min_folds: int, trailing_days: int, interval: str
) -> OfflineGateVerdict:
    art = Path(model_dir) / _ARTIFACT_REL
    if not art.exists():
        logger.warning("offline_gate: no artifact at %s — fail-closed BLOCK", art)
        return OfflineGateVerdict(False, "offline_gate:no_artifact", 0, None, None)
    try:
        df = pd.read_parquet(art)
    except Exception as exc:
        logger.warning("offline_gate: unreadable artifact %s: %r — BLOCK", art, exc)
        return OfflineGateVerdict(False, f"offline_gate:unreadable:{exc}", 0, None, None)
    required = {"as_of", "asset", "strike", "expiry_days", "spot", "p_above", "label"}
    if df.empty or not required.issubset(df.columns):
        logger.warning("offline_gate: bad schema at %s — BLOCK", art)
        return OfflineGateVerdict(False, "offline_gate:bad_schema", 0, None, None)
    df = df.copy()
    df["as_of"] = pd.to_datetime(df["as_of"], utc=True)

    p_all = df["p_above"].to_numpy(dtype=float)
    y_all = df["label"].to_numpy(dtype=float)
    if not np.isfinite(p_all).all() or not np.isfinite(y_all).all():
        logger.warning("offline_gate: non-finite p_above/label at %s — BLOCK", art)
        return OfflineGateVerdict(False, "offline_gate:nonfinite_data", 0, None, None)
    if not np.isin(y_all, (0.0, 1.0)).all():
        logger.warning("offline_gate: non-binary labels at %s — BLOCK", art)
        return OfflineGateVerdict(False, "offline_gate:non_binary_labels", 0, None, None)

    # Prefer the real per-model return horizon persisted by the trainer over the
    # "1d" param default — back-compat: artifacts written before this column
    # existed fall through to the caller-supplied ``interval``.
    if "interval" in df.columns and len(df) > 0 and pd.notna(df["interval"].iloc[0]):
        persisted_interval = str(df["interval"].iloc[0]).strip()
        if persisted_interval:
            interval = persisted_interval

    folds = _partition_chronological_folds(df, min_folds)
    if len(folds) < min_folds:
        logger.warning(
            "offline_gate: insufficient folds (%d<%d) at %s — BLOCK", len(folds), min_folds, art
        )
        reason = f"offline_gate:insufficient_folds:{len(folds)}<{min_folds}"
        return OfflineGateVerdict(False, reason, len(folds), None, None)

    prior_base_rate = 0.5  # first fold has no prior; neutral base rate
    deltas: list[float | None] = []
    for fold in folds:
        p = fold["p_above"].to_numpy(dtype=float)
        y = fold["label"].to_numpy(dtype=float)
        chal = float(np.mean((p - y) ** 2))
        naive_ps: list[float] = []
        n_fallback = 0
        for _, row in fold.iterrows():
            spot = float(row["spot"])
            strike = float(row["strike"])
            if spot > 0 and strike > 0:
                lm = math.log(strike / spot)
                tr = _trailing_returns_for_row(
                    str(row["asset"]),
                    row["as_of"],
                    int(row["expiry_days"]),
                    trailing_days,
                    interval,
                )
                nb = naive_base_rate_prob(tr, lm)
            else:
                # Degenerate spot/strike (<=0): not a real lm=0.0 signal — treat
                # as a fallback row rather than silently assuming ATM.
                nb = float("nan")
            if math.isnan(nb):
                n_fallback += 1
                naive_ps.append(prior_base_rate)
            else:
                naive_ps.append(nb)
        if n_fallback == len(fold):
            logger.warning(
                "offline_gate: fold has NO real trailing-return baseline (price store "
                "missing/unresolvable?) at %s — BLOCK (degraded baseline is not a valid floor)",
                art,
            )
            return OfflineGateVerdict(
                False, "offline_gate:degraded_baseline", len(folds), None, None
            )
        naive = float(np.mean((np.asarray(naive_ps) - y) ** 2))
        delta = naive - chal  # positive => challenger better (Brier lower-is-better)
        if not math.isfinite(delta):
            logger.warning("offline_gate: non-finite fold delta at %s — BLOCK", art)
            return OfflineGateVerdict(False, "offline_gate:degenerate_fold", len(folds), None, None)
        deltas.append(delta)
        # Clamped like naive_base_rate_prob: an all-0/all-1 fold must not set the
        # next fold's fallback baseline to a degenerate 0.0/1.0 (which would
        # inflate the delta and false-admit). Only past folds inform the next.
        prior_base_rate = min(0.99, max(0.01, float(np.mean(y))))

    verdict = evaluate_delta_brier(deltas, min_folds=min_folds)
    reason = f"offline_gate:{'PASS' if verdict.point_pass else 'BLOCK'}:{verdict.reason}"
    if not verdict.point_pass:
        logger.warning(
            "offline_gate BLOCK model_dir=%s folds=%d mean_delta=%s ci_low=%s",
            model_dir,
            verdict.n_folds,
            verdict.mean_delta_ic,
            verdict.ci_low,
        )
    return OfflineGateVerdict(
        verdict.point_pass, reason, verdict.n_folds, verdict.mean_delta_ic, verdict.ci_low
    )


def _is_crypto_model_id(model_id: str) -> bool:
    return model_id.startswith("crypto")


def enforce_offline_gate_or_bypass(
    model_id: str, model_dir: str, to_status: str, *, bypass: bool, actor: str
) -> tuple[bool, str]:
    """Gate a MANUAL promote. Returns (allowed, reason).

    Only crypto UPGRADES (to shadow_production/production) are gated. Downgrades,
    laterals, and non-crypto are allowed. ``bypass`` allows the promote but emits
    a loud ERROR audit log (break-glass). Otherwise the offline directional-skill
    gate decides; a non-admit REFUSES.
    """
    if to_status not in _GATED_STATUSES:
        return True, "offline_gate:status_not_gated"
    if not _is_crypto_model_id(model_id):
        return True, "offline_gate:not_crypto"
    if bypass:
        logger.error(
            "OFFLINE_GATE SKIPPED_MANUAL model_id=%s to_status=%s actor=%s — challenger "
            "admitted WITHOUT offline directional-skill verification (break-glass).",
            model_id,
            to_status,
            actor,
        )
        return True, "SKIPPED_MANUAL"
    verdict = evaluate_crypto_offline_gate(model_dir)
    return verdict.admitted, verdict.reason
