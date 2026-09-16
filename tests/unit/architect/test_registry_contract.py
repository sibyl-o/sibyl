"""The brain must use the same registry format/backend as serving."""

from dataclasses import asdict, replace
from unittest.mock import Mock

from sibyl.architect.reasoning import _build_snapshot_summary
from sibyl.architect.state_collector import StateCollector, SystemSnapshot
from sibyl.models.registry import ModelEntry, ModelRegistry


def _entry():
    return ModelEntry(
        model_id="nfl_current",
        domain="nfl",
        version=3,
        path="models/nfl_current",
        status="production",
        trained_at="2026-09-15",
        registered_at="2026-09-15",
        n_features=88,
    )


def test_reads_registry_writer_format(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    entry = _entry()
    registry = ModelRegistry(path=tmp_path / "models/registry.json")
    registry.register(entry)
    assert StateCollector(tmp_path / "data")._collect_model_registry() == [asdict(entry)]


def test_registry_writer_metrics_reach_reasoning_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    entry = _entry()
    entry.metrics = {"accuracy": 0.66, "auc": 0.72}
    registry = ModelRegistry(path=tmp_path / "models/registry.json")
    registry.register(entry)

    rows = StateCollector(tmp_path / "data")._collect_model_registry()
    summary = _build_snapshot_summary(SystemSnapshot(model_registry=rows))

    assert "nfl_current (nfl, production) acc=0.66 auc=0.72" in summary


def test_pg_backend_is_read_even_with_no_json_mirror(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")
    db = Mock()
    db.fetch_all_dicts.return_value = [asdict(_entry())]
    monkeypatch.setattr(ModelRegistry, "_get_db", lambda self: db)
    rows = StateCollector(tmp_path / "data")._collect_model_registry()
    assert len(rows) == 1
    assert rows[0]["model_id"] == "nfl_current"
    db.fetch_all_dicts.assert_called_once()


def test_serving_models_survive_large_historical_registry_in_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "json")
    registry = ModelRegistry(path=tmp_path / "models/registry.json")
    for version in range(70):
        registry.register(
            replace(
                _entry(),
                model_id=f"crypto_deprecated_experiment_{version}",
                domain="crypto",
                version=version,
                status="deprecated",
            )
        )
    serving = [
        _entry(),
        replace(_entry(), model_id="nhl_paper", domain="nhl", status="paper_active"),
        replace(_entry(), model_id="weather_shadow", domain="weather", status="shadow_production"),
    ]
    for entry in serving:
        registry.register(entry)
    rows = StateCollector(tmp_path / "data")._collect_model_registry()
    assert len(rows) == 73  # Collection preserves the complete source evidence.
    summary = _build_snapshot_summary(SystemSnapshot(model_registry=rows))
    assert len(summary) <= 3000
    for entry in serving:
        assert entry.model_id in summary
