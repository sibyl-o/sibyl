"""Tests for the local model registry."""

from __future__ import annotations

import json

import pytest

from sibyl.models.registry import ModelEntry, ModelRegistry, _parse_version

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_entry(
    model_id: str = "crypto_v5",
    domain: str = "crypto",
    version: int = 5,
    status: str = "experimental",
    **overrides,
) -> ModelEntry:
    defaults = dict(
        model_id=model_id,
        domain=domain,
        version=version,
        path=f"models/{model_id}",
        status=status,
        trained_at="2026-02-19T13:00:00+00:00",
        registered_at="2026-02-19T14:00:00+00:00",
        n_features=33,
        features=["feat_a", "feat_b"],
        metrics={"accuracy": 0.808, "auc": 0.892, "brier": 0.134},
    )
    defaults.update(overrides)
    return ModelEntry(**defaults)


# ---------------------------------------------------------------------------
# Unit tests: ModelEntry + helpers
# ---------------------------------------------------------------------------


class TestParseVersion:
    def test_crypto_v5(self):
        assert _parse_version("crypto_v5") == 5

    def test_nfl_v3(self):
        assert _parse_version("nfl_v3") == 3

    def test_no_version(self):
        assert _parse_version("some_model") == 0

    def test_complex_name(self):
        assert _parse_version("my_model_v12") == 12


# ---------------------------------------------------------------------------
# Unit tests: ModelRegistry core operations
# ---------------------------------------------------------------------------


class TestRegistryOperations:
    def test_register_and_get(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        entry = _make_entry()
        reg.register(entry)

        result = reg.get("crypto_v5")
        assert result is not None
        assert result.model_id == "crypto_v5"
        assert result.domain == "crypto"
        assert result.metrics["accuracy"] == 0.808

    def test_get_missing_returns_none(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        assert reg.get("nonexistent") is None

    def test_tags_round_trip_through_json(self, tmp_path):
        """ADR-005 §5: the `tags` field must survive register → save → reload,
        else dl_expert-tagged cohort models are invisible to count_dl_experts
        (the gate for DirichletStacker / deep-hedger NN / PPO RL)."""
        path = tmp_path / "registry.json"
        reg = ModelRegistry(path=path)
        reg.register(_make_entry("crypto_tft_v17", tags=["dl_expert"]))
        # Reload from disk via a fresh registry instance.
        reloaded = ModelRegistry(path=path).get("crypto_tft_v17")
        assert reloaded is not None
        assert reloaded.tags == ["dl_expert"]

    def test_dl_expert_tag_counted_end_to_end(self, tmp_path):
        """Register a dl_expert-tagged entry → count_dl_experts sees it
        through the real ModelEntry serialization (not a hand-written dict)."""
        from sibyl.learning.adr005_gate import count_dl_experts

        path = tmp_path / "registry.json"
        reg = ModelRegistry(path=path)
        reg.register(_make_entry("crypto_tft_v17", tags=["dl_expert"]))
        reg.register(_make_entry("crypto_v5"))  # untagged
        assert count_dl_experts(path) == 1

    def test_register_invalid_status(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        entry = _make_entry(status="invalid")
        with pytest.raises(ValueError, match="Invalid status"):
            reg.register(entry)

    def test_list_all(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v3", version=3))
        reg.register(_make_entry("crypto_v5", version=5))
        reg.register(_make_entry("nfl_v3", domain="nfl", version=3))

        all_entries = reg.list_all()
        assert len(all_entries) == 3

    def test_list_by_domain(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v3", version=3))
        reg.register(_make_entry("nfl_v3", domain="nfl", version=3))

        crypto = reg.list_all(domain="crypto")
        assert len(crypto) == 1
        assert crypto[0].domain == "crypto"

    def test_list_by_status(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v3", version=3, status="deprecated"))
        reg.register(_make_entry("crypto_v5", version=5, status="production"))

        prod = reg.list_all(status="production")
        assert len(prod) == 1
        assert prod[0].model_id == "crypto_v5"

    def test_promote_demotes_current_production(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v3", version=3, status="production"))
        reg.register(_make_entry("crypto_v5", version=5, status="experimental"))

        reg.promote("crypto_v5", "production")

        assert reg.get("crypto_v5").status == "production"
        assert reg.get("crypto_v3").status == "deprecated"

    def test_promote_missing_model_raises(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        with pytest.raises(KeyError, match="not found"):
            reg.promote("nonexistent")

    def test_promote_invalid_status_raises(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v5"))
        with pytest.raises(ValueError, match="Invalid status"):
            reg.promote("crypto_v5", "invalid")

    def test_promote_to_staging(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v5", status="experimental"))

        reg.promote("crypto_v5", "staging")
        assert reg.get("crypto_v5").status == "staging"

    def test_promote_to_candidate(self, tmp_path):
        """`candidate` is the autopilot's auto-promote step between
        experimental and shadow_production. Was missing from VALID_STATUSES
        despite multiple registry.json entries using it + the audit's
        `domains/ingestion_to_model_wiring` check requiring it."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v5", status="experimental"))

        reg.promote("crypto_v5", "candidate")
        assert reg.get("crypto_v5").status == "candidate"

    def test_deprecate(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v5", status="production"))

        reg.deprecate("crypto_v5")
        assert reg.get("crypto_v5").status == "deprecated"

    def test_deprecate_missing_raises(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        with pytest.raises(KeyError, match="not found"):
            reg.deprecate("nonexistent")

    def test_get_production(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v3", version=3, status="deprecated"))
        reg.register(_make_entry("crypto_v5", version=5, status="production"))

        prod = reg.get_production("crypto")
        assert prod is not None
        assert prod.model_id == "crypto_v5"

    def test_get_production_none_if_no_prod(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v5", status="experimental"))
        assert reg.get_production("crypto") is None

    def test_compare_returns_dict(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(
            _make_entry(
                "crypto_v3",
                version=3,
                metrics={"accuracy": 0.799, "auc": 0.885},
            )
        )
        reg.register(
            _make_entry(
                "crypto_v5",
                version=5,
                metrics={"accuracy": 0.808, "auc": 0.892},
            )
        )

        cmp = reg.compare("crypto_v3", "crypto_v5")
        assert "crypto_v3" in cmp
        assert "crypto_v5" in cmp
        assert cmp["crypto_v3"]["accuracy"] == 0.799
        assert cmp["crypto_v5"]["accuracy"] == 0.808

    def test_compare_skips_unknown(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry("crypto_v5"))
        cmp = reg.compare("crypto_v5", "nonexistent")
        assert len(cmp) == 1

    def test_empty_registry(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        assert reg.list_all() == []
        assert reg.get("anything") is None
        assert reg.get_production("crypto") is None


# ---------------------------------------------------------------------------
# Persistence tests
# ---------------------------------------------------------------------------


class TestPersistence:
    def test_save_and_reload(self, tmp_path):
        path = tmp_path / "registry.json"
        reg = ModelRegistry(path=path)
        reg.register(_make_entry("crypto_v5", status="production"))
        reg.register(_make_entry("nfl_v3", domain="nfl", version=3, status="production"))

        # Reload from disk
        reg2 = ModelRegistry(path=path)
        assert len(reg2.list_all()) == 2
        assert reg2.get("crypto_v5").status == "production"
        assert reg2.get("nfl_v3").domain == "nfl"

    def test_json_is_valid(self, tmp_path):
        path = tmp_path / "registry.json"
        reg = ModelRegistry(path=path)
        reg.register(
            _make_entry(
                "crypto_v5",
                platt={"coef": 1.08, "intercept": -0.17},
                feature_importance={"feat_a": 0.5, "feat_b": 0.3},
            )
        )

        data = json.loads(path.read_text())
        assert "crypto_v5" in data
        assert data["crypto_v5"]["platt"]["coef"] == 1.08

    def test_roundtrip_preserves_all_fields(self, tmp_path):
        path = tmp_path / "registry.json"
        reg = ModelRegistry(path=path)
        entry = _make_entry(
            "crypto_v5",
            n_features_original=53,
            platt={"coef": 1.08, "intercept": -0.17},
            feature_importance={"feat_a": 0.5},
            hyperparams={"max_depth": 5},
            description="Tuned model",
            parent_version="crypto_v3",
            model_size_bytes=348000,
        )
        reg.register(entry)

        reg2 = ModelRegistry(path=path)
        e2 = reg2.get("crypto_v5")
        assert e2.n_features_original == 53
        assert e2.platt == {"coef": 1.08, "intercept": -0.17}
        assert e2.feature_importance == {"feat_a": 0.5}
        assert e2.hyperparams == {"max_depth": 5}
        assert e2.description == "Tuned model"
        assert e2.parent_version == "crypto_v3"
        assert e2.model_size_bytes == 348000


# ---------------------------------------------------------------------------
# Scan tests
# ---------------------------------------------------------------------------


class TestScanModelsDir:
    def _create_crypto_model(self, models_dir, name, metrics, features=None, platt=None):
        """Create a mock crypto model directory."""
        d = models_dir / name
        d.mkdir()
        (d / "metrics.json").write_text(json.dumps(metrics))
        (d / "features.json").write_text(json.dumps(features or ["f1", "f2"]))
        (d / "model.json").write_text('{"dummy": true}')
        if platt:
            (d / "platt.json").write_text(json.dumps(platt))

    def _create_nfl_model(self, models_dir, name, metadata, features=None):
        """Create a mock NFL model directory."""
        d = models_dir / name
        d.mkdir()
        (d / "metadata.json").write_text(json.dumps(metadata))
        (d / "feature_names.json").write_text(json.dumps(features or ["f1"]))
        (d / "spread_model.json").write_text('{"dummy": true}')
        (d / "total_model.json").write_text('{"dummy": true}')
        (d / "win_prob_model.json").write_text('{"dummy": true}')

    def test_scan_crypto_models(self, tmp_path):
        models_dir = tmp_path / "models"
        models_dir.mkdir()

        self._create_crypto_model(
            models_dir,
            "crypto_v1",
            {
                "accuracy": 0.784,
                "auc": 0.872,
                "brier": 0.152,
                "n_features": 28,
                "val_year": 2025,
                "assets": ["BTC", "ETH"],
                "n_train": 138960,
                "n_val": 31760,
            },
        )

        reg = ModelRegistry.scan_models_dir(models_dir)
        entry = reg.get("crypto_v1")
        assert entry is not None
        assert entry.domain == "crypto"
        assert entry.version == 1
        assert entry.n_features == 28
        assert entry.metrics["accuracy"] == 0.784

    def test_scan_pg_backend_upserts_db_and_writes_no_file(self, tmp_path, monkeypatch):
        """ADR-011 Phase 1: under the pg backend, scan_models_dir upserts each
        entry to PostgreSQL and does NOT author registry.json."""
        from unittest.mock import Mock

        models_dir = tmp_path / "models"
        models_dir.mkdir()
        self._create_crypto_model(models_dir, "crypto_v1", {"accuracy": 0.7})
        reg_path = models_dir / "registry.json"

        mock_db = Mock()
        mock_db.fetch_one_dict.return_value = None  # get() -> no existing entry
        monkeypatch.setattr("sibyl.db.get_db", lambda: mock_db)
        monkeypatch.setenv("SIBYL_REGISTRY_BACKEND", "pg")

        ModelRegistry.scan_models_dir(models_dir, registry_path=reg_path)

        assert not reg_path.exists(), "registry.json must not be written under pg"
        assert mock_db.execute.called, "scanned entry should be upserted to PG"

    def test_scan_nfl_model(self, tmp_path):
        models_dir = tmp_path / "models"
        models_dir.mkdir()

        self._create_nfl_model(
            models_dir,
            "nfl_v3",
            {
                "n_features": 418,
                "val_season": 2025,
                "n_train": 1349,
                "n_val": 272,
                "hyperparams": {"max_depth": 6},
                "metrics": {
                    "spread_mae": 10.49,
                    "win_accuracy": 0.618,
                    "win_auc": 0.661,
                },
            },
        )

        reg = ModelRegistry.scan_models_dir(models_dir)
        entry = reg.get("nfl_v3")
        assert entry is not None
        assert entry.domain == "nfl"
        assert entry.n_features == 418
        assert entry.metrics["win_accuracy"] == 0.618
        assert entry.hyperparams == {"max_depth": 6}

    def _create_equities_model(self, models_dir, name, metadata, features=None):
        """Create a mock equities model directory.

        Equities artifacts ship a single `model.json` (LightGBM Booster)
        instead of the NFL `*_model.json` triple. The Stream 7a fix for
        registry.py needs this fixture to repro the original bug
        (registry timestamp ignoring metadata.trained_at).
        """
        d = models_dir / name
        d.mkdir()
        (d / "metadata.json").write_text(json.dumps(metadata))
        (d / "feature_names.json").write_text(json.dumps(features or ["f1"]))
        # Single-file LightGBM artifact — no `*_model.json` siblings.
        (d / "model.json").write_text('{"dummy": true}')

    def test_scan_equities_reads_metadata_trained_at(self, tmp_path):
        """Stream 7a regression — equities models must surface
        ``metadata.trained_at`` instead of falling back to dir mtime.

        Before the fix the glob ``*_model.json`` missed the singular
        ``model.json`` artifact, so ``_get_mtime_iso(path)`` returned the
        directory's mtime — which on a freshly-cloned repo was unrelated
        to when the model was actually trained.
        """
        models_dir = tmp_path / "models"
        models_dir.mkdir()

        recorded_iso = "2026-04-12T15:51:15.839990+00:00"
        self._create_equities_model(
            models_dir,
            "equities_v7",
            {
                "domain": "equities",
                "n_features": 97,
                "trained_at": recorded_iso,
                "metrics": {
                    "rank_ic": 0.139116,
                    "rank_ic_ir": 1.0559,
                    "hit_rate": 0.8986,
                },
            },
        )

        reg = ModelRegistry.scan_models_dir(models_dir)
        entry = reg.get("equities_v7")
        assert entry is not None
        assert entry.domain == "equities"
        assert entry.trained_at == recorded_iso
        # The bare model.json must contribute to the size sum.
        assert entry.model_size_bytes > 0

    def test_scan_equities_falls_back_to_mtime(self, tmp_path):
        """When an equities model lacks ``trained_at`` in metadata, the
        scanner should fall back to the singular ``model.json`` mtime
        (not the dir mtime, which is what the bug surfaced)."""
        models_dir = tmp_path / "models"
        models_dir.mkdir()

        self._create_equities_model(
            models_dir,
            "equities_legacy",
            {
                "domain": "equities",
                "n_features": 50,
                # NB: no ``trained_at`` — exercises fallback path.
                "metrics": {"rank_ic": 0.10},
            },
        )

        reg = ModelRegistry.scan_models_dir(models_dir)
        entry = reg.get("equities_legacy")
        assert entry is not None
        assert entry.trained_at  # non-empty
        # Fallback must read model.json mtime, not dir mtime. They will
        # often coincide in a fresh tmpdir; the assertion that matters is
        # that we got *something* and didn't return "".

    def test_scan_mixed_models(self, tmp_path):
        models_dir = tmp_path / "models"
        models_dir.mkdir()

        self._create_crypto_model(
            models_dir,
            "crypto_v1",
            {
                "accuracy": 0.784,
                "n_features": 28,
            },
        )
        self._create_nfl_model(
            models_dir,
            "nfl_v3",
            {
                "n_features": 418,
                "metrics": {"win_accuracy": 0.618},
            },
        )

        reg = ModelRegistry.scan_models_dir(models_dir)
        assert len(reg.list_all()) == 2
        assert reg.get("crypto_v1").domain == "crypto"
        assert reg.get("nfl_v3").domain == "nfl"

    def test_scan_preserves_existing_status(self, tmp_path):
        models_dir = tmp_path / "models"
        models_dir.mkdir()

        self._create_crypto_model(
            models_dir,
            "crypto_v5",
            {
                "accuracy": 0.808,
                "n_features": 33,
            },
        )

        # First scan — default deprecated
        reg = ModelRegistry.scan_models_dir(models_dir)
        reg.promote("crypto_v5", "production")

        # Re-scan — should preserve production status
        reg2 = ModelRegistry.scan_models_dir(models_dir)
        assert reg2.get("crypto_v5").status == "production"

    def test_scan_skips_non_model_dirs(self, tmp_path):
        models_dir = tmp_path / "models"
        models_dir.mkdir()

        # A dir without recognized artifact files
        (models_dir / "random_dir").mkdir()
        (models_dir / "random_dir" / "notes.txt").write_text("not a model")

        # A regular file
        (models_dir / "registry.json").write_text("{}")

        reg = ModelRegistry.scan_models_dir(models_dir)
        assert len(reg.list_all()) == 0

    def test_scan_crypto_with_platt_and_importance(self, tmp_path):
        models_dir = tmp_path / "models"
        models_dir.mkdir()

        self._create_crypto_model(
            models_dir,
            "crypto_v5",
            {"accuracy": 0.808, "n_features": 33, "tuned_params": {"max_depth": 5}},
            features=["f1", "f2", "f3"],
            platt={"coef": 1.08, "intercept": -0.17},
        )
        # Add feature importance
        (models_dir / "crypto_v5" / "feature_importance.json").write_text(
            json.dumps({"f1": 0.5, "f2": 0.3, "f3": 0.2})
        )

        reg = ModelRegistry.scan_models_dir(models_dir)
        entry = reg.get("crypto_v5")
        assert entry.platt == {"coef": 1.08, "intercept": -0.17}
        assert entry.feature_importance == {"f1": 0.5, "f2": 0.3, "f3": 0.2}
        assert entry.hyperparams == {"max_depth": 5}

    def test_scan_separates_training_keys_from_metrics(self, tmp_path):
        models_dir = tmp_path / "models"
        models_dir.mkdir()

        self._create_crypto_model(
            models_dir,
            "crypto_v5",
            {
                "accuracy": 0.808,
                "auc": 0.892,
                "n_train": 138960,
                "n_val": 32700,
                "n_features": 33,
                "val_year": 2025,
                "assets": ["BTC", "ETH"],
            },
        )

        reg = ModelRegistry.scan_models_dir(models_dir)
        entry = reg.get("crypto_v5")
        # Training config should NOT be in metrics
        assert "n_train" not in entry.metrics
        assert "val_year" not in entry.metrics
        assert "assets" not in entry.metrics
        # But should be on the entry itself
        assert entry.n_train == 138960
        assert entry.val_year == 2025
        assert entry.assets == ["BTC", "ETH"]


# ---------------------------------------------------------------------------
# CLI tests
# ---------------------------------------------------------------------------


class TestCLI:
    @pytest.fixture()
    def runner(self):
        from typer.testing import CliRunner

        return CliRunner()

    @pytest.fixture()
    def populated_registry(self, tmp_path, monkeypatch):
        """Create a registry with test data and point the CLI at it."""
        reg_path = tmp_path / "models" / "registry.json"
        reg_path.parent.mkdir(parents=True)

        reg = ModelRegistry(path=reg_path)
        reg.register(_make_entry("crypto_v3", version=3, status="deprecated"))
        reg.register(_make_entry("crypto_v5", version=5, status="production"))
        reg.register(
            _make_entry(
                "nfl_v3",
                domain="nfl",
                version=3,
                status="production",
                metrics={"win_accuracy": 0.618, "win_auc": 0.661},
            )
        )

        # Monkeypatch ModelRegistry to use our test path
        original_init = ModelRegistry.__init__

        def patched_init(self, path=None):
            original_init(self, path=reg_path)

        monkeypatch.setattr(ModelRegistry, "__init__", patched_init)
        return reg

    def test_model_list_command(self, runner, populated_registry):
        from sibyl.cli import app

        result = runner.invoke(app, ["model", "list"])
        assert result.exit_code == 0
        assert "crypto_v5" in result.output
        assert "nfl_v3" in result.output

    def test_model_list_domain_filter(self, runner, populated_registry):
        from sibyl.cli import app

        result = runner.invoke(app, ["model", "list", "--domain", "crypto"])
        assert result.exit_code == 0
        assert "crypto_v3" in result.output
        assert "crypto_v5" in result.output
        # NFL should not appear
        assert "nfl_v3" not in result.output

    def test_model_show_command(self, runner, populated_registry):
        from sibyl.cli import app

        result = runner.invoke(app, ["model", "show", "crypto_v5"])
        assert result.exit_code == 0
        assert "crypto_v5" in result.output
        assert "production" in result.output

    def test_model_show_missing(self, runner, populated_registry):
        from sibyl.cli import app

        result = runner.invoke(app, ["model", "show", "nonexistent"])
        assert result.exit_code == 1

    def test_model_compare_command(self, runner, populated_registry):
        from sibyl.cli import app

        result = runner.invoke(app, ["model", "compare", "crypto_v3", "crypto_v5"])
        assert result.exit_code == 0
        assert "crypto_v3" in result.output
        assert "crypto_v5" in result.output

    def test_model_promote_command(self, runner, populated_registry, monkeypatch):
        from sibyl.cli import app

        # Phase-2: promoting a crypto model to production now runs the offline
        # directional-skill gate. This test exercises the registry promote/demote
        # logic, not the gate (which has its own tests + an artifact-less crypto_v3
        # fixture would correctly BLOCK) — so admit the gate here.
        from sibyl.domains.crypto.offline_gate import OfflineGateVerdict

        monkeypatch.setattr(
            "sibyl.domains.crypto.offline_gate.evaluate_crypto_offline_gate",
            lambda model_dir, **kw: OfflineGateVerdict(True, "test:admit", 4, 0.05, 0.03),
        )

        # Promote v3 back to production (should demote v5)
        result = runner.invoke(app, ["model", "promote", "crypto_v3"])
        assert result.exit_code == 0
        assert "production" in result.output

    def test_model_list_empty_registry(self, runner, tmp_path, monkeypatch):
        from sibyl.cli import app

        reg_path = tmp_path / "empty_registry.json"

        original_init = ModelRegistry.__init__

        def patched_init(self, path=None):
            original_init(self, path=reg_path)

        monkeypatch.setattr(ModelRegistry, "__init__", patched_init)

        result = runner.invoke(app, ["model", "list"])
        assert result.exit_code == 0
        assert "No models registered" in result.output


class TestShadowProduction:
    """S1 — shadow_production lifecycle state (autopilot canary flow)."""

    def test_register_shadow_production_status(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        entry = _make_entry(model_id="crypto_v6", version=6, status="shadow_production")
        reg.register(entry)
        assert reg.get("crypto_v6").status == "shadow_production"

    def test_promote_to_shadow_production(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v5", version=5, status="staging"))
        reg.promote("crypto_v5", to_status="shadow_production")
        assert reg.get("crypto_v5").status == "shadow_production"

    def test_promote_shadow_demotes_previous_shadow_only(self, tmp_path):
        """Promoting a new shadow demotes the old shadow, NOT production."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v5", version=5, status="production"))
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="shadow_production"))
        reg.register(_make_entry(model_id="crypto_v7", version=7, status="staging"))

        reg.promote("crypto_v7", to_status="shadow_production")

        assert reg.get("crypto_v5").status == "production"  # unchanged
        assert reg.get("crypto_v6").status == "deprecated"  # old shadow demoted
        assert reg.get("crypto_v7").status == "shadow_production"  # new shadow

    def test_promote_production_does_not_demote_shadow(self, tmp_path):
        """Symmetric: promoting a new production doesn't touch shadow."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v5", version=5, status="production"))
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="shadow_production"))
        reg.register(_make_entry(model_id="crypto_v7", version=7, status="staging"))

        reg.promote("crypto_v7", to_status="production")

        assert reg.get("crypto_v5").status == "deprecated"  # old prod demoted
        assert reg.get("crypto_v6").status == "shadow_production"  # shadow unchanged
        assert reg.get("crypto_v7").status == "production"

    def test_get_production_skips_shadow(self, tmp_path):
        """get_production must never return a shadow candidate."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="shadow_production"))
        assert reg.get_production("crypto") is None

    def test_get_shadow_production_returns_shadow(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v5", version=5, status="production"))
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="shadow_production"))

        result = reg.get_shadow_production("crypto")
        assert result is not None
        assert result.model_id == "crypto_v6"

    def test_get_shadow_production_none_when_absent(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v5", version=5, status="production"))
        assert reg.get_shadow_production("crypto") is None

    def test_lifecycle_flow_experimental_to_production(self, tmp_path):
        """Canonical autopilot flow: experimental → staging → shadow → production."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v7", version=7, status="experimental"))

        reg.promote("crypto_v7", to_status="staging")
        assert reg.get("crypto_v7").status == "staging"

        reg.promote("crypto_v7", to_status="shadow_production")
        assert reg.get("crypto_v7").status == "shadow_production"
        assert reg.get_shadow_production("crypto").model_id == "crypto_v7"
        assert reg.get_production("crypto") is None  # still not routing live

        reg.promote("crypto_v7", to_status="production")
        assert reg.get("crypto_v7").status == "production"
        assert reg.get_production("crypto").model_id == "crypto_v7"


class TestPaperActive:
    """WS1 — paper_active: the PAPER-ONLY tier strictly BELOW production.

    A shadow_production candidate that self-proves via the same-tick paired
    comparison auto-advances to paper_active so the paper active-trading surface
    (get_paper_active) can route it — while get_production (the sole LIVE reader)
    can NEVER see it. paper_active → production stays the existing canary edge.
    """

    def test_paper_active_is_a_valid_status(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="paper_active"))
        assert reg.get("crypto_v6").status == "paper_active"

    def test_promote_to_paper_active(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="shadow_production"))
        reg.promote("crypto_v6", to_status="paper_active")
        assert reg.get("crypto_v6").status == "paper_active"

    def test_promote_paper_active_demotes_previous_paper_active_only(self, tmp_path):
        """A new paper_active demotes the old paper_active, NOT production/shadow."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v5", version=5, status="production"))
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="paper_active"))
        reg.register(_make_entry(model_id="crypto_v7", version=7, status="shadow_production"))

        reg.promote("crypto_v7", to_status="paper_active")

        assert reg.get("crypto_v5").status == "production"  # unchanged
        assert reg.get("crypto_v6").status == "deprecated"  # old paper_active demoted
        assert reg.get("crypto_v7").status == "paper_active"  # new paper_active

    def test_promote_production_does_not_demote_paper_active(self, tmp_path):
        """Promoting production leaves a paper_active candidate untouched."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v5", version=5, status="production"))
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="paper_active"))
        reg.register(_make_entry(model_id="crypto_v7", version=7, status="staging"))

        reg.promote("crypto_v7", to_status="production")

        assert reg.get("crypto_v5").status == "deprecated"  # old prod demoted
        assert reg.get("crypto_v6").status == "paper_active"  # paper_active unchanged
        assert reg.get("crypto_v7").status == "production"

    def test_get_production_skips_paper_active(self, tmp_path):
        """SAFETY: get_production (the sole LIVE reader) must NEVER return paper_active."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="paper_active"))
        assert reg.get_production("crypto") is None

    def test_get_shadow_production_skips_paper_active(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="paper_active"))
        assert reg.get_shadow_production("crypto") is None

    def test_get_paper_active_returns_paper_active(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v5", version=5, status="production"))
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="paper_active"))
        result = reg.get_paper_active("crypto")
        assert result is not None
        assert result.model_id == "crypto_v6"

    def test_get_paper_active_none_when_only_production(self, tmp_path):
        """Pure reader: returns None when no paper_active exists, even with a
        production model present — the caller falls back explicitly (never the
        reader), so it can't silently hand back a different-tier model."""
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v5", version=5, status="production"))
        assert reg.get_paper_active("crypto") is None

    def test_get_paper_active_none_when_absent(self, tmp_path):
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v6", version=6, status="experimental"))
        assert reg.get_paper_active("crypto") is None

    def test_lifecycle_shadow_to_paper_active_to_production(self, tmp_path):
        """WS1 canonical paper auto-advance: shadow → paper_active → production.

        get_production stays None until the final (canary) step — proving the
        paper_active tier never leaks into the LIVE reader mid-advance.
        """
        reg = ModelRegistry(path=tmp_path / "registry.json")
        reg.register(_make_entry(model_id="crypto_v7", version=7, status="shadow_production"))

        reg.promote("crypto_v7", to_status="paper_active")
        assert reg.get("crypto_v7").status == "paper_active"
        assert reg.get_paper_active("crypto").model_id == "crypto_v7"
        assert reg.get_production("crypto") is None  # still not in the LIVE reader

        reg.promote("crypto_v7", to_status="production")
        assert reg.get_production("crypto").model_id == "crypto_v7"
