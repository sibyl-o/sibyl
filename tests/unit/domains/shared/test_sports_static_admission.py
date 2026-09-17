"""Real deserialization must retain the validated static sports score; no fits."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import xgboost as xgb

from sibyl.cli.factory import create_domain_plugin
from sibyl.config.schema import DomainConfig
from sibyl.domains.base import ContractMetadata
from sibyl.domains.registry import DomainRegistry
from sibyl.domains.shared.sports_artifacts import write_sports_artifact
from sibyl.domains.shared.sports_validation import validation_evidence
from sibyl.learning.beta_calibration import BetaCalibrator
from sibyl.learning.calibration import BayesianCalibrationTracker
from sibyl.learning.persistent_calibration_subscriber import PersistentCalibrationSubscriber
from sibyl.learning.settlement_bus import SettlementEvent


@pytest.fixture(autouse=True)
def no_databases(monkeypatch):
    def blocked(*args, **kwargs):
        raise RuntimeError("fixture does not use a database")

    for domain in ("mlb", "nhl", "nfl"):
        monkeypatch.setattr(f"sibyl.domains.{domain}.db.{domain.upper()}Database", blocked)
    monkeypatch.setattr("sibyl.domains.nfl.db.NFLDatabaseConfig.from_env", lambda: None)


def bundle(path, domain):
    path.mkdir()
    names = ["home_ops", "f1", "f2", "nullable"]
    matrix = xgb.DMatrix(
        np.array([[0.75, 1.0, 2.0, np.nan]], dtype=np.float32), feature_names=names
    )
    for head, objective, base in (
        ("win_prob", "binary:logistic", 0.7),
        ("spread", "reg:squarederror", 1.0),
        ("total", "reg:squarederror", 8.0),
    ):
        booster = xgb.Booster(
            params={"objective": objective, "base_score": base, "nthread": 1}, cache=[matrix]
        )
        booster.save_model(path / f"{head}_model.json")
    (path / "feature_names.json").write_text(json.dumps(names))
    (path / "beta_cal.json").write_text(json.dumps({"a": 1.4, "b": 0.7, "c": -0.2}))
    (path / "venn_abers.json").write_text(
        json.dumps({"scores": [0.2, 0.4, 0.6, 0.8], "labels": [0, 0, 1, 1], "fitted": True})
    )
    classifier = xgb.XGBClassifier()
    classifier.load_model(path / "win_prob_model.json")
    frame = pd.DataFrame(
        [[0.75, 1.0, 2.0, np.nan], [0.8, 1.0, 2.0, np.nan]], columns=names, index=["eval1", "eval2"]
    )
    evidence = validation_evidence(
        domain=domain,
        features=frame,
        labels=pd.Series([0, 1], index=frame.index),
        models=[classifier],
        beta_cal=BetaCalibrator.load(path / "beta_cal.json"),
        excluded_ids=["prior"],
    )
    (path / "sports_validation.json").write_text(json.dumps(evidence))
    write_sports_artifact(
        path,
        domain=domain,
        feature_names=names,
        adopted_features=[],
        win_members=["win_prob_model.json"],
    )
    return evidence["probabilities"][0]


def plugin_for(domain, path, **extra):
    return create_domain_plugin(
        domain,
        SimpleNamespace(
            paper_mode=True, domains={domain: DomainConfig(model_dir=str(path), extra=extra)}
        ),
    )


def prediction(model, domain, monkeypatch, *, is_home=True):
    features = {"home_ops": 0.75, "f1": 1.0, "f2": 2.0, "nullable": float("nan")}
    if domain == "nfl":
        monkeypatch.setattr(model, "_get_features", lambda *a, **k: dict(features))
    else:
        monkeypatch.setattr(model, "_extract_features", lambda *a, **k: dict(features))
    meta = ContractMetadata(
        domain=domain,
        raw_id="fixture",
        contract_type="win" if domain == "mlb" else "moneyline",
        extra={"home_team": "KC", "away_team": "DEN", "is_home": is_home, "season": 2026},
    )
    return model.predict_full(
        "fixture", meta, week=1, games_df=pd.DataFrame([{"home_team": "KC", "away_team": "DEN"}])
    )


def posterior(path, domain, probability):
    path.mkdir(parents=True, exist_ok=True)
    (path / "posterior.json").write_text(
        json.dumps(
            {
                "domain": domain,
                "feature_names": ["home_ops"],
                "fixed_effects": {
                    "intercept": [math.log(probability / (1 - probability))] * 2,
                    "home_ops": [0.0] * 2,
                },
                "n_draws": 2,
                "random_effects": {},
            }
        )
    )


@pytest.mark.parametrize("domain", ["mlb", "nhl", "nfl"])
@pytest.mark.parametrize("manifest", [True, False])
@pytest.mark.parametrize("is_home", [True, False])
def test_persisted_domain_tracker_cannot_replace_static_score(
    tmp_path, monkeypatch, domain, manifest, is_home
):
    path = tmp_path / domain
    expected = bundle(path, domain)
    if not manifest:
        (path / "sports_artifact.json").unlink()
    if not is_home:
        expected = 1 - expected
    plugin = plugin_for(domain, path)
    registry = DomainRegistry()
    registry.register(plugin)
    model = registry.get_model(domain)
    before = prediction(model, domain, monkeypatch, is_home=is_home)
    state = tmp_path / "state" / "calibration"
    state.mkdir(parents=True)
    BayesianCalibrationTracker.from_observations([expected] * 20, [0] * 20).save(
        state / f"{domain}.json"
    )
    PersistentCalibrationSubscriber({domain: plugin}, data_dir=tmp_path / "state")
    result = prediction(model, domain, monkeypatch, is_home=is_home)
    assert model.calibration_tracker.n_updates == 20
    assert result["probability"] == pytest.approx(expected)
    assert result["confidence"] == before["confidence"] > 0
    assert (result["prob_lower"], result["prob_upper"]) == (
        before["prob_lower"],
        before["prob_upper"],
    )
    assert result["postprocessing_policy"] == "static_only"
    assert "adaptive_calibration_unadmitted" in result["refused_overlays"]
    assert result["features"]["home_ops"] == 0.75
    assert math.isnan(result["features"]["nullable"])
    # Fresh factory/model hydration uses the same observe-only policy.
    restarted = plugin_for(domain, path)
    subscriber = PersistentCalibrationSubscriber({domain: restarted}, data_dir=tmp_path / "state")
    registry2 = DomainRegistry()
    registry2.register(restarted)
    restored = registry2.get_model(domain)
    assert prediction(restored, domain, monkeypatch, is_home=is_home)[
        "probability"
    ] == pytest.approx(expected)
    subscriber.on_settlement(
        SettlementEvent(
            contract_id="fixture",
            predicted_prob=expected,
            outcome=True,
            realized_pnl_cents=0,
            settled_at=datetime(2026, 9, 17, tzinfo=UTC),
            side="YES",
            domain=domain,
        )
    )
    assert restored.calibration_tracker.n_updates == 21
    assert BayesianCalibrationTracker.load(state / f"{domain}.json").n_updates == 21
    assert prediction(restored, domain, monkeypatch, is_home=is_home)[
        "probability"
    ] == pytest.approx(expected)


@pytest.mark.parametrize("configured_blend", [None, 0.4])
def test_actual_mlb_factory_keeps_static_score_despite_sibling(
    tmp_path, monkeypatch, configured_blend
):
    path = tmp_path / "mlb"
    expected = bundle(path, "mlb")
    extra = {} if configured_blend is None else {"bayesian_blend": configured_blend}
    for probability in (0.1, 0.9):
        posterior(tmp_path / "mlb_bayesian_v1" / "bayesian", "mlb", probability)
        plugin = plugin_for("mlb", path, **extra)
        registry = DomainRegistry()
        registry.register(plugin)
        model = registry.get_model("mlb")
        result = prediction(model, "mlb", monkeypatch)
        assert result["probability"] == pytest.approx(expected)
        assert result["confidence"] > 0
        assert result["postprocessing_policy"] == "static_only"
        if configured_blend is not None:
            assert "bayesian_blend_unadmitted" in result["refused_overlays"]
        else:
            assert model._bayesian_blend == 0.0


@pytest.mark.parametrize("domain", ["mlb", "nhl"])
@pytest.mark.parametrize("bad_bundle", ["missing", "corrupt"])
def test_pinned_load_failure_is_a_registry_failure(tmp_path, domain, bad_bundle):
    path = tmp_path / domain
    if bad_bundle == "corrupt":
        bundle(path, domain)
        (path / "spread_model.json").write_text("corrupt")
    plugin = plugin_for(domain, path)
    model = plugin.get_model()
    with pytest.raises(RuntimeError, match="configured.*failed|configured.*not exist"):
        model.load()
    assert not model._loaded
    assert model._win_prob_model is None
    assert model._spread_model is None
    assert model._sports_artifact is None
    registry = DomainRegistry()
    registry.register(plugin)
    assert registry.get_model(domain) is None
    assert registry.status()["loaded_models"] == []
    assert registry.status()["failed_models"] == [domain]


@pytest.mark.parametrize("domain", ["mlb", "nhl"])
def test_direct_injected_offline_expert_cannot_reenable_runtime_blend(
    tmp_path, monkeypatch, domain
):
    from importlib import import_module

    path = tmp_path / domain
    expected = bundle(path, domain)
    expert_dir = tmp_path / "offline"
    posterior(expert_dir, domain, 0.1)
    expert_type = getattr(
        import_module(f"sibyl.domains.{domain}.bayesian_expert"), f"{domain.upper()}BayesianExpert"
    )
    expert = expert_type.load(expert_dir)
    assert expert.predict_single({"home_ops": 0.75}, expert.feature_names) == pytest.approx(0.1)
    model_type = getattr(
        import_module(f"sibyl.domains.{domain}.model"), f"{domain.upper()}PredictionModel"
    )
    model = model_type(model_dir=str(path), bayesian_blend=0.4)
    model.load()
    model._bayesian_expert = expert
    result = prediction(model, domain, monkeypatch)
    assert result["probability"] == pytest.approx(expected)
    assert result["confidence"] > 0
    assert "bayesian_blend_unadmitted" in result["refused_overlays"]
