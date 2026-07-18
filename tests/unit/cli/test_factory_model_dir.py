"""Tests for factory._resolve_model_dir — the registry-following model_dir.

A paper sports config may set ``model_dir = "@production"`` to load whichever
model the registry marks production (so the sports_promotion gate's promotion
actually reaches the running flywheel). A plain path is passed through unchanged.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

from sibyl.cli.factory import _REGISTRY_MODEL_DIR_SENTINELS, _resolve_model_dir


@dataclass
class _Entry:
    model_id: str
    path: str


class _FakeRegistry:
    def __init__(self, prod: _Entry | None) -> None:
        self._prod = prod

    def get_production(self, domain: str) -> _Entry | None:  # noqa: ARG002
        return self._prod


def _patch_registry(monkeypatch: pytest.MonkeyPatch, prod: _Entry | None) -> None:
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda *a, **k: _FakeRegistry(prod))


def test_plain_path_passthrough(monkeypatch) -> None:
    # A real path must never touch the registry.
    def _boom(*a, **k):  # pragma: no cover - must not be called
        raise AssertionError("registry should not be consulted for a plain path")

    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", _boom)
    assert _resolve_model_dir("mlb", "models/mlb_v7") == "models/mlb_v7"
    assert _resolve_model_dir("equities", "models/equities_v7") == "models/equities_v7"


@pytest.mark.parametrize("sentinel", ["@production", "registry", "registry:production"])
def test_sentinel_resolves_to_production_path(monkeypatch, sentinel) -> None:
    _patch_registry(monkeypatch, _Entry("mlb_v1", "models/mlb_v1"))
    assert _resolve_model_dir("mlb", sentinel) == "models/mlb_v1"


def test_sentinel_without_production_raises(monkeypatch) -> None:
    _patch_registry(monkeypatch, None)
    with pytest.raises(ValueError, match="no production model is registered"):
        _resolve_model_dir("mlb", "@production")


def test_sentinel_with_pathless_entry_raises(monkeypatch) -> None:
    _patch_registry(monkeypatch, _Entry("mlb_v1", ""))
    with pytest.raises(ValueError, match="follows the registry"):
        _resolve_model_dir("mlb", "@production")


class TestLiveConfigsRegistryIndependence:
    """SAFETY GUARANTEE (WS1): no LIVE (real-capital) config may follow the
    registry via a ``model_dir`` sentinel.

    Live configs MUST pin a hardcoded path so a registry promotion
    (paper_active / production / shadow_production) can never reach real capital
    without an operator changing the config + restarting the service. This locks
    the verified live-independence fact as a permanent regression test: if any
    ``paper_mode=false`` (or ``[trader].mode="live"``) config ever starts using
    ``@production``/``registry``/``registry:production``, CI fails here.
    """

    @staticmethod
    def _configs_dir() -> Path:
        d = Path(__file__).resolve().parents[3] / "configs"
        assert d.is_dir(), f"configs dir not found at {d}"
        return d

    @staticmethod
    def _is_live(data: dict) -> bool:
        # A config trades real capital if it explicitly disables paper_mode OR
        # its [trader] mode is "live". Either marker requires registry-independence.
        if data.get("paper_mode") is False:
            return True
        trader = data.get("trader")
        return isinstance(trader, dict) and trader.get("mode") == "live"

    @staticmethod
    def _model_dirs(data: dict) -> list[str]:
        dirs: list[str] = []
        top = data.get("model_dir")
        if isinstance(top, str):
            dirs.append(top)
        domains = data.get("domains")
        if isinstance(domains, dict):
            for dc in domains.values():
                if isinstance(dc, dict) and isinstance(dc.get("model_dir"), str):
                    dirs.append(dc["model_dir"])
        return dirs

    @staticmethod
    def _follows_registry(model_dir: str) -> bool:
        # A model_dir follows the registry if it is a known sentinel OR uses any
        # registry-resolving prefix. Defensive beyond the exact set: a future
        # sentinel form (e.g. "@paper_active", "registry:crypto") is caught even
        # before it is added to _REGISTRY_MODEL_DIR_SENTINELS. Real pins always
        # start with "models/" (or an absolute path), never "@"/"registry".
        return (
            model_dir in _REGISTRY_MODEL_DIR_SENTINELS
            or model_dir.startswith("@")
            or model_dir.startswith("registry:")
            or model_dir == "registry"
        )

    def test_no_live_config_follows_the_registry(self):
        offenders: list[str] = []
        for cfg in sorted(self._configs_dir().glob("*.toml")):
            data = tomllib.loads(cfg.read_text())
            # Conservative live detection: content flags OR the `live_*` naming
            # convention, so a live config that forgets paper_mode=false is still
            # guarded by its filename.
            if not (self._is_live(data) or cfg.name.startswith("live_")):
                continue
            offenders += [
                f"{cfg.name}: model_dir={md!r}"
                for md in self._model_dirs(data)
                if self._follows_registry(md)
            ]
        assert not offenders, (
            "LIVE configs must pin a hardcoded model_dir, never follow the registry "
            f"(sentinels {sorted(_REGISTRY_MODEL_DIR_SENTINELS)} or @/registry: prefixes). "
            f"Offenders: {offenders}"
        )

    def test_known_live_config_pins_a_hardcoded_path(self):
        """Detection sanity on the real live book — proves the guard actually
        classifies live_crypto.toml as live and sees its pinned model_dir.
        Self-skips if the live book is ever retired (invariant then vacuously safe)."""
        cfg = self._configs_dir() / "live_crypto.toml"
        if not cfg.exists():
            pytest.skip(
                "live_crypto.toml not present (live book retired) — invariant vacuously safe"
            )
        data = tomllib.loads(cfg.read_text())
        assert self._is_live(data), "live_crypto.toml should be detected as a live config"
        model_dirs = self._model_dirs(data)
        assert model_dirs, "live_crypto.toml should declare a model_dir"
        for md in model_dirs:
            assert not self._follows_registry(md), (
                f"live_crypto.toml model_dir={md!r} must be a hardcoded pin, not registry-following"
            )
