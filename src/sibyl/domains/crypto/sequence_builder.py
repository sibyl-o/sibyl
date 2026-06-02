"""Per-contract feature-sequence builder — shared by serve + train.

Why this exists
---------------
The v17 cohort's DL sequence experts (TFT, Mamba, iTransformer, KAN, WaveNet)
consume a ``(lookback, n_features)`` array. Two prior approaches were wrong:

* **Cohort serve (FeatureHistoryBuffer)** appended one feature dict *per
  contract* per cycle and read the last ``lookback`` entries — so a "sequence"
  was a cross-contract mix, and at a live-scan universe of ~hundreds of
  contracts it overflowed the 60-slot ring within a single cycle (zero temporal
  span).
* **Training** (``tft_trainer._build_sequences`` et al.) slid a ``lookback``
  window over the ``as_of``-sorted sample frame, which interleaves every
  strike/expiry combo per timestamp — also a cross-sectional blend, not a clean
  per-contract time series.

Both are replaced by this single builder: for one contract, walk the last
``lookback`` OHLCV bars ending at ``as_of`` and extract that contract's feature
vector with ``prices`` truncated to each bar (point-in-time on the OHLCV-derived
features). Using the SAME function at serve time (cohort daemon) and train time
(Phase B sample generation) restores train/serve parity with a sensible
per-contract sequence semantics.

Point-in-time scope: the OHLCV-derived features (the bulk) are strictly
point-in-time because the price window is truncated per bar. Supplementary
context (funding/OI/macro/on-chain/...) is passed through to ``extract`` with
each bar's ``as_of``; the extractor filters those frames by ``as_of`` where it
supports it. Callers that need strict per-bar supplementary slicing can pass a
``context_fn`` instead of a static ``context`` dict.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np
    import pandas as pd

    from sibyl.domains.base import ContractMetadata
    from sibyl.domains.crypto.features.extractor import CryptoFeatureExtractor


def build_contract_sequence(
    *,
    extractor: CryptoFeatureExtractor,
    prices: pd.DataFrame,
    metadata: ContractMetadata,
    as_of: datetime,
    lookback: int,
    feature_names: Iterable[str],
    context: dict[str, Any] | None = None,
    context_fn: Callable[[datetime], dict[str, Any]] | None = None,
    timestamp_col: str = "timestamp",
) -> np.ndarray | None:
    """Build a ``(lookback, n_features)`` per-contract sequence from OHLCV history.

    Args:
        extractor: the production ``CryptoFeatureExtractor``.
        prices: OHLCV DataFrame (ascending by ``timestamp_col``) with at least
            ``lookback`` bars whose newest bar is at/just before ``as_of``. More
            history is better — the extractor's own internal lookbacks read it.
        metadata: the contract's ``ContractMetadata`` (carries strike/floor/cap).
        as_of: current time (the right edge of the sequence).
        lookback: number of timesteps (rows) in the returned sequence.
        feature_names: exact column order to emit (the model's training order).
        context: static supplementary-context kwargs for ``extractor.extract``
            (e.g. funding/oi/macro). Applied to every bar. Mutually exclusive
            with ``context_fn``.
        context_fn: per-bar supplementary context: ``context_fn(bar_as_of)`` →
            kwargs. Use for strict point-in-time supplementary slicing.
        timestamp_col: name of the timestamp column in ``prices``.

    Returns:
        ``(lookback, n_features)`` float32 array, or ``None`` when there are
        fewer than ``lookback`` bars (caller decides cold-start handling).
    """
    import numpy as np

    if lookback < 1:
        raise ValueError(f"lookback must be >= 1, got {lookback}")
    if context is not None and context_fn is not None:
        raise ValueError("pass either context or context_fn, not both")
    if prices is None or getattr(prices, "empty", True):
        return None
    n = len(prices)
    if n < lookback:
        return None

    names = list(feature_names)
    static_ctx = dict(context or {})
    rows: list[list[float]] = []

    # The last `lookback` bars: windows ending at indices [n-lookback ... n-1].
    for end_idx in range(n - lookback + 1, n + 1):
        window = prices.iloc[:end_idx]
        bar_ts = window.iloc[-1][timestamp_col]
        bar_as_of = _as_datetime(bar_ts, fallback=as_of)
        ctx = context_fn(bar_as_of) if context_fn is not None else static_ctx
        feat = extractor.extract(
            prices=window,
            metadata=metadata,
            as_of=bar_as_of,
            **ctx,
        )
        rows.append([_as_float(feat.get(f)) for f in names])

    return np.array(rows, dtype=np.float32)


def _as_datetime(ts: Any, *, fallback: datetime) -> datetime:
    """Coerce a pandas Timestamp / datetime / parseable value to datetime."""
    if isinstance(ts, datetime):
        return ts
    to_py = getattr(ts, "to_pydatetime", None)
    if callable(to_py):
        try:
            converted = to_py()
        except Exception:  # noqa: BLE001
            return fallback
        return converted if isinstance(converted, datetime) else fallback
    return fallback


def _as_float(value: Any) -> float:
    """NaN-fill anything non-numeric (DL experts call nan_to_num internally)."""
    if value is None:
        return float("nan")
    try:
        return float(value)
    except (ValueError, TypeError):
        return float("nan")
