"""Native definitions and consumed resource snapshots, without fitting models."""

from __future__ import annotations

import importlib
import json

import pytest


def native():
    from sibyl.domains.shared import sports_native_provenance

    return sports_native_provenance


def park_bytes(value):
    return json.dumps({"venues": {"Fixture": {"team": "NYY", "runs": value}}}).encode()


def test_verified_park_uses_captured_bytes_not_global_cache_or_changed_file(tmp_path, monkeypatch):
    from sibyl.domains.mlb.features import park

    path = tmp_path / "park.json"
    path.write_bytes(park_bytes(1))
    monkeypatch.setattr(park, "_DATA_PATH", path)
    profile = native().capture_native_profile("mlb")
    first = profile.new_extractor()
    path.write_bytes(park_bytes(9))
    monkeypatch.setattr(park, "_PARK_CACHE", {"NYY": {"runs": 99}})
    assert first.extract({"home_team": "NYY"})["park_factor_runs"] == 1
    second = native().capture_native_profile("mlb").new_extractor()
    assert second.extract({"home_team": "NYY"})["park_factor_runs"] == 9
    assert first.extract({"home_team": "NYY"})["park_factor_runs"] == 1
    profile.assert_current()


@pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl"])
def test_loaded_extractor_code_change_refuses_profile(domain, monkeypatch):
    profile = native().capture_native_profile(domain)
    module = importlib.import_module(f"sibyl.domains.{domain}.features.extractor")
    cls = getattr(module, f"{domain.upper()}FeatureExtractor")
    monkeypatch.setattr(cls, "extract", lambda self, *args, **kwargs: {"different": 1})
    with pytest.raises(native().NativeProvenanceError):
        profile.assert_current()


def test_actual_critical_lookup_constant_change_refuses_profile(monkeypatch):
    from sibyl.domains.nhl.data import fetcher

    profile = native().capture_native_profile("nhl")
    monkeypatch.setitem(fetcher.TEAM_CONFERENCE, "BOS", "changed")
    with pytest.raises(native().NativeProvenanceError):
        profile.assert_current()


def test_effective_instance_configuration_is_bound():
    profile = native().capture_native_profile("nfl")
    extractor = profile.new_extractor()
    extractor._play.lookback_window = 999
    with pytest.raises(native().NativeProvenanceError):
        profile.assert_current()


def test_malformed_park_resource_is_not_verified(tmp_path, monkeypatch):
    from sibyl.domains.mlb.features import park

    path = tmp_path / "broken.json"
    path.write_text("{broken")
    monkeypatch.setattr(park, "_DATA_PATH", path)
    with pytest.raises(native().NativeProvenanceError):
        native().capture_native_profile("mlb")


def make_bundle(path, domain, *, verified=True):
    import numpy as np
    import pandas as pd
    import xgboost as xgb

    from sibyl.domains.shared.sports_artifacts import write_sports_artifact
    from sibyl.domains.shared.sports_validation import validation_evidence

    path.mkdir()
    name = {"mlb": "park_factor_runs", "nhl": "same_conference", "nfl": "week_in_season"}[domain]
    matrix = xgb.DMatrix(np.array([[1.0]], dtype=np.float32), feature_names=[name])
    for head, obj, base in [
        ("win_prob", "binary:logistic", 0.7),
        ("spread", "reg:squarederror", 1.0),
        ("total", "reg:squarederror", 8.0),
    ]:
        xgb.Booster(
            params={"objective": obj, "base_score": base, "nthread": 1}, cache=[matrix]
        ).save_model(path / f"{head}_model.json")
    (path / "feature_names.json").write_text(json.dumps([name]))
    profile = native().capture_native_profile(domain) if verified else None
    model = xgb.XGBClassifier()
    model.load_model(path / "win_prob_model.json")
    frame = pd.DataFrame({name: [1.0, 1.0]}, index=["a", "b"])
    options = {"native_profile": profile} if verified else {}
    evidence = validation_evidence(
        domain=domain,
        features=frame,
        labels=pd.Series([0, 1], index=frame.index),
        models=[model],
        beta_cal=None,
        excluded_ids=["prior"],
        **options,
    )
    (path / "sports_validation.json").write_text(json.dumps(evidence))
    write_sports_artifact(
        path,
        domain=domain,
        feature_names=[name],
        adopted_features=[],
        win_members=["win_prob_model.json"],
        **options,
    )
    return profile


def factory_model(path, domain, monkeypatch):
    from types import SimpleNamespace

    from sibyl.cli.factory import create_domain_plugin
    from sibyl.config.schema import DomainConfig
    from sibyl.domains.registry import DomainRegistry

    def blocked(*args, **kwargs):
        raise RuntimeError("no fixture DB")

    monkeypatch.setattr(f"sibyl.domains.{domain}.db.{domain.upper()}Database", blocked)
    if domain == "nfl":
        monkeypatch.setattr("sibyl.domains.nfl.db.NFLDatabaseConfig.from_env", lambda: None)
    plugin = create_domain_plugin(
        domain,
        SimpleNamespace(paper_mode=True, domains={domain: DomainConfig(model_dir=str(path))}),
    )
    registry = DomainRegistry()
    registry.register(plugin)
    return registry.get_model(domain)


def serve(model, domain):
    import pandas as pd

    from sibyl.domains.base import ContractMetadata

    home, away = {"mlb": ("NYY", "BOS"), "nhl": ("BOS", "TOR"), "nfl": ("KC", "DEN")}[domain]
    meta = ContractMetadata(
        raw_id="fixture",
        domain=domain,
        contract_type="win" if domain == "mlb" else "moneyline",
        extra={"home_team": home, "away_team": away, "season": 2026, "is_home": True},
    )
    return model.predict_full(
        "fixture",
        meta,
        week=1,
        game_date="2026-09-17",
        games_df=pd.DataFrame(
            [
                {
                    "home_team": home,
                    "away_team": away,
                    "game_date": "2026-09-16",
                    "home_score": 2,
                    "away_score": 1,
                    "game_id": 1,
                    "status": "FINAL",
                }
            ]
        ),
    )


@pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl"])
@pytest.mark.parametrize("verified", [True, False])
def test_actual_factory_static_probability_keeps_native_status(
    tmp_path, monkeypatch, domain, verified
):
    path = tmp_path / domain
    profile = make_bundle(path, domain, verified=verified)
    model = factory_model(path, domain, monkeypatch)
    result = serve(model, domain)
    assert result["confidence"] > 0
    assert result["probability"] == pytest.approx(0.7)
    assert result["native_provenance"] == ("verified" if verified else "unverified_legacy")
    assert result["native_profile_sha256"] == (profile.contract["sha256"] if profile else None)
    assert (
        result["features"][
            {"mlb": "park_factor_runs", "nhl": "same_conference", "nfl": "week_in_season"}[domain]
        ]
        > 0
    )


@pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl"])
def test_verified_model_abstains_after_real_extractor_config_or_code_change(
    tmp_path, monkeypatch, domain
):
    path = tmp_path / domain
    make_bundle(path, domain)
    model = factory_model(path, domain, monkeypatch)
    assert serve(model, domain)["confidence"] > 0
    model._feature_extractor.extract = lambda *args, **kwargs: {
        "week_in_season": 99,
        "park_factor_runs": 99,
        "same_conference": 99,
    }
    assert serve(model, domain)["confidence"] == 0


def test_native_candidate_required_without_blocking_archived_legacy(tmp_path):
    from types import SimpleNamespace

    from sibyl.domains.shared.sports_validation import read_validation

    path = tmp_path / "legacy"
    make_bundle(path, "mlb", verified=False)
    entry = SimpleNamespace(path=path, domain="mlb", model_id="legacy")
    assert read_validation(entry)["game_ids"] == ["a", "b"]
    with pytest.raises(ValueError, match="native"):
        read_validation(entry, require_native=True)


def test_runtime_rejects_broken_resource_and_profile_cannot_downgrade(tmp_path, monkeypatch):
    path = tmp_path / "mlb"
    make_bundle(path, "mlb")
    (path / "native_park_factors.json").write_bytes(park_bytes(99))
    assert factory_model(path, "mlb", monkeypatch) is None


def test_changed_profile_cannot_be_saved_as_training_evidence(tmp_path, monkeypatch):
    from sibyl.domains.mlb.features import weather

    profile = native().capture_native_profile("mlb")
    monkeypatch.setattr(weather, "_DOME_TEMP_F", 999.0)
    with pytest.raises(native().NativeProvenanceError):
        profile.save(tmp_path)


@pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl"])
def test_actual_batch_captures_profile_before_workers_and_keeps_resource_identity(
    tmp_path, monkeypatch, domain
):
    from types import SimpleNamespace

    import pandas as pd

    from sibyl.domains.shared import sports_artifacts

    module = importlib.import_module(f"sibyl.domains.{domain}.trainer")
    trainer = getattr(module, f"{domain.upper()}ModelTrainer")(
        SimpleNamespace(
            fetch_one=lambda *a: None,
            fetch_all=lambda *a: [],
            fetch_dataframe=lambda *a: pd.DataFrame(),
        ),
        output_dir=tmp_path,
    )
    monkeypatch.setattr(sports_artifacts, "inject_sports_features", lambda frame, **kw: (frame, []))
    games = pd.DataFrame(
        [
            {
                "game_id": 1,
                "home_team": "NYY" if domain == "mlb" else "BOS",
                "away_team": "BOS" if domain == "mlb" else "TOR",
                "game_date": "2026-09-17",
                "season": 2026,
                "week": 1,
            }
        ]
    )
    result = trainer._extract_features_batch(
        games, **({} if domain == "nfl" else {"supporting": {}})
    )
    assert len(result) == 1
    assert trainer._native_profile.contract["domain"] == domain
    assert len(trainer._native_profile._extractors) == 1
    trainer._native_profile.assert_current()


def test_source_location_does_not_define_loaded_callable_identity(monkeypatch):
    from types import FunctionType

    from sibyl.domains.mlb.features.park import ParkExtractor

    profile = native().capture_native_profile("mlb")
    fn = ParkExtractor.extract
    clone = FunctionType(
        fn.__code__.replace(co_filename="/different/checkout/park.py", co_firstlineno=9000),
        fn.__globals__,
        fn.__name__,
        fn.__defaults__,
    )
    monkeypatch.setattr(ParkExtractor, "extract", clone)
    profile.assert_current()


def test_helper_binding_and_callable_default_change_are_detected(monkeypatch):
    from sibyl.domains.nfl.features.play_features import PlayFeatureExtractor

    profile = native().capture_native_profile("nfl")
    monkeypatch.setattr(PlayFeatureExtractor.__init__, "__defaults__", (999,))
    with pytest.raises(native().NativeProvenanceError):
        profile.assert_current()


def test_archived_verified_evidence_stays_readable_after_implementation_change(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    from sibyl.domains.mlb.features import weather
    from sibyl.domains.shared.sports_validation import read_validation

    path = tmp_path / "mlb"
    make_bundle(path, "mlb")
    entry = SimpleNamespace(path=path, domain="mlb", model_id="archived")
    monkeypatch.setattr(weather, "_DOME_TEMP_F", 999.0)
    assert read_validation(entry)["game_ids"] == ["a", "b"]
    with pytest.raises(native().NativeProvenanceError):
        read_validation(entry, require_native=True)


@pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl"])
def test_verified_model_refuses_replaced_native_adapter(tmp_path, monkeypatch, domain):
    path = tmp_path / domain
    make_bundle(path, domain)
    model = factory_model(path, domain, monkeypatch)
    method = "_get_features" if domain == "nfl" else "_extract_features"
    monkeypatch.setattr(
        model,
        method,
        lambda *a, **k: {"park_factor_runs": 1.0, "same_conference": 1.0, "week_in_season": 1.0},
    )
    assert serve(model, domain)["confidence"] == 0


def test_loading_native_snapshot_must_match_already_admitted_artifact_identity(
    tmp_path, monkeypatch
):
    from sibyl.domains.mlb import model as model_module
    from sibyl.domains.shared import sports_artifacts

    path = tmp_path / "mlb"
    make_bundle(path, "mlb")
    original = sports_artifacts.load_sports_artifact

    def mutate_after_validate(*args, **kwargs):
        manifest = original(*args, **kwargs)
        profile = native().NativeProfile("mlb", {native().PARK_FILE: park_bytes(99)})
        profile.save(path)
        return manifest

    monkeypatch.setattr(sports_artifacts, "load_sports_artifact", mutate_after_validate)
    model = model_module.MLBPredictionModel(model_dir=str(path))
    with pytest.raises(RuntimeError):
        model.load()
    assert not model._loaded and model._native_profile is None


def test_native_worker_change_during_extraction_refuses_receipt(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import pandas as pd

    from sibyl.domains.mlb.features import weather
    from sibyl.domains.mlb.trainer import MLBModelTrainer
    from sibyl.domains.shared import sports_artifacts

    monkeypatch.setattr(sports_artifacts, "inject_sports_features", lambda frame, **kw: (frame, []))
    trainer = MLBModelTrainer(SimpleNamespace(), output_dir=tmp_path)
    games = pd.DataFrame(
        [
            {
                "game_id": 1,
                "home_team": "NYY",
                "away_team": "BOS",
                "game_date": "2026-09-17",
                "season": 2026,
            }
        ]
    )

    def mutate(*args):
        monkeypatch.setattr(weather, "_DOME_TEMP_F", 999.0)

    with pytest.raises(native().NativeProvenanceError):
        trainer._extract_features_batch(games, {}, progress_cb=mutate)
    assert not (tmp_path / "sports_artifact.json").exists()


def test_unknown_imported_native_helper_is_not_silently_outside_inventory(monkeypatch):
    from types import FunctionType

    from sibyl.domains.mlb.features import park

    fn = FunctionType(park._load_park_factors.__code__, park.__dict__)
    fn.__module__ = "sibyl.new_unreviewed_helper"
    monkeypatch.setattr(park, "new_helper", fn, raising=False)
    with pytest.raises(native().NativeProvenanceError):
        native().capture_native_profile("mlb")


def test_recomputed_but_incomplete_native_contract_is_malformed(tmp_path):
    profile = native().capture_native_profile("mlb")
    profile.save(tmp_path)
    path = tmp_path / native().PROFILE_FILE
    document = json.loads(path.read_bytes())
    del document["contract"]["implementation"]
    body = {k: v for k, v in document["contract"].items() if k != "sha256"}
    document["contract"]["sha256"] = native()._hash(body)
    path.write_text(json.dumps(document))
    with pytest.raises(native().NativeProvenanceError):
        native().read_native_contract(tmp_path, domain="mlb")


def test_unreviewed_lazy_native_import_refuses_new_profile(monkeypatch):
    from sibyl.domains.mlb.features import park

    namespace = dict(park.__dict__)
    exec(
        "def new_helper():\n    from sibyl.unreviewed_future_helper import change\n    return change()\n",
        namespace,
    )
    from types import FunctionType

    function = FunctionType(namespace["new_helper"].__code__, park.__dict__)
    monkeypatch.setattr(park, "new_helper", function, raising=False)
    with pytest.raises(native().NativeProvenanceError):
        native().capture_native_profile("mlb")


def test_constant_provider_cannot_silently_become_a_code_dependency(monkeypatch):
    from sibyl.domains.mlb.features import market
    from sibyl.domains.nhl.data.fetcher import NHLFetcher

    monkeypatch.setattr(market, "new_helper", NHLFetcher, raising=False)
    with pytest.raises(native().NativeProvenanceError):
        native().capture_native_profile("mlb")


@pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl"])
@pytest.mark.parametrize(
    "invalid",
    ["missing", "null", "nonstring", "malformed", "conflicting", "missing_file", "not_object"],
)
def test_actual_routes_refuse_inconsistent_native_evaluation(
    tmp_path, monkeypatch, domain, invalid
):
    import hashlib

    path = tmp_path / domain
    make_bundle(path, domain)
    loaded = factory_model(path, domain, monkeypatch)
    assert serve(loaded, domain)["confidence"] > 0
    evidence_path = path / "sports_validation.json"
    evidence = json.loads(evidence_path.read_bytes())
    manifest_path = path / "sports_artifact.json"
    manifest = json.loads(manifest_path.read_bytes())
    if invalid == "missing_file":
        evidence_path.unlink()
        del manifest["files"]["sports_validation.json"]
    else:
        if invalid == "missing":
            del evidence["native_profile_sha256"]
        elif invalid == "not_object":
            evidence = []
        else:
            evidence["native_profile_sha256"] = {
                "null": None,
                "nonstring": 12,
                "malformed": "not-a-digest",
                "conflicting": "0" * 64,
            }[invalid]
        evidence_path.write_text(json.dumps(evidence))
        # Internally hash-consistent bytes still require consistent lineage.
        manifest["files"]["sports_validation.json"] = hashlib.sha256(
            evidence_path.read_bytes()
        ).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    # load() is intentionally a no-op while already loaded. Re-enter actual
    # artifact admission using the existing unload/load lifecycle.
    loaded.unload()
    with pytest.raises(RuntimeError):
        loaded.load()
    assert not loaded._loaded
    assert loaded._native_profile is None
    assert loaded._feature_extractor is None
    assert loaded._win_prob_model is None
    assert factory_model(path, domain, monkeypatch) is None


@pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl"])
def test_legacy_without_native_evaluation_still_serves(tmp_path, monkeypatch, domain):
    path = tmp_path / domain
    make_bundle(path, domain, verified=False)
    (path / "sports_validation.json").unlink()
    manifest_path = path / "sports_artifact.json"
    manifest = json.loads(manifest_path.read_bytes())
    del manifest["files"]["sports_validation.json"]
    manifest_path.write_text(json.dumps(manifest))
    result = serve(factory_model(path, domain, monkeypatch), domain)
    assert result["confidence"] > 0
    assert result["native_provenance"] == "unverified_legacy"


def test_native_evaluation_lineage_uses_the_bytes_verified_by_manifest(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path

    from sibyl.domains.shared.sports_artifacts import load_sports_artifact

    path = tmp_path / "mlb"
    make_bundle(path, "mlb")
    evidence_path = path / "sports_validation.json"
    valid = evidence_path.read_bytes()
    evidence = json.loads(valid)
    evidence["native_profile_sha256"] = "0" * 64
    inconsistent = json.dumps(evidence).encode()
    manifest_path = path / "sports_artifact.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["files"]["sports_validation.json"] = hashlib.sha256(inconsistent).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    original = Path.read_bytes
    reads = 0

    def changing_read(current):
        nonlocal reads
        if current == evidence_path:
            reads += 1
            # A second read looks repaired but is not the hash-admitted snapshot.
            return inconsistent if reads == 1 else valid
        return original(current)

    monkeypatch.setattr(Path, "read_bytes", changing_read)
    with pytest.raises(ValueError, match="native validation/artifact"):
        load_sports_artifact(path, domain="mlb", feature_names=["park_factor_runs"])
    assert reads == 1
