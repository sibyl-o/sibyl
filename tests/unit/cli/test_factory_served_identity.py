"""Measurement identity must describe each domain's selected artifact."""

from types import SimpleNamespace
from unittest.mock import Mock

from sibyl.cli import factory
from sibyl.domains.mlb.plugin import MLBDomainPlugin
from sibyl.domains.nhl.plugin import NHLDomainPlugin
from sibyl.domains.registry import DomainRegistry


def _entry(model_id, domain, path, version=1):
    return SimpleNamespace(model_id=model_id, domain=domain, path=path, version=version)


def _registry(monkeypatch, entries):
    models = Mock()
    models.list_all.side_effect = lambda domain: [e for e in entries if e.domain == domain]
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda: models)
    return models


def test_pinned_and_registry_selected_domains_get_separate_identities(monkeypatch):
    domains = DomainRegistry()
    domains.register(MLBDomainPlugin(model_dir="models/mlb_retired_but_pinned"))
    domains.register(NHLDomainPlugin(model_dir="models/nhl_current"))
    _registry(
        monkeypatch,
        [
            _entry("mlb_pinned", "mlb", "models/mlb_retired_but_pinned", 7),
            _entry("mlb_new", "mlb", "models/mlb_new", 8),
            _entry("nhl_current", "nhl", "models/nhl_current", 3),
        ],
    )

    identities = factory._resolve_served_model_identities(domains)
    assert identities == {
        "mlb": ("mlb_pinned", 7, "models/mlb_retired_but_pinned"),
        "nhl": ("nhl_current", 3, "models/nhl_current"),
    }


def test_same_artifact_under_multiple_ids_does_not_guess(monkeypatch):
    domains = DomainRegistry()
    domains.register(MLBDomainPlugin(model_dir="models/shared"))
    _registry(
        monkeypatch,
        [
            _entry("a", "mlb", "models/shared"),
            _entry("b", "mlb", "models/shared"),
        ],
    )
    assert factory._resolve_served_model_identities(domains) == {"mlb": None}


def test_served_path_must_match_registry_and_domain(monkeypatch):
    domains = DomainRegistry()
    domains.register(MLBDomainPlugin(model_dir="models/pinned"))
    _registry(
        monkeypatch,
        [
            _entry("same_path_other_domain", "nhl", "models/pinned"),
            _entry("same_domain_other_path", "mlb", "models/elsewhere"),
        ],
    )
    assert factory._resolve_served_model_identities(domains) == {"mlb": None}


def test_relative_and_absolute_paths_match(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    domains = DomainRegistry()
    domains.register(MLBDomainPlugin(model_dir="models/pinned"))
    _registry(monkeypatch, [_entry("pinned", "mlb", str(tmp_path / "models/pinned"))])
    assert factory._resolve_served_model_identities(domains)["mlb"][0] == "pinned"


def test_domain_registry_failure_does_not_hide_other_domain_identity(monkeypatch):
    domains = DomainRegistry()
    domains.register(MLBDomainPlugin(model_dir="models/mlb_pinned"))
    domains.register(NHLDomainPlugin(model_dir="models/nhl_current"))
    models = _registry(monkeypatch, [])

    def entries(domain):
        if domain == "mlb":
            raise ConnectionError("temporary outage")
        return [_entry("nhl_current", "nhl", "models/nhl_current", 3)]

    models.list_all.side_effect = entries
    assert factory._resolve_served_model_identities(domains) == {
        "mlb": None,
        "nhl": ("nhl_current", 3, "models/nhl_current"),
    }
