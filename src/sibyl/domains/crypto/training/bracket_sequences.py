"""Serve-parity training-sequence builder for the bracket-aware retrain (Phase B).

The crypto bracket remediation serves the v17 challengers via the event-ladder
(PR5c): each challenger's ``P(S>boundary)`` is queried on a per-contract
sequence built by :func:`sibyl.domains.crypto.sequence_builder.build_contract_sequence`
(fixed strike, moneyness varies across the lookback window as price moves).

But the challengers were TRAINED on cross-sectional sliding windows over the
``as_of``-sorted sample frame, where each row's strike is spot-relative
(``strike = spot_t * pct``) so moneyness is ~constant within a window. That is a
train/serve skew on the model's single most important feature (moneyness /
norm_distance). This module closes it: it generates training sequences with the
SAME ``build_contract_sequence`` used at serve, so a retrain on these makes
train and serve identical.

Target stays ``P(S>K)`` (``label = 1 if future_close > strike``) — the survival
function the event-ladder composes into coherent band probabilities. (A native
band-membership target is intentionally NOT used: it is sparse/imbalanced and
loses the ladder's coherence; see the remediation plan.)

This is the data-prep keystone; the torch training loop (per architecture) runs
on gmk via ``scripts/retrain_crypto_v17_bracket.py``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np
    import pandas as pd

    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor

from sibyl.domains.base import ContractMetadata


def _threshold_metadata(asset: str, strike: float, expiry: Any) -> ContractMetadata:
    """Single-threshold ``price_above`` metadata at ``strike`` (P(S>K) framing).

    Mirrors the boundary metadata the cohort daemon builds at serve time so the
    sequence's moneyness/norm_distance match exactly.
    """
    extra: dict[str, Any] = {"asset": asset, "strike": strike, "direction": "above"}
    if expiry is not None:
        to_py = getattr(expiry, "to_pydatetime", None)
        dt = to_py() if callable(to_py) else expiry
        extra.update(
            expiry_year=dt.year,
            expiry_month=dt.month,
            expiry_day=dt.day,
            expiry_hour_utc=getattr(dt, "hour", 0),
            expiry_minute_utc=getattr(dt, "minute", 0),
        )
    return ContractMetadata(
        domain="crypto",
        contract_type="price_above",
        raw_id=f"{asset}-train-{strike}",
        extra=extra,
    )


def generate_sample_points(
    n_bars: int,
    *,
    lookback: int,
    horizon_bars: int,
    strike_pcts: Iterable[float] = (0.97, 0.99, 1.0, 1.01, 1.03),
    stride: int = 1,
) -> list[tuple[int, float]]:
    """Anchor/strike-pct pairs for training-sequence generation.

    Each anchor needs ``lookback`` bars of history behind it and ``horizon_bars``
    ahead for the label. ``strike_pcts`` are multiples of the anchor's close
    (spot-relative strikes, like the live bracket ladder around spot).
    """
    pts: list[tuple[int, float]] = []
    first = lookback - 1
    last = n_bars - horizon_bars - 1
    for anchor in range(first, last + 1, max(1, stride)):
        for pct in strike_pcts:
            pts.append((anchor, float(pct)))
    return pts


def build_training_sequences(
    *,
    prices: pd.DataFrame,
    extractor: CryptoFeatureExtractor,
    feature_names: list[str],
    asset: str,
    lookback: int,
    horizon_bars: int,
    sample_points: list[tuple[int, float]] | None = None,
    strike_pcts: Iterable[float] = (0.97, 0.99, 1.0, 1.01, 1.03),
    stride: int = 1,
    context: dict[str, Any] | None = None,
    timestamp_col: str = "timestamp",
    close_col: str = "close",
) -> tuple[np.ndarray, np.ndarray, list[dict[str, Any]]]:
    """Build ``(X, y, meta)`` serve-parity training data for one asset.

    For each ``(anchor_idx, pct)`` sample point:
      * strike = ``close[anchor] * pct``,
      * sequence = ``build_contract_sequence`` over ``prices[:anchor+1]`` with a
        ``price_above`` metadata at that strike (fixed strike → moneyness varies
        across the window, identical to serve),
      * label = ``1 if close[anchor + horizon_bars] > strike else 0`` (P(S>K)).

    Args:
        prices: ascending OHLCV with ``timestamp_col``/``close_col``; must hold
            ``lookback`` bars before each anchor and ``horizon_bars`` after.
        extractor / feature_names: the production extractor + its column order.
        asset: BTC/ETH/...
        lookback: sequence length.
        horizon_bars: label horizon (bars ahead).
        sample_points: explicit ``(anchor_idx, pct)`` pairs; generated from
            ``strike_pcts``/``stride`` when omitted.
        context: static supplementary-context kwargs for the extractor.

    Returns:
        ``(X (N, lookback, F) float32, y (N,) float32, meta)`` — ``meta`` carries
        per-sample ``anchor_idx``/``strike``/``label`` for audit. Samples whose
        sequence can't be built (insufficient history) are dropped.
    """
    import numpy as np

    from sibyl.domains.crypto.sequence_builder import build_contract_sequence

    n = len(prices)
    if sample_points is None:
        sample_points = generate_sample_points(
            n, lookback=lookback, horizon_bars=horizon_bars, strike_pcts=strike_pcts, stride=stride
        )

    closes = prices[close_col].to_numpy(dtype=float)
    rows: list[np.ndarray] = []
    labels: list[float] = []
    meta: list[dict[str, Any]] = []

    for anchor_idx, pct in sample_points:
        label_idx = anchor_idx + horizon_bars
        if anchor_idx < lookback - 1 or label_idx >= n:
            continue
        strike = float(closes[anchor_idx]) * float(pct)
        if strike <= 0:
            continue
        window = prices.iloc[: anchor_idx + 1]
        anchor_ts = window.iloc[-1][timestamp_col]
        expiry_ts = prices.iloc[label_idx][timestamp_col]
        metadata = _threshold_metadata(asset, strike, expiry_ts)
        seq = build_contract_sequence(
            extractor=extractor,
            prices=window,
            metadata=metadata,
            as_of=_to_dt(anchor_ts, expiry_ts),
            lookback=lookback,
            feature_names=feature_names,
            context=context,
            timestamp_col=timestamp_col,
        )
        if seq is None:
            continue
        # P(S >= K): non-strict to match Kalshi's settlement (a "greater" tail
        # settles YES iff S >= floor) and the event_ladder docstring. Strict >
        # would under-label the measure-zero at-strike case (real for discrete
        # settlement prices).
        label = 1.0 if float(closes[label_idx]) >= strike else 0.0
        rows.append(seq)
        labels.append(label)
        meta.append({"anchor_idx": anchor_idx, "strike": strike, "pct": pct, "label": label})

    if not rows:
        return (
            np.empty((0, lookback, len(feature_names)), dtype=np.float32),
            np.empty((0,), dtype=np.float32),
            [],
        )
    return np.stack(rows).astype(np.float32), np.asarray(labels, dtype=np.float32), meta


def _to_dt(ts: Any, fallback: Any) -> Any:
    to_py = getattr(ts, "to_pydatetime", None)
    if callable(to_py):
        try:
            return to_py()
        except Exception:  # noqa: BLE001
            return fallback
    return ts if ts is not None else fallback


def label_horizon_bars(interval: str, days: float = 1.0) -> int:
    """Bars-per-``days`` for a Kalshi-style horizon at the given OHLCV interval."""
    per_day = {"1h": 24, "1d": 1, "5m": 288, "15m": 96, "4h": 6}.get(interval, 24)
    return max(1, int(round(per_day * days)))


# Re-exported for callers wanting the timedelta of one interval-bar.
def _bar_delta(interval: str) -> timedelta:
    minutes = {"1h": 60, "1d": 1440, "5m": 5, "15m": 15, "4h": 240}.get(interval, 60)
    return timedelta(minutes=minutes)
