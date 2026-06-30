"""Macro-regime exposure multiplier for futures TSMOM (ADR-003 / ADR-015).

The expert panel was emphatic about the contamination line: a price-following
trend strategy must keep its DIRECTION price-derived — coupling direction to a
macro view destroys its statistical identity and its P&L attribution. But
modulating *risk* (gross exposure) with the macro/vol regime is principled
risk management, not alpha. So this overlay is a SCALAR ∈ (0,1] applied to the
TSMOM vol-target — it can only scale exposure DOWN in stressed regimes, never
flip or steer the trade.

The thresholds are a small, discrete, hand-set ladder (NOT a fitted surface) so
there is no optimization surface to overfit. Missing inputs fail OPEN (factor =
1.0): a dead macro feed must not silently de-risk the book.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RegimeMultiplierParams:
    """Discrete de-risk ladder. Tunable, but deliberately coarse."""

    # VIX buckets → exposure scalar.
    vix_elevated: float = 20.0  # ≥ this → trim
    vix_high: float = 28.0  # ≥ this → trim hard
    vix_elevated_scalar: float = 0.70
    vix_high_scalar: float = 0.40
    # Yield-curve (10y−2y) inversion → recession-risk trim.
    curve_inverted_scalar: float = 0.75
    floor: float = 0.25  # never scale below this (keep the strategy alive)


def macro_regime_multiplier(
    vix: float | None,
    curve_slope_bps: float | None,
    params: RegimeMultiplierParams | None = None,
) -> float:
    """Pure: regime → exposure scalar ∈ [floor, 1.0]. Risk-OFF only (≤ 1.0).

    ``vix`` is the VIX level (e.g. 18.5). ``curve_slope_bps`` is the 10y−2y
    spread in basis points (negative = inverted). Either ``None`` → that factor
    contributes 1.0 (fail-open). The two factors multiply, floored at
    ``params.floor``.
    """
    p = params or RegimeMultiplierParams()

    vix_scalar = 1.0
    if vix is not None:
        if vix >= p.vix_high:
            vix_scalar = p.vix_high_scalar
        elif vix >= p.vix_elevated:
            vix_scalar = p.vix_elevated_scalar

    curve_scalar = 1.0
    if curve_slope_bps is not None and curve_slope_bps < 0.0:
        curve_scalar = p.curve_inverted_scalar

    return max(p.floor, min(1.0, vix_scalar * curve_scalar))


def load_macro_regime(provider: object, as_of: object) -> tuple[float | None, float | None]:
    """Impure: pull (VIX, 10y−2y slope in bps) from the MacroDataProvider.

    Fail-soft: any read error yields (None, None) → the multiplier is 1.0 (base
    behaviour), never a surprise de-risk. ``provider`` exposes
    ``latest_value(macro_df, series, as_of)``; the macro frame is loaded via
    ``provider.load()['macro']`` (mirrors the existing futures callers).
    """
    try:
        macro = provider.load()["macro"]  # type: ignore[attr-defined]
    except Exception:
        return (None, None)

    def _val(series: str) -> float | None:
        try:
            v = provider.latest_value(macro, series, as_of)  # type: ignore[attr-defined]
        except Exception:
            return None
        return float(v) if v is not None else None

    vix = _val("VIXCLS")
    dgs10 = _val("DGS10")
    dgs2 = _val("DGS2")
    curve_bps = None
    if dgs10 is not None and dgs2 is not None:
        curve_bps = (dgs10 - dgs2) * 100.0  # percent → basis points
    return (vix, curve_bps)
