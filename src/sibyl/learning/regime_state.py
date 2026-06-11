"""Composite regime state aggregating all regime detector outputs.

A single dataclass that collects signals from HMM, correlation, Hurst,
VIX x COR quadrant, GMM macro, credit spread, vol percentile, crypto HMM,
inflation regime, and RV ratio detectors.

All fields default to None (detector hasn't run yet). Consumers guard
with ``if state.field is not None`` before using values.

Usage::

    state = RegimeState()
    state.hmm_regime = 0       # bear (0=bear, 1=neutral, 2=bull)
    state.macro_regime = 3     # crisis
    state.credit_regime = 2    # risk-off
    # pass to RegimeExecutionTactics.adjust_from_state(...)
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class RegimeState:
    """Aggregated regime state across all detectors.

    Fields are grouped by detector source. All default to None,
    meaning the corresponding detector has not run or has no opinion.
    """

    # HMM direction (existing hmm_regime.py)
    hmm_regime: int | None = None  # 0=bear, 1=neutral, 2=bull
    hmm_bull_prob: float | None = None
    hmm_bear_prob: float | None = None

    # Correlation (existing correlation_regime.py)
    correlation_regime: int | None = None  # 0=low, 1=normal, 2=high
    cor_level: float | None = None  # mean |rho|

    # VIX x COR quadrant (Item 2.1)
    vix_cor_quadrant: int | None = None  # 0=calm, 1=herding, 2=idio_stress, 3=panic
    vix_level: float | None = None
    # cor_level shared with correlation regime above

    # Hurst exponent (Item 2.2)
    hurst: float | None = None
    hurst_regime: int | None = None  # 0=mean_revert, 1=random_walk, 2=momentum

    # Vol percentile (existing vol_regime.py)
    vol_regime: int | None = None  # 0=low, 1=medium, 2=high
    vol_percentile: float | None = None

    # GMM macro (Item 2.4)
    macro_regime: int | None = None  # 0=growth, 1=inflation, 2=precarious, 3=crisis
    macro_regime_prob: float | None = None

    # Crypto RV ratio (Item 2.5)
    rv_ratio: float | None = None
    norm_momentum: float | None = None
    rv_regime: int | None = None  # 0=contraction, 1=neutral, 2=expansion

    # Inflation regime (Item 2.6)
    inflation_regime: int | None = None  # 0=down, 1=stable, 2=up
    stock_bond_corr: float | None = None

    # Credit spread (Item 2.7)
    credit_regime: int | None = None  # 0=risk_on, 1=caution, 2=risk_off
    hy_oas_bps: float | None = None
    hy_oas_zscore: float | None = None

    # Crypto HMM 4H (Item 2.8)
    crypto_hmm_regime: int | None = None  # 0=bear, 1=neutral, 2=bull
    crypto_hmm_confirmed: bool | None = None

    # VIX × Correlation character (2D regime classification)
    character: str | None = None  # "calm", "trending", "volatile", "crisis"

    # Recession probability (v8: logistic on yield curve / HY OAS / ISM)
    recession_prob: float | None = None  # P(recession in 12 months), 0-1

    # Earnings season intensity (v8: fraction of S&P 500 reporting soon)
    earnings_season_intensity: float | None = None  # 0-1, >0.3 = peak season

    def regime_probabilities(self) -> dict[int, float] | None:
        """Return the bull/neutral/bear regime probability vector.

        Used by ``PortfolioOrchestrator`` when ``SIBYL_REGIME_CONDITIONAL_COV``
        is enabled to weight per-regime covariance matrices into a
        forward-looking covariance (Ang & Bekaert 2002).

        Returns a ``dict[int, float]`` keyed ``{0: bull, 1: neutral,
        2: bear}`` summing to 1.0, or ``None`` if no HMM posterior is
        available. This dict's 0=bull / 2=bear index convention matches
        ``RegimeAdaptiveCovariance.adjust_state_conditional``. NB it is the
        REVERSE of the ``hmm_regime`` int field above (0=bear, 2=bull — the
        detector's semantic ordering); this method reads the explicitly
        labelled ``hmm_bull_prob`` / ``hmm_bear_prob``, so its index choice
        is independent of that field. (Flagged 2026-06-10: the covariance
        consumer's convention has not been re-audited against the detector.)

        Implementation: derives neutral as ``max(0, 1 - bull - bear)``
        so callers don't need a third explicit field. If both bull and
        bear probs are missing, returns None.
        """
        if self.hmm_bull_prob is None and self.hmm_bear_prob is None:
            return None
        bull = float(self.hmm_bull_prob or 0.0)
        bear = float(self.hmm_bear_prob or 0.0)
        # Clamp to [0, 1] in case the upstream HMM emits a near-1 prob
        # that floating-point drifts above 1.0.
        bull = max(0.0, min(1.0, bull))
        bear = max(0.0, min(1.0, bear))
        neutral = max(0.0, 1.0 - bull - bear)
        total = bull + neutral + bear
        if total <= 0.0:
            return None
        return {
            0: bull / total,
            1: neutral / total,
            2: bear / total,
        }


def load_nightly_regime_state(data_dir: object = None) -> RegimeState | None:
    """Load the nightly ``RegimeState`` snapshot from ``data/regime/state.json``.

    Produced by ``scripts/regime_refresh.py`` (HMM + vol + hurst + macro/credit
    detectors). Returns a ``RegimeState`` rebuilt from the persisted fields, or
    ``None`` if the snapshot is missing/corrupt. Fail-soft: any error → ``None``;
    unknown keys (e.g. ``_updated_at``) are ignored. This is how the live
    executor reaches the nightly multi-dimensional regime
    (``RegimeExecutionTactics.adjust_from_state``).
    """
    import json
    import os
    from pathlib import Path

    base = (
        Path(str(data_dir))
        if data_dir is not None
        else Path(os.environ.get("SIBYL_DATA_DIR", "data"))
    )
    try:
        snapshot = json.loads((base / "regime" / "state.json").read_text())
    except Exception:  # noqa: BLE001 — missing/corrupt snapshot is normal
        return None
    if not isinstance(snapshot, dict):
        return None
    allowed = set(RegimeState.__dataclass_fields__)
    kwargs = {k: v for k, v in snapshot.items() if k in allowed}
    try:
        return RegimeState(**kwargs)
    except Exception:  # noqa: BLE001
        return None
