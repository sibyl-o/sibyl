"""Cross-domain Bayesian prior sharing.

Today: 5 Stan models (economics regime-switching, equities sector regime,
MLB hierarchical, plus crypto and NFL Bayesian experts). Each domain's
posterior stays inside that domain. When the economics model's posterior
shifts to ``hawkish``, the equities sector-regime prior should
**down-weight rate-sensitive sectors** before the equities model sees
any new data. Today it doesn't.

This module is the bridge. It defines a registry of
:class:`PriorBridge` records — declarative mappings from a source
domain's posterior field to a target domain's prior field, with a named
transform — and a read-side API that looks up the latest bridged value
from the source artifact, applies the transform, and returns it.

Wired as **read-only by default**. Each bridge has an ``enabled`` flag
(default False) — the target domain reads the bridged prior only when
the operator flips ``enabled = true`` in
``configs/cross_domain_priors.toml`` after a 4-week soak per bridge.
"""

from __future__ import annotations

import json
import logging
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------- transforms


# Named transforms — string key in config → function. Keeps the TOML safe
# (no eval) and the transform space discoverable. Add by appending to this
# dict, not by writing arbitrary expressions in TOML.
NAMED_TRANSFORMS: dict[str, Callable[[float], float]] = {
    "identity": lambda x: x,
    "negate": lambda x: -x,
    "negate_half": lambda x: -0.5 * x,
    "half": lambda x: 0.5 * x,
    "third": lambda x: x / 3.0,
    "tenth": lambda x: x / 10.0,
    "clip_0_1": lambda x: max(0.0, min(1.0, x)),
    "clip_neg1_1": lambda x: max(-1.0, min(1.0, x)),
    # Signed-square (preserves sign, amplifies magnitude): useful when a
    # source field is centered at 0 and the target wants the amplified
    # version (e.g. small posterior shift → small but non-trivial prior
    # update on a different scale).
    "signed_square": lambda x: x * abs(x),
}


# ---------------------------------------------------------------- types


@dataclass(frozen=True)
class PriorBridge:
    """One declarative source→target prior mapping."""

    source_domain: str
    """Domain that *produces* the posterior. E.g. ``economics``."""

    source_artifact: str
    """Path (relative to repo root) of the source posterior JSON."""

    source_field: str
    """Dotted key into the source artifact's JSON dict."""

    target_domain: str
    """Domain that *consumes* the prior. E.g. ``equities``."""

    target_field: str
    """Name of the prior field in the target's space."""

    transform: str = "identity"
    """Named transform from :data:`NAMED_TRANSFORMS`."""

    enabled: bool = False
    """Off by default. Set ``enabled=true`` per-bridge after 4-week soak."""

    description: str = ""
    """One-line human explanation for the ops dashboard / verify CLI."""


@dataclass
class BridgeRegistry:
    """Mutable in-process registry of bridges. Populated from TOML at startup."""

    bridges: list[PriorBridge] = field(default_factory=list)

    def register(self, bridge: PriorBridge) -> None:
        # Reject duplicate (target_domain, target_field) — the target side
        # is the consumer of a single prior value; double-registration would
        # silently pick the last one.
        for existing in self.bridges:
            if (
                existing.target_domain == bridge.target_domain
                and existing.target_field == bridge.target_field
            ):
                raise ValueError(
                    f"duplicate bridge for {bridge.target_domain}.{bridge.target_field}; "
                    f"already registered from {existing.source_domain}.{existing.source_field}"
                )
        self.bridges.append(bridge)

    def find(self, target_domain: str, target_field: str) -> PriorBridge | None:
        for b in self.bridges:
            if b.target_domain == target_domain and b.target_field == target_field:
                return b
        return None

    def by_target_domain(self, target_domain: str) -> list[PriorBridge]:
        return [b for b in self.bridges if b.target_domain == target_domain]


# Module-level default registry. Tests construct their own when they need
# isolation; production code uses ``default_registry()`` which loads from
# ``configs/cross_domain_priors.toml`` on first access.
_default_registry: BridgeRegistry | None = None


# ---------------------------------------------------------------- loader


def load_bridges_from_toml(path: Path | str) -> BridgeRegistry:
    """Load a registry from a TOML file.

    File format::

        [[bridge]]
        source_domain = "economics"
        source_artifact = "models/economics_bayesian_v3/posterior.json"
        source_field = "regime_posterior_hawkish_prob"
        target_domain = "equities"
        target_field = "sector_regime_rate_sensitive_loading"
        transform = "negate_half"
        enabled = false
        description = "FOMC hawkish posterior down-weights rate-sensitive sectors"

    Returns an empty registry if the file is absent — keeps the loader
    fail-soft so a missing config doesn't break the trader.
    """
    p = Path(path)
    if not p.exists():
        logger.info("cross_domain_priors: %s absent, returning empty registry", p)
        return BridgeRegistry()

    with p.open("rb") as f:
        data = tomllib.load(f)

    raw_bridges = data.get("bridge", [])
    if not isinstance(raw_bridges, list):
        raise ValueError(
            f"{p}: 'bridge' must be a list of tables, got {type(raw_bridges).__name__}"
        )

    registry = BridgeRegistry()
    for i, raw in enumerate(raw_bridges):
        try:
            bridge = PriorBridge(
                source_domain=str(raw["source_domain"]),
                source_artifact=str(raw["source_artifact"]),
                source_field=str(raw["source_field"]),
                target_domain=str(raw["target_domain"]),
                target_field=str(raw["target_field"]),
                transform=str(raw.get("transform", "identity")),
                enabled=bool(raw.get("enabled", False)),
                description=str(raw.get("description", "")),
            )
        except KeyError as e:
            raise ValueError(f"{p}: bridge #{i} missing required key {e}") from None
        if bridge.transform not in NAMED_TRANSFORMS:
            raise ValueError(
                f"{p}: bridge #{i} unknown transform {bridge.transform!r}; "
                f"choose from {sorted(NAMED_TRANSFORMS)}"
            )
        registry.register(bridge)
    return registry


def default_registry(
    *,
    config_path: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> BridgeRegistry:
    """Lazy-load the module-level registry from the canonical TOML path."""
    global _default_registry
    if _default_registry is None:
        if config_path is None:
            root = Path(repo_root) if repo_root else _repo_root()
            config_path = root / "configs" / "cross_domain_priors.toml"
        _default_registry = load_bridges_from_toml(config_path)
    return _default_registry


def _reset_default_registry() -> None:
    """Test-only: clear the module-level cache."""
    global _default_registry
    _default_registry = None


# ---------------------------------------------------------------- read side


def read_bridged_prior(
    target_domain: str,
    target_field: str,
    *,
    registry: BridgeRegistry | None = None,
    repo_root: Path | str | None = None,
) -> float | None:
    """Read the latest bridged prior value for ``(target_domain, target_field)``.

    Returns ``None`` when:
      - no bridge registered for that target
      - the bridge is disabled
      - the source artifact is missing or unparseable
      - the source field is absent from the artifact
      - the transform raises (defensive — should not happen with named transforms)
    """
    reg = registry or default_registry(repo_root=repo_root)
    bridge = reg.find(target_domain, target_field)
    if bridge is None or not bridge.enabled:
        return None

    root = Path(repo_root) if repo_root else _repo_root()
    artifact_path = root / bridge.source_artifact
    raw = _read_json(artifact_path)
    if raw is None:
        logger.debug(
            "cross_domain_priors: source artifact unavailable: %s -> %s.%s",
            artifact_path,
            bridge.target_domain,
            bridge.target_field,
        )
        return None

    raw_value = _dotted_get(raw, bridge.source_field)
    if raw_value is None:
        logger.debug(
            "cross_domain_priors: source field absent: %s in %s",
            bridge.source_field,
            artifact_path,
        )
        return None

    try:
        x = float(raw_value)
    except (TypeError, ValueError):
        logger.warning(
            "cross_domain_priors: non-numeric source value %r for %s.%s",
            raw_value,
            bridge.source_domain,
            bridge.source_field,
        )
        return None

    transform = NAMED_TRANSFORMS[bridge.transform]
    try:
        return float(transform(x))
    except Exception:  # noqa: BLE001 — fail-soft, never break the consumer
        logger.exception(
            "cross_domain_priors: transform %s failed on %s.%s",
            bridge.transform,
            bridge.source_domain,
            bridge.source_field,
        )
        return None


def all_bridged_priors(
    target_domain: str,
    *,
    registry: BridgeRegistry | None = None,
    repo_root: Path | str | None = None,
) -> dict[str, float]:
    """Resolve every enabled bridge for a target domain into a single dict.

    Disabled bridges and bridges whose source resolution fails are silently
    omitted. Suitable for one-shot use at the start of a domain's prediction
    cycle: ``priors.update(all_bridged_priors("equities"))``.
    """
    reg = registry or default_registry(repo_root=repo_root)
    out: dict[str, float] = {}
    for bridge in reg.by_target_domain(target_domain):
        value = read_bridged_prior(
            target_domain,
            bridge.target_field,
            registry=reg,
            repo_root=repo_root,
        )
        if value is not None:
            out[bridge.target_field] = value
    return out


# ---------------------------------------------------------------- helpers


def _repo_root() -> Path:
    """Walk up from this module to find pyproject.toml."""
    cur = Path(__file__).resolve()
    for _ in range(6):
        if (cur.parent / "pyproject.toml").exists():
            return cur.parent
        cur = cur.parent
    return Path.cwd()


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _dotted_get(d: dict[str, Any], dotted: str) -> Any:
    """``a.b.c`` → ``d['a']['b']['c']``. Returns None on any miss."""
    cur: Any = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur
