"""Promotion compares identical untouched games using saved serving scores."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import xgboost as xgb

from sibyl.autopilot.sports_promotion import auto_promote_domain
from sibyl.domains.shared.sports_artifacts import write_sports_artifact
from sibyl.domains.shared.sports_native_provenance import (
    capture_native_profile,
    load_native_profile,
)
from sibyl.domains.shared.sports_validation import validation_evidence
from sibyl.models.registry import ModelEntry, ModelRegistry


def _model(tmp_path, model_id, *, good, status):
    path = tmp_path / model_id
    path.mkdir()
    features = pd.DataFrame({"f0": np.linspace(-1, 1, 80)})
    labels = (features.f0 > 0).astype(int)
    fit_labels = labels if good else pd.Series([0, 1] * 40)
    classifier = xgb.XGBClassifier(n_estimators=8, max_depth=2, n_jobs=1).fit(features, fit_labels)
    regressor = xgb.XGBRegressor(n_estimators=2, n_jobs=1).fit(features, labels)
    classifier.save_model(path / "win_prob_model.json")
    for name in ("spread_model.json", "total_model.json"):
        regressor.save_model(path / name)
    (path / "feature_names.json").write_text('["f0"]')
    (path / "metadata.json").write_text("{}")
    features.index += 1000
    labels.index = features.index
    profile = capture_native_profile("mlb")
    evidence = validation_evidence(
        domain="mlb",
        native_profile=profile,
        features=features,
        labels=labels,
        models=[classifier],
        beta_cal=None,
        excluded_ids=range(80),
    )
    (path / "sports_validation.json").write_text(json.dumps(evidence))
    profile.save(path)
    _seal(path)
    return ModelEntry(
        model_id=model_id,
        domain="mlb",
        version=1,
        path=str(path),
        status=status,
        trained_at="2026-09-16",
        registered_at="2026-09-16",
        n_val=9999,
        n_features=1,
        metrics={"win_accuracy": 0.5, "win_auc": 0.55, "win_brier": 0.25}
        if not good
        else {"win_accuracy": 0.8, "win_auc": 0.9, "win_brier": 0.1},
    )


def _seal(path):
    write_sports_artifact(
        path,
        domain="mlb",
        native_profile=load_native_profile(path, domain="mlb"),
        feature_names=["f0"],
        adopted_features=[],
        win_members=["win_prob_model.json"],
    )


@pytest.fixture
def book(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    registry = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    prod = _model(tmp_path, "mlb_prod", good=False, status="production")
    cand = _model(tmp_path, "mlb_cand", good=True, status="experimental")
    registry.register(prod)
    registry.register(cand)
    return registry, prod, cand


def decide(book, **kwargs):
    registry, _, cand = book
    return auto_promote_domain(
        "mlb",
        registry=registry,
        candidate_id=cand.model_id,
        min_val_samples=20,
        min_incumbent_live_n=0,
        **kwargs,
    )


def test_common_served_scores_override_misleading_registry_summaries(book, monkeypatch):
    registry, prod, cand = book
    prod.metrics = {"win_accuracy": 0.99, "win_auc": 0.99, "win_brier": 0.01}
    cand.metrics = {"win_accuracy": 0.5, "win_auc": 0.5, "win_brier": 0.25}
    registry.register(prod)
    registry.register(cand)
    monkeypatch.setattr(
        "sibyl.autopilot.sports_promotion.restart_after_promotion",
        lambda *a, **k: {"requested": True},
    )
    decision = decide(book)
    assert decision.promote
    assert decision.serving_restart == {"requested": True}
    assert book[0].get_production("mlb").model_id == "mlb_cand"


@pytest.mark.parametrize(
    "change",
    [
        "different_games",
        "different_labels",
        "calibration_overlap",
        "tampered_bytes",
        "missing_contract",
    ],
)
def test_noncomparable_evidence_never_promotes(book, change):
    _, prod, _ = book
    path = Path(prod.path)
    evidence_path = path / "sports_validation.json"
    evidence = json.loads(evidence_path.read_text())
    if change == "missing_contract":
        (path / "sports_artifact.json").unlink()
    else:
        if change == "different_games":
            evidence["game_ids"][0] = "other_game"
        elif change == "different_labels":
            evidence["labels"][0] = 1 - evidence["labels"][0]
        elif change == "calibration_overlap":
            evidence["excluded_game_ids"].append(evidence["game_ids"][0])
        else:
            evidence["probabilities"][0] = 0.7
        evidence_path.write_text(json.dumps(evidence))
        if change != "tampered_bytes":
            _seal(path)
    decision = decide(book, dry_run=True)
    assert not decision.promote
    assert any(word in decision.reason for word in ("evidence", "validation", "held-out", "digest"))


def test_candidate_validation_count_comes_from_rows_not_registry(book):
    decision = auto_promote_domain(
        "mlb",
        registry=book[0],
        candidate_id="mlb_cand",
        min_val_samples=100,
        min_incumbent_live_n=0,
    )
    assert not decision.promote
    assert "n_val=80" in decision.reason


def test_revoked_legacy_floor_is_not_dropped_for_a_new_candidate(book):
    registry, prod, _ = book
    registry.promote(prod.model_id, "deprecated")
    (Path(prod.path) / "sports_artifact.json").unlink()
    decision = decide(book, dry_run=True)
    assert not decision.promote
    assert "mlb_prod" in decision.reason
