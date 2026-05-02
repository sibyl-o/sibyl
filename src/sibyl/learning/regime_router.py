"""Pure model-path resolver for regime-conditional model routing (P3D).

Takes a :class:`RegimeState` plus a base model directory and returns
the regime-suffixed subdirectory (e.g. ``models/equities_v7/regime_
bull_low_vol/``) when one exists. Falls back to the base directory
otherwise — so the moment training drops a regime variant in the
right path, routing flips on with no code change.

Why a separate module:
    Keeping this pure (no training, no model loading, no I/O beyond
    a path-exists check) makes it trivially testable and lets every
    consuming domain reuse the same regime-label convention. Per
    ADR-002 / Phase 3D, the goal is a uniform routing wire that
    activates when artifacts arrive, not a wholesale model-loading
    rewrite.

Regime labels are intentionally coarse (4 buckets: bull_low_vol,
bull_high_vol, bear_low_vol, bear_high_vol) — fine-grained
partitions explode sample-size requirements per regime model. If
the state lacks both ``hmm_regime`` AND ``vol_regime``, the router
returns ``"unconditional"`` so callers can opt into a single
fallback artifact.

Usage::

    from sibyl.learning.regime_router import resolve_model_dir

    # In domain model.predict():
    model_dir = resolve_model_dir(Path("models/equities_v7"), state)
    # → models/equities_v7/regime_bull_low_vol/  (if exists)
    # → models/equities_v7/  (otherwise — graceful fallback)
"""

from __future__ import annotations

from pathlib import Path

from sibyl.learning.regime_state import RegimeState


def regime_label(state: RegimeState) -> str:
    """Map a :class:`RegimeState` to a coarse 4-bucket regime label.

    Returns one of: ``bull_low_vol``, ``bull_high_vol``,
    ``bear_low_vol``, ``bear_high_vol``, ``neutral``,
    ``unconditional``.

    The first 4 are the routable regimes. ``neutral`` is for cases
    where direction is non-bull non-bear (HMM regime 1). ``unconditional``
    is the only label returned when both ``hmm_regime`` and ``vol_regime``
    are missing — signalling "no regime data, use the base model".

    Args:
        state: Aggregated regime state from upstream detectors.

    Returns:
        A regime label string; never raises.
    """
    if state.hmm_regime is None and state.vol_regime is None:
        return "unconditional"

    # Direction component
    if state.hmm_regime == 0:
        direction = "bull"
    elif state.hmm_regime == 2:
        direction = "bear"
    else:
        # hmm_regime == 1 (neutral) or unknown but vol_regime present
        return "neutral"

    # Vol component (collapse {medium, high} → high to keep buckets at 4)
    if state.vol_regime is None or state.vol_regime == 0:
        vol = "low_vol"
    else:
        vol = "high_vol"

    return f"{direction}_{vol}"


def resolve_model_dir(
    base_dir: Path | str,
    state: RegimeState,
    *,
    subdir_prefix: str = "regime_",
) -> Path:
    """Return the regime-conditional model dir if it exists, else the base.

    Args:
        base_dir: Canonical model directory (e.g. ``models/equities_v7``).
        state: Current regime state.
        subdir_prefix: Subdir naming convention. Default ``"regime_"``,
            so the layout is ``<base_dir>/regime_<label>/``.

    Returns:
        Path to the regime variant if present + the regime label is
        not ``"unconditional"``; otherwise ``base_dir`` itself.
    """
    base = Path(base_dir)
    label = regime_label(state)
    if label == "unconditional":
        return base
    candidate = base / f"{subdir_prefix}{label}"
    if candidate.is_dir():
        return candidate
    return base


def available_regime_variants(
    base_dir: Path | str,
    *,
    subdir_prefix: str = "regime_",
) -> list[str]:
    """Diagnostic: list regime labels with trained variants under base_dir.

    Useful for the dashboard ("3 of 4 regime variants trained") and
    for the operator to confirm which regimes have artifacts.

    Returns labels (without the prefix) sorted alphabetically.
    """
    base = Path(base_dir)
    if not base.is_dir():
        return []
    out: list[str] = []
    for child in base.iterdir():
        if not child.is_dir():
            continue
        if child.name.startswith(subdir_prefix):
            out.append(child.name[len(subdir_prefix) :])
    return sorted(out)
