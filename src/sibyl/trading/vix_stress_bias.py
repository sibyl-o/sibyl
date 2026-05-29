"""VIX-driven futures_share bias (FU2 PR-7).

A zero-cost alternative to the ES Bates stress-headroom path (PR-5/6).
The ES surface needs CME futures-options market data, which IBKR retail
doesn't sell and specialized vendors charge $40-60/mo for — not
justifiable for a paper-trading system with no revenue path.

VIX is the canonical equity tail-risk proxy: free via FRED ``VIXCLS``
(already ingested by the economics pipeline into
``data/crypto/macro_VIXCLS.parquet``), daily-updated, and ~0.95
daily-correlated with ES realized vol. We lose the per-tenor surface
decomposition the Bates path offered, but gain a signal that works
today against data already on disk.

Sign convention (matches :func:`compute_futures_share_bias`):

- **High VIX** (above rolling baseline) → market stress → bias
  futures_share DOWN toward ``floor``
- **Low VIX** (below baseline) → calm regime → bias UP toward ``ceil``
- VIX unavailable → return ``base`` with ``biased=False``

Reuses :class:`StressBiasResult` (``source="vix"``); the ``es_mean``
field carries the VIX z-score so the dashboard + probe render unchanged.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import numpy as np

from sibyl.trading.es_stress_bias import StressBiasResult

# Long-run VIX statistics used when the rolling window is too short to
# estimate a baseline. VIX has averaged ~19-20 with a std of ~7-8 over
# the past two decades; these are conservative round numbers. The
# rolling estimate (when available) supersedes them.
_FALLBACK_BASELINE = 19.0
_FALLBACK_STD = 7.0
# Minimum history points before we trust a rolling baseline/std over
# the fallback constants. 60 trading days ≈ one quarter.
_MIN_HISTORY = 60


def read_vix_signal(
    data_dir: str = "data/crypto",
    lookback: int = 252,
) -> tuple[float | None, np.ndarray | None]:
    """Read the latest VIX + its trailing history from the FRED parquet.

    Returns ``(vix_now, vix_history)``. Either may be ``None`` when the
    parquet is missing or empty — the caller treats that as "no signal"
    and stays at base.

    Uses :class:`MacroDataProvider` so the read shares the same TTL
    cache + parquet-layout handling as every other macro consumer.
    """
    from sibyl.domains.shared.macro_provider import MacroDataProvider

    try:
        provider = MacroDataProvider(data_dir=data_dir)
        macro = provider.load()
    except Exception:  # noqa: BLE001 — fail-soft, no signal on read error
        return None, None

    now = datetime.now(UTC)
    vix_now = MacroDataProvider.latest_value(macro, "VIXCLS", now)
    vix_hist = MacroDataProvider.series_array(macro, "VIXCLS", now, lookback)
    return vix_now, vix_hist


def compute_vix_share_bias(
    vix_now: float | None,
    vix_history: np.ndarray | None,
    *,
    base: float = 0.30,
    floor: float = 0.20,
    ceil: float = 0.40,
    saturation_z: float = 1.0,
) -> StressBiasResult:
    """Map a VIX level to a futures_share in ``[floor, ceil]``.

    Args:
        vix_now: latest VIX close, or ``None`` when unavailable.
        vix_history: trailing VIX values for the rolling baseline + std.
            When fewer than ``_MIN_HISTORY`` points, the long-run
            fallback constants are used instead.
        base/floor/ceil: same semantics as
            :func:`compute_futures_share_bias`.
        saturation_z: |z-score| at which the bias reaches ~76% of the
            way to the bound (``tanh(1) ≈ 0.76``). Default 1.0 means a
            one-standard-deviation VIX move produces a meaningful but
            not saturated tilt.

    Returns:
        :class:`StressBiasResult` with ``source="vix"``. The ``es_mean``
        field carries the computed VIX z-score (signed: positive =
        elevated VIX = stress). ``sign_agreement`` is always ``None``
        (no cross-signal agreement check applies to a single scalar).

    Invariants:
        - ``floor <= base <= ceil`` (raises ``ValueError`` otherwise)
        - ``floor <= result.futures_share <= ceil`` always
        - ``vix_now is None`` → ``base``, ``biased=False``
    """
    if not (floor <= base <= ceil):
        raise ValueError(f"invariant violated: floor={floor} <= base={base} <= ceil={ceil}")
    if saturation_z <= 0:
        raise ValueError(f"saturation_z must be > 0, got {saturation_z}")

    if vix_now is None or vix_now <= 0:
        return StressBiasResult(
            futures_share=base,
            base=base,
            floor=floor,
            ceil=ceil,
            es_mean=None,
            sign_agreement=None,
            biased=False,
            reason="vix_unavailable",
            source="vix",
        )

    # Rolling baseline + std when we have enough history; else fallback.
    if vix_history is not None and len(vix_history) >= _MIN_HISTORY:
        baseline = float(np.mean(vix_history))
        std = float(np.std(vix_history, ddof=1))
        if std <= 0:
            std = _FALLBACK_STD
    else:
        baseline = _FALLBACK_BASELINE
        std = _FALLBACK_STD

    z = (vix_now - baseline) / std

    # High VIX = stress = reduce futures. Negate z so elevated VIX maps
    # to a negative activation (toward floor), matching the es_bates
    # convention where negative = stress.
    activation = math.tanh(-z / saturation_z)

    if activation >= 0:
        share = base + activation * (ceil - base)
        reason = "vix_favorable"
    else:
        share = base + activation * (base - floor)
        reason = "vix_stress_detected"

    share = max(floor, min(ceil, share))

    return StressBiasResult(
        futures_share=share,
        base=base,
        floor=floor,
        ceil=ceil,
        es_mean=round(z, 6),  # VIX z-score in the shared display slot
        sign_agreement=None,
        biased=True,
        reason=reason,
        source="vix",
    )
