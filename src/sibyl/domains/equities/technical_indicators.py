"""Pure numeric technical indicators used by equities feature extraction.

Extracted from equities/extractor.py as part of the 2026-04-16 refactor that
split the 3806-LOC mega-file. These functions are stateless and reusable:
no `self`, no domain state, only numpy arrays in and scalars/tuples out.

All functions return None when the input series is too short for the
requested period. Callers should treat None as a NaN-equivalent and either
impute or skip the feature.

Conventions:
- Input arrays are numpy 1-D. Shorter arrays → None.
- All periods are integer lookback (trading days).
- Wilder's smoothing for RSI/ATR (1978 standard).
- SMA seeding for EMA/RSI/ATR first-period (matches pandas/TA-Lib).
- NaN constant for missing values in EMA padding.
"""

from __future__ import annotations

import numpy as np

NAN = float("nan")


def sma(arr: np.ndarray, period: int) -> float | None:
    """Simple moving average of the last *period* values."""
    if len(arr) < period:
        return None
    return float(np.nanmean(arr[-period:]))


def ema(arr: np.ndarray, period: int) -> np.ndarray | None:
    """Exponential moving average (full array).

    Uses the standard multiplier ``2 / (period + 1)`` and initialises with
    the SMA of the first *period* values. Elements ``[:period-1]`` are set
    to NaN because fewer than *period* observations are available.
    """
    if len(arr) < period:
        return None
    alpha = 2.0 / (period + 1)
    out = np.empty_like(arr, dtype=float)
    out[:period] = NAN
    out[period - 1] = np.nanmean(arr[:period])
    for i in range(period, len(arr)):
        out[i] = alpha * arr[i] + (1 - alpha) * out[i - 1]
    return out


def rsi(close: np.ndarray, period: int) -> float | None:
    """Relative Strength Index (Wilder's 1978 smoothing).

    Returns 100.0 if there are no losses in the period (pure uptrend).
    """
    if len(close) < period + 1:
        return None
    deltas = np.diff(close)
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)

    avg_gain = np.mean(gains[:period])
    avg_loss = np.mean(losses[:period])

    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return float(100.0 - 100.0 / (1.0 + rs))


def macd(
    close: np.ndarray,
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> tuple[float | None, float | None]:
    """MACD line and signal line (latest values)."""
    if len(close) < slow:
        return None, None
    ema_fast = ema(close, fast)
    ema_slow = ema(close, slow)
    if ema_fast is None or ema_slow is None:
        return None, None

    macd_line = ema_fast - ema_slow
    valid_start = slow - 1
    if len(macd_line) - valid_start < signal:
        return float(macd_line[-1]), None

    macd_valid = macd_line[valid_start:]
    signal_ema = ema(macd_valid, signal)
    if signal_ema is None:
        return float(macd_line[-1]), None

    return float(macd_line[-1]), float(signal_ema[-1])


def bollinger(
    close: np.ndarray, period: int, num_std: float
) -> tuple[float, float, float] | None:
    """Bollinger Bands: (upper, middle, lower).
    Uses ddof=0 (population std, standard Bollinger convention)."""
    if len(close) < period:
        return None
    window = close[-period:]
    middle = float(np.nanmean(window))
    std = float(np.nanstd(window, ddof=0))
    return (middle + num_std * std, middle, middle - num_std * std)


def atr(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    period: int,
) -> float | None:
    """Average True Range (Wilder's smoothing)."""
    n = len(close)
    if n < period + 1:
        return None

    tr = np.empty(n - 1)
    for i in range(1, n):
        tr[i - 1] = max(
            high[i] - low[i],
            abs(high[i] - close[i - 1]),
            abs(low[i] - close[i - 1]),
        )

    if len(tr) < period:
        return None

    out = np.mean(tr[:period])
    for i in range(period, len(tr)):
        out = (out * (period - 1) + tr[i]) / period

    return float(out)


def consecutive_direction(close: np.ndarray) -> int:
    """Count consecutive up or down days at the end of the series.
    Positive for up-streak, negative for down-streak."""
    if len(close) < 2:
        return 0
    count = 0
    for i in range(len(close) - 1, 0, -1):
        diff = close[i] - close[i - 1]
        if diff > 0:
            if count >= 0:
                count += 1
            else:
                break
        elif diff < 0:
            if count <= 0:
                count -= 1
            else:
                break
        else:
            break
    return count


def obv_slope(close: np.ndarray, volume: np.ndarray, period: int) -> float | None:
    """On-Balance Volume slope over *period* days (normalised to [-1,1]).

    Cross-sectional comparisons are valid only within the same lookback.
    """
    n = len(close)
    if n < period + 1:
        return None

    obv = np.zeros(period + 1)
    start = n - period - 1
    for i in range(1, period + 1):
        idx = start + i
        if close[idx] > close[idx - 1]:
            obv[i] = obv[i - 1] + volume[idx]
        elif close[idx] < close[idx - 1]:
            obv[i] = obv[i - 1] - volume[idx]
        else:
            obv[i] = obv[i - 1]

    x = np.arange(len(obv), dtype=float)
    obv_range = np.nanmax(np.abs(obv))
    if obv_range == 0:
        return 0.0

    obv_norm = obv / obv_range
    x_mean = np.mean(x)
    y_mean = np.mean(obv_norm)
    cov_xy = np.mean((x - x_mean) * (obv_norm - y_mean))
    var_x = np.var(x)
    if var_x == 0:
        return 0.0
    return float(cov_xy / var_x)


def williams_r(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    period: int,
) -> float | None:
    """Williams %R: -100 to 0.  Returns None on a flat series (no range)."""
    if len(close) < period:
        return None
    highest = np.nanmax(high[-period:])
    lowest = np.nanmin(low[-period:])
    rng = highest - lowest
    if rng == 0:
        return None
    return float(-100.0 * (highest - close[-1]) / rng)


def stochastic(
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    k_period: int,
    d_period: int,
) -> tuple[float, float] | None:
    """Stochastic oscillator (%K, %D) in [0, 100]."""
    n = len(close)
    if n < k_period or n < k_period + d_period - 1:
        return None

    k_values = []
    for i in range(d_period):
        idx = n - d_period + i
        start = idx - k_period + 1
        if start < 0:
            return None
        highest = np.nanmax(high[start : idx + 1])
        lowest = np.nanmin(low[start : idx + 1])
        rng = highest - lowest
        if rng == 0:
            k_values.append(50.0)
        else:
            k_values.append(100.0 * (close[idx] - lowest) / rng)

    pct_k = k_values[-1]
    pct_d = float(np.mean(k_values))
    return (pct_k, pct_d)
