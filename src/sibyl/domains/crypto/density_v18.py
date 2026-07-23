"""v18 crypto density: vol-scaled Student-t survival, a fail-safe swap for the
production lognormal_p_above. Heavy (nu~3) tails better-calibrate the near-money
KXBTCD ladder (Phase-A: -35%/-50% calibration error vs lognormal). Reuses the
validated studentt.p_above; feeds band_probabilities exactly like lognormal_p_above."""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sibyl.domains.crypto.event_ladder import lognormal_p_above


def studentt_p_above(
    spot: float,
    vol: float,
    tte_years: float,
    *,
    c: float,
    nu: float,
    loc: float = 0.0,
    rate: float = 0.0,  # unused: the Student-t drift is the fitted `loc`, not a risk-free
    # rate; kept only for signature parity with lognormal_p_above so density_source_for
    # can pass `rate` uniformly to whichever density it selects.
) -> Callable[[float], float]:
    # Lazy import (panel-review fix): studentt.py pulls in scipy.optimize/scipy.stats.
    # density_source_for falls back to lognormal_p_above (this module's only other
    # dependency) whenever v18 is inactive, so a module-level import here would make
    # scipy an import-time dependency of CryptoPredictionModel even with the flag OFF
    # — a behavior change the "flag off = byte-identical" safety property must not
    # allow. Only paid when a density is actually constructed (flag on + asset present).
    from sibyl.domains.crypto.models.distributional.studentt import p_above as _studentt_p_above

    # r = log(S_T/spot) ~ loc + c*sigma_h*T(nu), sigma_h = vol*sqrt(tte). p_above(K) =
    # P(r > log(K/spot)) = studentt.p_above(loc, c, nu, sigma_hat=sigma_h, log_moneyness).
    sigma_h = vol * math.sqrt(tte_years) if (vol > 0 and tte_years > 0) else 0.0

    def _p(strike: float) -> float:
        if strike <= 0 or spot <= 0 or sigma_h <= 0:
            return 0.5
        return _studentt_p_above(loc, c, nu, sigma_h, math.log(strike / spot))

    return _p


@dataclass(frozen=True)
class V18Density:
    loc: float
    c: float
    nu: float


def load_v18_density(model_dir: str | Path) -> dict[str, V18Density] | None:
    p = Path(model_dir) / "params.json"
    if not p.exists():
        return None
    raw = json.loads(p.read_text(encoding="utf-8"))
    return {a: V18Density(**d) for a, d in raw.get("assets", {}).items()}


def density_source_for(
    asset: str,
    *,
    spot: float,
    vol: float,
    tte: float,
    v18: dict[str, V18Density] | None,
    rate: float = 0.0,
) -> Callable[[float], float]:
    d = v18.get(asset) if v18 else None
    if d is None:
        return lognormal_p_above(spot, vol, tte, rate)
    return studentt_p_above(spot, vol, tte, c=d.c, nu=d.nu, loc=d.loc, rate=rate)
