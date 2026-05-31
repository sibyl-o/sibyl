"""Map a feature-drift signal to a Kelly de-leverage factor (roadmap B2).

A drifting feature distribution is *estimation uncertainty*: the model's edge
estimate, fit at train time, is less trustworthy now. ``drift_scale_from_psi``
turns a PSI drift result into a ``>= 1.0`` inflation factor that downstream Kelly
sizing (:mod:`sibyl.trading.directional`) uses to shrink the bet — it divides the
Baker-McHale effective sample size by ``drift_scale**2`` (more drift → fewer
trustworthy observations → heavier shrinkage → smaller size).

The mapping is continuous over the monitor's own PSI bands: ``<= 0.10`` ("stable")
→ ``floor`` (no de-lever), ``>= 0.25`` ("significant") → ``cap``, linear between.
Fail-soft: a ``None`` / cold / malformed result returns ``floor`` (1.0), so a
missing or warming-up drift monitor never changes sizing.
"""

from __future__ import annotations

import math
from typing import Any

# Match FeaturePSIMonitor's classification bands (psi_monitor._PSI_STABLE /
# _PSI_SIGNIFICANT): < 0.10 stable, >= 0.25 significant.
_STABLE_PSI = 0.10
_SIGNIFICANT_PSI = 0.25


def drift_scale_from_psi(result: Any, *, floor: float = 1.0, cap: float = 2.0) -> float:
    """Continuous map of a PSI drift result's max feature PSI → ``[floor, cap]``.

    Parameters
    ----------
    result:
        A :class:`sibyl.monitoring.psi_monitor.PSIDriftResult` (or anything with a
        ``top_drifting(n)`` method returning objects with a ``psi`` attribute), or
        ``None``.
    floor:
        The no-drift value (must be ``>= 1.0`` — the de-lever is widen-only).
    cap:
        The maximum inflation, reached at PSI ``>= 0.25``.

    Returns
    -------
    A factor in ``[floor, cap]``; ``floor`` whenever the signal is absent, cold,
    or malformed (fail-soft).
    """
    if result is None:
        return floor
    try:
        top = result.top_drifting(1)
        max_psi = float(top[0].psi) if top else 0.0
    except Exception:
        return floor
    if not math.isfinite(max_psi) or max_psi <= _STABLE_PSI:
        return floor
    frac = min((max_psi - _STABLE_PSI) / (_SIGNIFICANT_PSI - _STABLE_PSI), 1.0)
    return floor + (cap - floor) * frac
