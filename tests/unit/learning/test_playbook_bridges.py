"""Tests for cross-domain playbook transfer bridges (Phase 5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.learning.playbook_bridges import (
    BridgeRegistry,
    PlaybookBridge,
    enabled_source_domains,
    load_bridges_from_toml,
)

_CONFIG = Path(__file__).resolve().parents[3] / "configs" / "playbook_bridges.toml"


class TestShippedConfig:
    def test_loads_and_all_disabled_by_default(self) -> None:
        reg = load_bridges_from_toml(_CONFIG)
        assert len(reg.bridges) >= 1
        assert all(not b.enabled for b in reg.bridges)

    def test_disabled_bridge_yields_no_sources(self) -> None:
        reg = load_bridges_from_toml(_CONFIG)
        for b in reg.bridges:
            assert reg.enabled_sources_for(b.target_domain) == []


class TestRegistry:
    def test_enabled_bridge_surfaces_source(self) -> None:
        reg = BridgeRegistry()
        reg.register(PlaybookBridge("economics", "equities", enabled=True))
        reg.register(PlaybookBridge("crypto", "equities", enabled=False))
        assert reg.enabled_sources_for("equities") == ["economics"]

    def test_duplicate_bridge_rejected(self) -> None:
        reg = BridgeRegistry()
        reg.register(PlaybookBridge("economics", "equities"))
        with pytest.raises(ValueError, match="duplicate"):
            reg.register(PlaybookBridge("economics", "equities"))


class TestLoaderEdgeCases:
    def test_missing_file_returns_empty(self) -> None:
        assert load_bridges_from_toml("/does/not/exist.toml").bridges == []

    def test_missing_required_key_raises(self, tmp_path) -> None:
        p = tmp_path / "bad.toml"
        p.write_text('[[bridge]]\nsource_domain = "x"\n')  # no target_domain
        with pytest.raises(ValueError, match="missing required key"):
            load_bridges_from_toml(p)


class TestModuleHelper:
    def test_enabled_source_domains_fail_soft(self) -> None:
        # The shipped config has no enabled bridges → empty list.
        assert enabled_source_domains("futures") == []
