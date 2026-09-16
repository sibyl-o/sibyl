"""Real NFL deserialization must attest the bytes it actually consumed."""

import hashlib
import json
from pathlib import Path

import numpy as np
import pytest

from sibyl.domains.nfl.model import NFLPredictionModel
from sibyl.domains.nfl.plugin import NFLDomainPlugin
from sibyl.domains.registry import DomainRegistry


def artifacts(path, *, probability=0.75):
    import xgboost as xgb

    path.mkdir()
    # Zero trees: no fit/train call, a known constant predictor serialized by XGB.
    for name, objective, base_score in [
        ("win_prob_model.json", "binary:logistic", probability),
        ("spread_model.json", "reg:squarederror", 3.0),
        ("total_model.json", "reg:squarederror", 45.0),
    ]:
        xgb.Booster(
            params={"num_feature": 1, "objective": objective, "base_score": base_score}
        ).save_model(path / name)
    (path / "feature_names.json").write_text('["elo_diff"]')
    (path / "beta_cal.json").write_text('{"a":1.0,"b":1.0,"c":0.2}')
    return path


def registry_for(path):
    registry = DomainRegistry()
    plugin = NFLDomainPlugin(model_dir=str(path))
    registry.register(plugin)
    registry.enable_runtime_attestation(
        {"nfl": {"model_id": "nfl_fixture", "version": 7, "source_dir": str(path)}}
    )
    return registry


def test_registry_attests_private_snapshot_used_by_real_nfl_loader(tmp_path, monkeypatch):
    source = artifacts(tmp_path / "nfl")
    original_weights = (source / "win_prob_model.json").read_bytes()
    original_beta = (source / "beta_cal.json").read_bytes()
    replacement = artifacts(tmp_path / "replacement", probability=0.25)
    load = NFLPredictionModel.load

    def replace_source_then_load(model):
        (source / "win_prob_model.json").write_bytes(
            (replacement / "win_prob_model.json").read_bytes()
        )
        (source / "beta_cal.json").write_text('{"a":1.0,"b":1.0,"c":-3.0}')
        load(model)

    monkeypatch.setattr(NFLPredictionModel, "load", replace_source_then_load)
    registry = registry_for(source)
    try:
        model = registry.get_model("nfl")
        assert model._win_prob_model.predict_proba(np.array([[0.0]]))[0, 1] == pytest.approx(0.75)
        assert model._beta_cal.c == 0.2
        evidence = registry.runtime_model_evidence()["nfl"]
        assert evidence["artifact_complete"] is True
        assert (
            evidence["files"]["win_prob_model.json"] == hashlib.sha256(original_weights).hexdigest()
        )
        assert evidence["files"]["beta_cal.json"] == hashlib.sha256(original_beta).hexdigest()
        assert evidence["requested"]["model_id"] == "nfl_fixture"
        assert Path(model._model_dir) != source
    finally:
        registry.unload_all()


@pytest.mark.parametrize(
    "case", ["extra", "bad_optional", "missing", "already_loaded", "requested_path_changed"]
)
def test_nfl_uncovered_artifacts_never_claim_complete(tmp_path, case):
    source = artifacts(tmp_path / "nfl")
    registry = registry_for(source)
    if case == "extra":
        (source / "unexpected_expert.json").write_text("{}")
    elif case == "bad_optional":
        (source / "feature_schema.json").write_text("broken")
    elif case == "missing":
        (source / "feature_names.json").unlink()
    elif case == "already_loaded":
        registry.get_plugin_by_name("nfl").get_model().load()
    else:
        registry._runtime_requests["nfl"]["source_dir"] = str(tmp_path / "different")
    try:
        registry.get_model("nfl")
        evidence = registry.runtime_model_evidence()["nfl"]
        assert evidence["artifact_complete"] is False
        assert evidence["reason"]
    finally:
        registry.unload_all()


def test_unload_discards_old_evidence_and_reload_gets_new_bytes(tmp_path):
    source = artifacts(tmp_path / "nfl")
    registry = registry_for(source)
    registry.get_model("nfl")
    before = registry.runtime_model_evidence()["nfl"]["artifact_sha256"]
    registry.unload_all()
    assert registry.runtime_model_evidence()["nfl"]["artifact_complete"] is False
    (source / "beta_cal.json").write_text(json.dumps({"a": 1.0, "b": 1.0, "c": -0.2}))
    try:
        registry.get_model("nfl")
        assert registry.runtime_model_evidence()["nfl"]["artifact_sha256"] != before
    finally:
        registry.unload_all()


def test_factory_captures_requested_identity_from_same_registry_resolution(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sibyl.cli import factory
    from sibyl.config.schema import DomainConfig, SibylConfig

    source = artifacts(tmp_path / "nfl")
    reads = []

    def resolve(domain, sentinel):
        reads.append((domain, sentinel))
        return SimpleNamespace(model_id="selected", version=7, path=str(source)), "production"

    monkeypatch.setattr(factory, "_resolve_registry_model", resolve)
    config = SibylConfig(domains={"nfl": DomainConfig(model_dir="@production")})
    plugin = factory.create_domain_plugin("nfl", config)
    assert plugin._runtime_model_request == {
        "model_id": "selected",
        "version": 7,
        "source_dir": str(source),
    }
    assert plugin.get_model()._model_dir == str(source)
    assert reads == [("nfl", "@production")]


def test_real_paper_factory_installs_adapter_before_loading(
    tmp_path, monkeypatch, close_factory_scoreboard_workers
):
    from sibyl.cli.factory import create_live_trader
    from sibyl.config.schema import DomainConfig, RiskConfig, SibylConfig, TraderConfig

    monkeypatch.chdir(tmp_path)
    source = artifacts(tmp_path / "nfl")
    config = SibylConfig(
        risk=RiskConfig(bankroll_cents=50_000),
        domains={"nfl": DomainConfig(enabled=True, model_dir=str(source))},
        trader=TraderConfig(mode="paper", contract_ids=["KXNFLGAME-26SEP20BUFNE-BUF"]),
    )
    trader = create_live_trader(config, paper=True)
    registry = trader._domain_registry
    try:
        model = registry.get_model("nfl")
        assert registry.runtime_model_evidence()["nfl"]["artifact_complete"] is True
        assert model._win_prob_model.predict_proba(np.array([[0.0]]))[0, 1] == pytest.approx(0.75)
    finally:
        registry.unload_all()
