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


def drift_scale_for(monitor: Any, features: Any, *, floor: float = 1.0, cap: float = 2.0) -> float:
    """Fail-soft ``drift_scale`` for a model's ``predict_full`` emit (roadmap B2).

    Feeds this prediction's ``features`` (a ``{name: value}`` mapping) into the
    model's :class:`~sibyl.monitoring.psi_monitor.FeaturePSIMonitor` and maps the
    result through :func:`drift_scale_from_psi`. This is the shared one-liner the
    NFL/NHL/MLB/equities ``predict_full`` methods call (crypto predates it and
    keeps its inline version).

    Fail-soft to ``floor`` (1.0, an exact Kelly no-op) whenever ``monitor`` is
    ``None`` (no ``psi_reference.npz`` shipped yet), the features are empty, or
    anything raises — so the rollout is byte-identically inert until a domain's
    trainer writes a reference. Non-numeric / ``None`` feature values are dropped
    before the PSI check.
    """
    if monitor is None or not features:
        return floor
    try:
        clean = {
            k: float(v)
            for k, v in features.items()
            if isinstance(v, (int, float)) and not isinstance(v, bool)
        }
        if not clean:
            return floor
        return drift_scale_from_psi(monitor.check(clean), floor=floor, cap=cap)
    except Exception:
        return floor
