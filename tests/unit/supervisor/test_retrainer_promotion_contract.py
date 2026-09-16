"""A generic retrain validation is not authorization to replace a serving model."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from sibyl.models.registry import ModelRegistry
from sibyl.supervisor.config import SupervisorConfig
from sibyl.supervisor.retrainer import SupervisorRetrainer


def registry(tmp_path):
    return ModelRegistry(path=tmp_path / "registry.json", backend="json")


@pytest.mark.parametrize("domain", ["equities", "crypto", "economics", "weather"])
def test_generic_validation_cannot_promote_without_domain_gate(tmp_path, monkeypatch, domain):
    monkeypatch.chdir(tmp_path)
    reg = registry(tmp_path)
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    result = SupervisorRetrainer(SupervisorConfig(dry_run=False))._deploy_model(
        domain, candidate, {"accuracy": 0.99, "n_features": 10}, reg
    )
    assert reg.get_production(domain) is None
    assert result["status"] == "staged"
    assert reg.get(result["model_id"]).status == "staging"


def test_sports_must_pass_the_existing_domain_gate(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reg = registry(tmp_path)
    # No usable heads: the real sports gate must hold this candidate despite
    # impressive generic metrics, and must not invoke a restart.
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    (candidate / "metrics.json").write_text(json.dumps({"accuracy": 0.99}))
    result = SupervisorRetrainer(SupervisorConfig(dry_run=False))._deploy_model(
        "nfl", candidate, {"accuracy": 0.99, "auc": 0.99, "n_features": 10}, reg
    )
    assert reg.get_production("nfl") is None
    assert result["status"] == "staged"
    assert "fail-closed" in result["reason"]


def test_staging_candidates_have_distinct_identities(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reg = registry(tmp_path)
    retrainer = SupervisorRetrainer(SupervisorConfig(dry_run=False))
    first = retrainer._deploy_model("weather", tmp_path / "one", {}, reg)
    second = retrainer._deploy_model("weather", tmp_path / "two", {}, reg)
    assert first["model_id"] != second["model_id"]
    assert reg.get(first["model_id"]).path != reg.get(second["model_id"]).path


def test_sports_promotion_reports_restart_as_separate_outcome(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    reg = registry(tmp_path)

    def gate(domain, *, candidate_id, registry):
        registry.promote(candidate_id, "production")
        return SimpleNamespace(
            promote=True, reason="gate passed", serving_restart={"errors": ["offline"]}
        )

    monkeypatch.setattr("sibyl.autopilot.sports_promotion.auto_promote_domain", gate)
    result = SupervisorRetrainer(SupervisorConfig(dry_run=False))._deploy_model(
        "nfl", Path("model"), {}, reg
    )
    assert result["status"] == "promoted"
    assert reg.get_production("nfl").model_id == result["model_id"]
    assert result["serving_restart"] == {"errors": ["offline"]}
    assert result["serving_confirmed"] is False
