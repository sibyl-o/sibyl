"""Regime-conditional gross-exposure scaling for the Festina book.

The Festina allocator's ``gross`` (sum-of-weights, default 1.0) is regime-blind.
A risk-off regime — fat left tail, rising correlations — is exactly when a
long-only book should carry *less* gross. This module turns the (otherwise
unconsumed) equities regime signal into a gross multiplier so the book stands
down in stress and re-risks in calm.

It is **dark by default**: ``sensitivity = 0`` ⇒ multiplier ≡ 1.0 (no change),
so importing/wiring this is behaviour-neutral until the operator turns it on
(env ``SIBYL_FESTINA_REGIME_SENSITIVITY``) — and only after the backtest
(``scripts/backtest_regime_gross.py``) shows it actually helps. The lever is the
same *family* as the conviction-sizing γ that backtested to 0 under the binding
``min_conviction`` cap (#1024), so the prior is "prove it, don't assume it."

The multiplier is **signal-agnostic**: it takes a ``regime_probs`` mapping (the
shape produced by ``CausalRegimeAllocator.detect_regime`` and the Stan
``equities_sector_regime`` expert alike), so the production wiring can feed it
whichever regime posterior is live.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

# Regime-name keys treated as "risk-off" (their probability drives de-risking).
DEFAULT_RISK_OFF_KEYS = ("stress", "risk_off", "defensive", "contraction", "bear")
DEFAULT_FLOOR = 0.5  # never scale gross below half on the regime signal alone
ENV_SENSITIVITY = "SIBYL_FESTINA_REGIME_SENSITIVITY"


def regime_gross_multiplier(
    regime_probs: Mapping[str, float],
    *,
    sensitivity: float = 0.0,
    risk_off_keys: tuple[str, ...] = DEFAULT_RISK_OFF_KEYS,
    floor: float = DEFAULT_FLOOR,
) -> float:
    """Gross-exposure multiplier in ``[floor, 1.0]`` from a regime posterior.

    ``mult = clip(1 − sensitivity · P(risk-off), floor, 1)`` where ``P(risk-off)``
    sums the probabilities of the risk-off regime names present in
    ``regime_probs``. ``sensitivity = 0`` (default) ⇒ ``1.0`` exactly — the dark
    no-op. A larger sensitivity de-risks harder in stress; ``floor`` caps how far
    the regime signal alone can cut the book.
    """
    if sensitivity <= 0.0:
        return 1.0
    risk_off = sum(float(regime_probs.get(k, 0.0)) for k in risk_off_keys)
    risk_off = min(max(risk_off, 0.0), 1.0)
    mult = 1.0 - sensitivity * risk_off
    return min(max(mult, floor), 1.0)


def sensitivity_from_env() -> float:
    """Operator-set sensitivity from ``SIBYL_FESTINA_REGIME_SENSITIVITY`` (default
    0.0 = off). A malformed/negative value fails safe to 0.0 (dark)."""
    try:
        s = float(os.environ.get(ENV_SENSITIVITY, "0"))
    except ValueError:
        return 0.0
    return s if s > 0.0 else 0.0


def market_return_panel_from_dir(data_dir: str, *, n_assets: int = 40, as_of: str | None = None):
    """Aligned daily-return DataFrame (n longest-history names + equal-weight
    ``target`` column) from a directory of ``<TICKER>.parquet`` files, or ``None``.

    PIT (rows on/before ``as_of``) and tz-robust (parquet dates are UTC-aware).
    The ``target`` column is the equal-weight market proxy the regime classifier
    reads. Lazy pandas import keeps this module light when the lever is dark.
    """
    from pathlib import Path

    import pandas as pd

    series: dict[str, Any] = {}
    cutoff = pd.Timestamp(as_of, tz="UTC") if as_of is not None else None
    for p in sorted(Path(data_dir).glob("*.parquet")):
        try:
            df = pd.read_parquet(p, columns=["date", "close"])
        except (OSError, ValueError):
            continue
        dates = pd.to_datetime(df["date"], utc=True)
        if cutoff is not None:
            mask = dates.to_numpy() <= cutoff
            df, dates = df[mask], dates[mask]
        df = df.dropna()
        if len(df) < 252:
            continue
        s = pd.Series(df["close"].to_numpy(), index=dates.to_numpy()).sort_index()
        series[p.stem] = s.pct_change().dropna()
    if len(series) < 5:
        return None
    chosen = sorted(series, key=lambda k: len(series[k]), reverse=True)[:n_assets]
    mat = pd.DataFrame({k: series[k] for k in chosen}).dropna()
    if mat.empty:
        return None
    mat["target"] = mat.mean(axis=1)
    return mat


def compute_regime_probs(
    returns_df: Any,
    *,
    train_window: int = 252,
    recent_window: int = 20,
) -> dict[str, float]:
    """Current regime posterior from a return panel via ``CausalRegimeAllocator``.

    ``returns_df`` is a DataFrame whose columns are asset returns with the LAST
    column the target (market proxy). Fits on the trailing ``train_window`` and
    classifies the trailing ``recent_window`` of the target. Returns ``{}`` on
    any insufficiency/error (the caller then leaves gross unscaled). Imported
    lazily so the lever module stays import-light when dark.
    """
    try:
        from sibyl.domains.equities.causal_regime_portfolio import CausalRegimeAllocator

        n = len(returns_df)
        if n < train_window:
            return {}
        allocator = CausalRegimeAllocator()
        allocator.fit(returns_df.iloc[n - train_window :])
        recent = returns_df.iloc[:, -1].to_numpy()[-recent_window:]
        _, probs = allocator.detect_regime(recent)
        return probs
    except Exception:  # noqa: BLE001 — regime is advisory; never break allocation
        return {}
