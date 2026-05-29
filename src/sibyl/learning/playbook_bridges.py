"""Cross-domain playbook transfer bridges.

A playbook distilled in one domain is sometimes a *procedure* that
generalizes — "when feature drift on a macro series fires, widen the
recalibration window" works for economics and equities alike. This
module declares which source→target domain transfers are allowed, so
``PlaybookStore.lookup_with_bridges`` can surface ``transferable``
source-domain playbooks to a target domain.

Mirrors :mod:`sibyl.learning.cross_domain_priors` exactly: a declarative
registry loaded from ``configs/playbook_bridges.toml`` where **every
bridge is ``enabled = false`` by default** and only flips on after a
4-week per-bridge soak (see ``docs/runbooks/playbook_transfer.md``).
Disabled bridges contribute nothing, so transfer degrades to plain
in-domain lookup until an operator signs off.
"""

from __future__ import annotations

import logging
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlaybookBridge:
    """One declarative source→target playbook-transfer mapping."""

    source_domain: str
    target_domain: str
    enabled: bool = False
    description: str = ""


@dataclass
class BridgeRegistry:
    """In-process registry of playbook bridges, populated from TOML."""

    bridges: list[PlaybookBridge] = field(default_factory=list)

    def register(self, bridge: PlaybookBridge) -> None:
        for existing in self.bridges:
            if (
                existing.source_domain == bridge.source_domain
                and existing.target_domain == bridge.target_domain
            ):
                raise ValueError(f"duplicate bridge {bridge.source_domain}->{bridge.target_domain}")
        self.bridges.append(bridge)

    def enabled_sources_for(self, target_domain: str) -> list[str]:
        """Source domains whose transferable playbooks reach ``target_domain``."""
        return [
            b.source_domain for b in self.bridges if b.target_domain == target_domain and b.enabled
        ]


def load_bridges_from_toml(path: Path | str) -> BridgeRegistry:
    """Load a registry from TOML. Empty registry if the file is absent.

    File format::

        [[bridge]]
        source_domain = "economics"
        target_domain = "equities"
        enabled = false
        description = "macro-drift recalibration procedures transfer"
    """
    p = Path(path)
    if not p.exists():
        logger.info("playbook_bridges: %s absent, returning empty registry", p)
        return BridgeRegistry()
    with p.open("rb") as f:
        data = tomllib.load(f)
    raw_bridges = data.get("bridge", [])
    if not isinstance(raw_bridges, list):
        raise ValueError(f"{p}: 'bridge' must be a list of tables")
    registry = BridgeRegistry()
    for i, raw in enumerate(raw_bridges):
        try:
            bridge = PlaybookBridge(
                source_domain=str(raw["source_domain"]),
                target_domain=str(raw["target_domain"]),
                enabled=bool(raw.get("enabled", False)),
                description=str(raw.get("description", "")),
            )
        except KeyError as e:
            raise ValueError(f"{p}: bridge #{i} missing required key {e}") from None
        registry.register(bridge)
    return registry


_default_registry: BridgeRegistry | None = None


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_registry(*, config_path: Path | str | None = None) -> BridgeRegistry:
    """Lazy-load the module-level registry from the canonical TOML path."""
    global _default_registry
    if _default_registry is None:
        if config_path is None:
            config_path = _repo_root() / "configs" / "playbook_bridges.toml"
        _default_registry = load_bridges_from_toml(config_path)
    return _default_registry


def enabled_source_domains(target_domain: str) -> list[str]:
    """Fail-soft module-level helper used by ``PlaybookStore.lookup_with_bridges``."""
    try:
        return default_registry().enabled_sources_for(target_domain)
    except Exception:  # noqa: BLE001
        logger.debug("playbook_bridges: enabled_source_domains failed", exc_info=True)
        return []
