"""Per-underlying Heston seed calibration from the live SVI term structure.

The static presets in ``scripts/train_deep_hedger.py`` train every policy under
a fixed vol regime. That risks a train/serve mismatch: a BTC policy trained at
``v0=0.36`` hedges poorly when realized vol is half that. This module seeds the
Heston parameters from production observables before training:

* ``v0``    — instantaneous variance — from a realized-vol estimate (the level).
* ``theta`` — long-run variance — from the ATM term-structure slope in the
  OCaml ``vol_term.json`` (``front_iv - back_iv``). Positive term structure
  (front < back, i.e. ``front_minus_back_iv < 0``) ⇒ ``theta > v0``.
* ``kappa``, ``sigma``, ``rho`` — kept as per-underlying priors (the preset
  values); ``sigma``/``rho`` could later be refined from SVI wing slopes.

Every output is clamped to sane bounds. When the term-structure feed is missing,
stale, or lacks the underlying's ticker — and when no realized-vol estimate is
supplied — the calibrator returns the preset unchanged with ``calibrated=False``,
so callers degrade cleanly to the static-preset behavior.

The ``vol_term.json`` payload is written by
``ocaml/lib/trading/festina_writer.ml``::

    {"as_of": "...Z", "source": "vol_term",
     "scores": {"AAPL": {"front_minus_back_iv": 0.012}, ...}}
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sibyl.constants import IPC_BASE_DIR

logger = logging.getLogger(__name__)

# Maps a trainer "underlying" to the ticker key used in vol_term.json. The OCaml
# festina writer calibrates equity surfaces, so SPX/SPY/ES all read SPY; crypto
# tickers are typically absent (→ fallback) until a crypto surface writer lands.
_UNDERLYING_TICKER: dict[str, str] = {
    "SPX": "SPY",
    "SPY": "SPY",
    "ES": "SPY",
    "BTC": "BTC",
    "ETH": "ETH",
}

# Variance clamps (annualized). 0.0009 ≈ 3% vol; 4.0 ≈ 200% vol.
_MIN_VAR = 0.0009
_MAX_VAR = 4.0
# Default staleness budget for the term-structure feed (daily-cadence writer).
DEFAULT_MAX_AGE_S = 36 * 3600.0


@dataclass(frozen=True)
class HestonSeed:
    """A Heston parameter set ready to feed ``DeepHedgeTrainer.train``."""

    v0: float
    kappa: float
    theta: float
    sigma: float
    rho: float
    calibrated: bool
    source: str  # token: realized_and_term | term_only | realized_only | preset_fallback
    detail: dict[str, Any] = field(default_factory=dict)

    def as_train_kwargs(self) -> dict[str, float]:
        """Subset matching ``DeepHedgeTrainer.train`` Heston keyword args."""
        return {
            "v0": self.v0,
            "kappa": self.kappa,
            "theta": self.theta,
            "sigma": self.sigma,
            "rho": self.rho,
        }


def _clamp_var(x: float) -> float:
    return min(max(x, _MIN_VAR), _MAX_VAR)


def _read_vol_term(ipc_dir: Path, *, max_age_s: float) -> dict[str, Any] | None:
    """Load and freshness-check ``vol_term.json``. Returns the parsed dict or None.

    The festina writer writes to ``data/festina/vol_term.json``; older / IPC
    deployments write under ``${IPC_BASE_DIR}``. We probe both.
    """
    candidates = [
        ipc_dir / "vol_term.json",
        Path("data") / "festina" / "vol_term.json",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            blob = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("vol_term read failed at %s: %s", path, exc)
            continue
        if not isinstance(blob, dict):
            continue
        age_s = _age_seconds(path, blob)
        if age_s is not None and age_s > max_age_s:
            logger.info(
                "vol_term stale at %s (age=%.0fs > %.0fs) — ignoring",
                path,
                age_s,
                max_age_s,
            )
            continue
        return blob
    return None


def _age_seconds(path: Path, blob: dict[str, Any]) -> float | None:
    """Best-effort age of the payload, preferring the embedded ``as_of`` stamp."""
    as_of = blob.get("as_of") if isinstance(blob, dict) else None
    if isinstance(as_of, str):
        try:
            # festina_writer emits ISO-8601 basic with trailing Z.
            stamp = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
            from datetime import UTC

            return (datetime.now(UTC) - stamp).total_seconds()
        except ValueError:
            pass
    try:
        import time

        return time.time() - path.stat().st_mtime
    except OSError:
        return None


def calibrate_heston_seed(
    underlying: str,
    *,
    preset: dict[str, float],
    realized_vol: float | None = None,
    ipc_dir: Path | str = IPC_BASE_DIR,
    max_age_s: float = DEFAULT_MAX_AGE_S,
) -> HestonSeed:
    """Derive a :class:`HestonSeed` for ``underlying`` from live observables.

    Args:
        underlying: Trainer underlying key (e.g. ``"BTC"``, ``"SPY"``, ``"ES"``).
        preset: The static Heston preset (from
            ``scripts/train_deep_hedger.py:_UNDERLYING_PRESETS``); supplies the
            ``kappa``/``sigma``/``rho`` priors and the fallback values.
        realized_vol: Annualized realized vol (e.g. 0.45 = 45%). When provided it
            sets ``v0`` (the level). When ``None``, ``v0`` falls back to the
            preset and only the term-structure slope can shift ``theta``.
        ipc_dir: Where to look for ``vol_term.json``.
        max_age_s: Staleness budget for the term-structure feed.

    Returns:
        A clamped :class:`HestonSeed`. ``calibrated`` is False (and ``source`` is
        ``preset_fallback``) when nothing could be derived from live data.
    """
    v0_preset = float(preset["v0"])
    kappa = float(preset["kappa"])
    sigma = float(preset["sigma"])
    rho = float(preset["rho"])

    # Level: realized vol → instantaneous variance, else preset.
    if realized_vol is not None and realized_vol > 0:
        v0 = _clamp_var(realized_vol * realized_vol)
        have_level = True
    else:
        v0 = _clamp_var(v0_preset)
        have_level = False

    # Slope: ATM term structure → long-run variance theta.
    front_minus_back = _front_minus_back_iv(underlying, ipc_dir, max_age_s)

    theta = _clamp_var(float(preset["theta"]))
    have_slope = False
    if front_minus_back is not None:
        # back_iv = front_iv - (front_iv - back_iv). Use sqrt(v0) as the front
        # ATM-IV proxy so theta tracks the *current* level shifted by the slope.
        front_iv = math.sqrt(v0)
        back_iv = max(front_iv - front_minus_back, math.sqrt(_MIN_VAR))
        theta = _clamp_var(back_iv * back_iv)
        have_slope = True

    if have_level and have_slope:
        source = "realized_and_term"
        calibrated = True
    elif have_slope:
        source = "term_only"
        calibrated = True
    elif have_level:
        source = "realized_only"
        calibrated = True
    else:
        source = "preset_fallback"
        calibrated = False

    detail: dict[str, Any] = {
        "underlying": underlying,
        "realized_vol": realized_vol,
        "front_minus_back_iv": front_minus_back,
        "v0_preset": v0_preset,
    }
    return HestonSeed(
        v0=v0,
        kappa=kappa,
        theta=theta,
        sigma=sigma,
        rho=rho,
        calibrated=calibrated,
        source=source,
        detail=detail,
    )


def _front_minus_back_iv(
    underlying: str,
    ipc_dir: Path | str,
    max_age_s: float,
) -> float | None:
    """Pull ``front_minus_back_iv`` for the underlying's ticker from vol_term.json."""
    ticker = _UNDERLYING_TICKER.get(underlying.upper())
    if ticker is None:
        return None
    blob = _read_vol_term(Path(ipc_dir), max_age_s=max_age_s)
    if not isinstance(blob, dict):
        return None
    scores = blob.get("scores")
    if not isinstance(scores, dict):
        return None
    entry = scores.get(ticker)
    if not isinstance(entry, dict):
        return None
    val = entry.get("front_minus_back_iv")
    if not isinstance(val, (int, float)):
        return None
    return float(val)


__all__ = [
    "DEFAULT_MAX_AGE_S",
    "HestonSeed",
    "calibrate_heston_seed",
]
