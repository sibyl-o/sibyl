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
    def __init__(self, prod: _Entry | None, paper_active: _Entry | None = None) -> None:
        self._prod = prod
        self._paper_active = paper_active

    def get_production(self, domain: str) -> _Entry | None:  # noqa: ARG002
        return self._prod

    def get_paper_active(self, domain: str) -> _Entry | None:  # noqa: ARG002
        return self._paper_active


@pytest.fixture(autouse=True)
def _tmp_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every artifact path below resolves under a tmp cwd, never the repo's models/."""
    monkeypatch.chdir(tmp_path)


def _patch_registry(
    monkeypatch: pytest.MonkeyPatch,
    prod: _Entry | None,
    paper_active: _Entry | None = None,
) -> None:
    # A served artifact must be on disk (#2389); create each fake entry's, under the cwd.
    for entry in (prod, paper_active):
        if entry is not None and entry.path:
            Path(entry.path).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        "sibyl.models.registry.ModelRegistry",
        lambda *a, **k: _FakeRegistry(prod, paper_active),
    )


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


class TestPaperActiveSentinel:
    """``@paper_active`` (flywheel actuation close): the wire that makes the WS1
    ``shadow_production → paper_active`` promotion actually change the served
    model. Tier present → its path; tier empty → production fallback (the
    registry docstring's prescribed pattern); neither → loud error."""

    def test_paper_active_tier_wins_when_present(self, monkeypatch) -> None:
        _patch_registry(
            monkeypatch,
            prod=_Entry("crypto_v16b", "models/crypto_v16b"),
            paper_active=_Entry("crypto_20260704_1900", "models/crypto_20260704_1900"),
        )
        assert _resolve_model_dir("crypto", "@paper_active") == "models/crypto_20260704_1900"

    def test_empty_tier_falls_back_to_production(self, monkeypatch) -> None:
        # Today's live state: paper_active has zero rows — the flip must be
        # byte-identical to the old hardcoded pin.
        _patch_registry(monkeypatch, prod=_Entry("crypto_v16b", "models/crypto_v16b"))
        assert _resolve_model_dir("crypto", "@paper_active") == "models/crypto_v16b"

    def test_pathless_paper_active_falls_back_to_production(self, monkeypatch) -> None:
        # A paper_active row with no on-disk artifact must not be served.
        _patch_registry(
            monkeypatch,
            prod=_Entry("crypto_v16b", "models/crypto_v16b"),
            paper_active=_Entry("broken", ""),
        )
        assert _resolve_model_dir("crypto", "@paper_active") == "models/crypto_v16b"

    def test_neither_tier_raises(self, monkeypatch) -> None:
        _patch_registry(monkeypatch, prod=None, paper_active=None)
        with pytest.raises(ValueError, match="paper_active or production"):
            _resolve_model_dir("crypto", "@paper_active")

    def test_production_sentinel_never_reads_paper_active(self, monkeypatch) -> None:
        # @production books (sports) must be unaffected by a populated
        # paper_active tier — only the @paper_active sentinel opts in.
        _patch_registry(
            monkeypatch,
            prod=_Entry("mlb_v2", "models/mlb_v2"),
            paper_active=_Entry("mlb_challenger", "models/mlb_challenger"),
        )
        assert _resolve_model_dir("mlb", "@production") == "models/mlb_v2"


class TestEffectiveTournamentModelId:
    """Attribution must track the SERVED model (ADR-021 mis-key class): a
    registry-following book's ``[tournament].model_id`` hardcode is overridden
    when the resolved model differs; empty stays empty (arming the validator
    bridge implicitly would be a behavior change for the sports books)."""

    @staticmethod
    def _config(model_dir: str, tournament_model_id: str):
        from types import SimpleNamespace

        return SimpleNamespace(
            domains={"crypto": SimpleNamespace(model_dir=model_dir)},
            tournament=SimpleNamespace(model_id=tournament_model_id),
        )

    def test_hardcode_kept_while_tier_empty(self, monkeypatch) -> None:
        from sibyl.cli.factory import _effective_tournament_model_id

        _patch_registry(monkeypatch, prod=_Entry("crypto_v16b", "models/crypto_v16b"))
        cfg = self._config("@paper_active", "crypto_v16b")
        assert _effective_tournament_model_id("crypto", cfg) == "crypto_v16b"

    def test_resolved_model_overrides_stale_hardcode(self, monkeypatch) -> None:
        from sibyl.cli.factory import _effective_tournament_model_id

        _patch_registry(
            monkeypatch,
            prod=_Entry("crypto_v16b", "models/crypto_v16b"),
            paper_active=_Entry("crypto_20260704_1900", "models/crypto_20260704_1900"),
        )
        cfg = self._config("@paper_active", "crypto_v16b")
        assert _effective_tournament_model_id("crypto", cfg) == "crypto_20260704_1900"

    def test_empty_tournament_id_stays_empty(self, monkeypatch) -> None:
        # No-[tournament] sports books: identity flows via production_model_id;
        # arming tournament_model_id here would flip the validator bridge on.
        from sibyl.cli.factory import _effective_tournament_model_id

        _patch_registry(monkeypatch, prod=_Entry("mlb_v2", "models/mlb_v2"))
        cfg = self._config("@production", "")
        assert _effective_tournament_model_id("mlb", cfg) == ""

    def test_pinned_config_keeps_hardcode(self, monkeypatch) -> None:
        # A pinned model_dir never consults the registry for attribution.
        from sibyl.cli.factory import _effective_tournament_model_id

        def _boom(*a, **k):  # pragma: no cover - must not be called
            raise AssertionError("registry should not be consulted for a plain path")

        monkeypatch.setattr("sibyl.models.registry.ModelRegistry", _boom)
        cfg = self._config("models/crypto_v16b", "crypto_v16b")
        assert _effective_tournament_model_id("crypto", cfg) == "crypto_v16b"


class TestLiveRuntimeBelt:
    """Panel gate #1446: a LIVE config following a registry sentinel must
    refuse to BOOT (runtime belt beside the CI-time config glob guard)."""

    @staticmethod
    def _config(paper_mode: bool, model_dir: str):
        from types import SimpleNamespace

        return SimpleNamespace(
            paper_mode=paper_mode,
            domains={"crypto": SimpleNamespace(model_dir=model_dir, extra={})},
        )

    def test_live_config_with_sentinel_refuses_boot(self) -> None:
        from sibyl.cli.factory import create_domain_plugin

        cfg = self._config(paper_mode=False, model_dir="@paper_active")
        with pytest.raises(ValueError, match="LIVE config .* must not follow the registry"):
            create_domain_plugin("crypto", cfg)  # type: ignore[arg-type]

    def test_live_config_with_production_sentinel_refuses_boot(self) -> None:
        from sibyl.cli.factory import create_domain_plugin

        cfg = self._config(paper_mode=False, model_dir="@production")
        with pytest.raises(ValueError, match="ADR-011 live independence"):
            create_domain_plugin("crypto", cfg)  # type: ignore[arg-type]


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
