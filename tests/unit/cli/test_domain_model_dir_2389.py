"""#2389: a domain resolves a registry sentinel before its model sees it, and a refusal
refuses to BOOT.

On 7ae3149cd the economics branch of ``create_domain_plugin`` passed ``model_dir`` RAW.
``configs/paper_economics.toml`` has said ``"@production"`` since #1154 (2026-06-29), so
the model looked for ``@production/bayesian/posterior.json`` under the cwd, found
nothing, and priced rule-based only, without a log line. Attribution resolved the same
sentinel, so every ledger row claimed ``economics_bayesian_v3`` v3 (gmk, 2026-09-27:
4,428 of 4,428 non-backtest economics rows; the journal since 09-21, 8 starts, holds 0
"Loaded economics Bayesian expert").

And ``create_domain_registry`` caught every ``ValueError`` from ``create_domain_plugin``
as "Unknown domain, skipping": a sentinel that resolves to nothing, and the ADR-011 live
belt, left the book running WITHOUT the domain instead of refusing to start.

Everything here goes through the real factory and the real plugins; only the registry is
faked, and every path is under ``tmp_path``.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sibyl.cli.factory import create_domain_plugin, create_domain_registry
from sibyl.config.schema import DomainConfig, RiskConfig, SibylConfig, TraderConfig

#: Every domain ``create_domain_plugin`` builds.
DOMAINS = ("nfl", "crypto", "economics", "mlb", "nhl", "weather", "equities", "futures")


@dataclass
class _Entry:
    model_id: str
    path: str


class _Registry:
    def __init__(self, production: _Entry | None) -> None:
        self._production = production
        self.asked: list[str] = []

    def get_production(self, domain: str) -> _Entry | None:
        self.asked.append(domain)
        return self._production

    def get_paper_active(self, domain: str) -> _Entry | None:  # noqa: ARG002
        return None


def _registry_serves(monkeypatch: pytest.MonkeyPatch, production: _Entry | None) -> _Registry:
    registry = _Registry(production)
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda *a, **k: registry)
    return registry


def _registry_is_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the registry must not be consulted")

    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", boom)


def _cfg(domain: str, model_dir: str) -> SibylConfig:
    return SibylConfig(
        risk=RiskConfig(bankroll_cents=50_000),
        domains={domain: DomainConfig(enabled=True, model_dir=model_dir)},
        trader=TraderConfig(mode="paper", contract_ids=[]),
    )


# ── RED on 7ae3149cd ─────────────────────────────────────────────────────────────────


def test_the_economics_book_loads_the_registrys_bayesian_expert(tmp_path, monkeypatch):
    """The symptom, driven to the model: ``@production`` must load the production
    artifact's posterior, not look for a directory named ``@production``."""
    artifact = tmp_path / "models" / "economics_bayesian_v3"
    (artifact / "bayesian").mkdir(parents=True)
    (artifact / "bayesian" / "posterior.json").write_text("{}")
    monkeypatch.chdir(tmp_path)
    _registry_serves(monkeypatch, _Entry("economics_bayesian_v3", str(artifact)))
    from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert

    loaded: list[Path] = []
    expert = SimpleNamespace(is_fitted=True, feature_names=[])

    def load(cls: Any, path: Any) -> Any:  # noqa: ARG001
        loaded.append(Path(path))
        return expert

    monkeypatch.setattr(EconomicsBayesianExpert, "load", classmethod(load))
    model = create_domain_plugin("economics", _cfg("economics", "@production")).get_model()
    assert loaded == [artifact / "bayesian"]
    assert model._bayesian_expert is expert  # type: ignore[attr-defined]


@pytest.mark.parametrize("domain", DOMAINS)
def test_no_domain_hands_a_sentinel_to_its_plugin_unresolved(domain, tmp_path, monkeypatch):
    """The class, not the instance: whichever branch a domain takes, its plugin holds
    the path the registry resolved, never the sentinel."""
    artifact = tmp_path / "models" / f"{domain}_production"
    artifact.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    registry = _registry_serves(monkeypatch, _Entry(f"{domain}_production", str(artifact)))
    plugin = create_domain_plugin(domain, _cfg(domain, "@production"))
    assert plugin._model_dir == str(artifact)  # type: ignore[attr-defined]
    assert set(registry.asked) == {domain}, "the domain's OWN production model"


@pytest.mark.parametrize("domain", DOMAINS)
def test_a_sentinel_that_resolves_to_nothing_refuses_to_boot(domain, tmp_path, monkeypatch):
    """Through ``create_domain_registry``, the boot path: a loud refusal, never a book
    running without its domain behind an "Unknown domain" warning."""
    monkeypatch.chdir(tmp_path)
    _registry_serves(monkeypatch, None)
    with pytest.raises(ValueError, match="no production model is registered"):
        create_domain_registry(_cfg(domain, "@production"), [domain])


@pytest.mark.parametrize("domain", DOMAINS)
def test_a_live_config_following_the_registry_refuses_to_boot(domain, monkeypatch):
    """ADR-011's runtime belt, driven through the boot path, for every domain. Its own
    tests call ``create_domain_plugin`` directly, where the refusal does fire."""
    _registry_is_never_read(monkeypatch)
    live = SimpleNamespace(
        paper_mode=False,
        domains={domain: SimpleNamespace(model_dir="@production", extra={}, enabled=True)},
    )
    with pytest.raises(ValueError, match=f"domain '{domain}' model_dir='@production'"):
        create_domain_registry(live, [domain])  # type: ignore[arg-type]


# ── the review's round-1 fold ────────────────────────────────────────────────────────

#: Every domain whose branch resolves the sentinel (weather since RSI S3 B3).
RESOLVING = DOMAINS


def _outage(exc: BaseException, where: str) -> Any:
    """A registry class whose constructor, or whose production read, raises ``exc``."""

    class _Down:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            if where == "constructor":
                raise exc

        def get_production(self, domain: str) -> None:  # noqa: ARG002
            raise exc

        def get_paper_active(self, domain: str) -> None:  # noqa: ARG002
            raise exc

    return _Down


def _operational_error() -> BaseException:
    import psycopg2

    return psycopg2.OperationalError("could not connect to server: Connection refused")


@pytest.mark.parametrize("where", ["constructor", "get_production"])
@pytest.mark.parametrize(
    "make",
    [
        lambda: OSError(2, "No such file or directory"),
        lambda: RuntimeError("registry backend unavailable"),
        _operational_error,
    ],
    ids=["OSError", "RuntimeError", "OperationalError"],
)
@pytest.mark.parametrize("domain", RESOLVING)
def test_a_registry_outage_refuses_to_boot_by_name(domain, make, where, tmp_path, monkeypatch):
    """The registry cannot be read: the boot refuses NAMING the domain and the cause, not
    with the backend's raw text."""
    from sibyl.cli.factory import RegistryUnavailableError

    monkeypatch.chdir(tmp_path)
    exc = make()
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", _outage(exc, where))
    with pytest.raises(RegistryUnavailableError) as raised:
        create_domain_registry(_cfg(domain, "@production"), [domain])
    assert f"domain '{domain}'" in str(raised.value)
    assert f"{type(exc).__name__}: " in str(raised.value)
    assert raised.value.__cause__ is exc


@pytest.mark.parametrize("domain", RESOLVING)
def test_a_production_artifact_missing_on_disk_refuses_to_boot(domain, tmp_path, monkeypatch):
    """The registry names a path that is not there: refuse by name, never hand the model
    a directory it will quietly fail to load."""
    monkeypatch.chdir(tmp_path)
    _registry_serves(monkeypatch, _Entry(f"{domain}_gone", "models/gone"))
    with pytest.raises(ValueError, match=rf"{domain}_gone, but its artifact models/gone is not"):
        create_domain_registry(_cfg(domain, "@production"), [domain])


@pytest.mark.parametrize("domain", ["equities", "futures"])
def test_control_a_domain_without_a_config_gets_no_model_dir_and_no_registry_read(
    domain, tmp_path, monkeypatch
):
    """equities and futures build a plugin even with no ``[domains.<name>]`` table: its
    model_dir is "" and the registry is never consulted."""
    monkeypatch.chdir(tmp_path)
    _registry_is_never_read(monkeypatch)
    cfg = SibylConfig(
        risk=RiskConfig(bankroll_cents=50_000),
        domains={},
        trader=TraderConfig(mode="paper", contract_ids=[]),
    )
    plugin = create_domain_plugin(domain, cfg)
    assert plugin._model_dir == ""  # type: ignore[attr-defined]


# ── CONTROLS (pass on 7ae3149cd too) ───────────────────────────────────────────────────


def test_control_an_unknown_domain_is_still_skipped(caplog):
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
        registry = create_domain_registry(_cfg("nfl", "/tmp/x"), ["politics"])
    assert "politics" not in registry._plugins
    assert "Unknown domain 'politics', skipping" in caplog.text


@pytest.mark.parametrize("domain", DOMAINS)
def test_control_a_pinned_path_is_passed_through_and_the_registry_never_read(
    domain, tmp_path, monkeypatch
):
    """Every book pinned to a path today keeps it, byte for byte, without a registry
    read (the equities LIVE path is pinned, ADR-011)."""
    monkeypatch.chdir(tmp_path)
    _registry_is_never_read(monkeypatch)
    plugin = create_domain_plugin(domain, _cfg(domain, "models/pinned_v1"))
    assert plugin._model_dir == "models/pinned_v1"  # type: ignore[attr-defined]


# ── RSI S3 B3: weather resolves the sentinel, and refuses @paper_active ──────────────


def test_weather_refuses_to_load_a_paper_active_theta_as_its_model_dir(tmp_path, monkeypatch):
    """A weather paper_active row is a θ: a transform with no model artifact (its
    directory holds params.json). Loading it as model_dir would price nothing, silently,
    the #2389 class. The boot refuses, naming the serving path, before the registry is
    read."""
    monkeypatch.chdir(tmp_path)
    _registry_is_never_read(monkeypatch)
    with pytest.raises(ValueError, match="serve_registry_theta"):
        create_domain_registry(_cfg("weather", "@paper_active"), ["weather"])
