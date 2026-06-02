"""Deployment config validation tests.

Validates that all config files used for production/paper deployment
parse correctly and reference valid model paths, tickers, and settings.
"""

import json
from pathlib import Path

import pytest


@pytest.mark.integration
class TestPaperEquitiesConfig:
    """Validate configs/paper_equities.toml."""

    def test_toml_loads(self):
        import tomllib

        path = Path("configs/paper_equities.toml")
        assert path.exists(), f"Config not found: {path}"
        with open(path, "rb") as f:
            config = tomllib.load(f)
        assert config["paper_mode"] is True

    def test_model_dir_exists(self):
        import tomllib

        with open("configs/paper_equities.toml", "rb") as f:
            config = tomllib.load(f)
        model_dir = config["domains"]["equities"]["model_dir"]
        assert model_dir != "", "model_dir must not be empty"
        assert Path(model_dir).exists(), f"Model dir not found: {model_dir}"

    def test_model_has_artifacts(self):
        import tomllib

        with open("configs/paper_equities.toml", "rb") as f:
            config = tomllib.load(f)
        model_dir = Path(config["domains"]["equities"]["model_dir"])
        assert (model_dir / "model.json").exists(), "model.json missing"
        assert (model_dir / "feature_names.json").exists(), "feature_names.json missing"
        assert (model_dir / "metadata.json").exists(), "metadata.json missing"

    def test_contract_ids_valid(self):
        import tomllib

        with open("configs/paper_equities.toml", "rb") as f:
            config = tomllib.load(f)
        tickers = config["trader"]["contract_ids"]
        assert len(tickers) >= 10, f"Expected >= 10 tickers, got {len(tickers)}"
        for t in tickers:
            assert isinstance(t, str)
            assert len(t) >= 1

    def test_risk_config(self):
        import tomllib

        with open("configs/paper_equities.toml", "rb") as f:
            config = tomllib.load(f)
        risk = config["risk"]
        assert risk["bankroll_cents"] > 0
        assert 0 < risk["max_daily_loss_pct"] <= 0.10
        assert 0 < risk["max_drawdown_pct"] <= 0.50
        assert risk["enforce_kill_switch"] is True


@pytest.mark.integration
class TestPaperEquitiesAlpacaConfig:
    """Validate configs/paper_equities_alpaca.toml."""

    def test_toml_loads(self):
        import tomllib

        path = Path("configs/paper_equities_alpaca.toml")
        assert path.exists()
        with open(path, "rb") as f:
            config = tomllib.load(f)
        assert config["paper_mode"] is True

    def test_model_dir_set(self):
        import tomllib

        with open("configs/paper_equities_alpaca.toml", "rb") as f:
            config = tomllib.load(f)
        model_dir = config["domains"]["equities"]["model_dir"]
        assert model_dir != "", "model_dir must be set (was empty before fix)"


@pytest.mark.integration
class TestModelRegistry:
    """Validate model registry state.

    Per ADR-002 + CLAUDE.md, ``equities_v7`` is the canonical production
    model since 2026-05-10; v6 was demoted to ``deprecated``. This class
    was updated 2026-05-18 (A1c) to reflect that.
    """

    @pytest.fixture(autouse=True)
    def _skip_if_pg_backed(self):
        # ADR-011 Phase 1: registry.json is gitignored + PostgreSQL-backed, so a
        # fresh checkout (CI) has no file. These against-the-file invariant
        # checks run only where it's present (gmk, or after `sibyl model
        # export-json`); the PG registry is the runtime source of truth.
        if not Path("models/registry.json").exists():
            pytest.skip("models/registry.json is PG-backed (ADR-011); not in a fresh checkout")

    def test_production_model_registered(self):
        """Some equities model must carry status="production" — version-agnostic."""
        path = Path("models/registry.json")
        assert path.exists()
        with open(path) as f:
            registry = json.load(f)
        prod_models = [
            k
            for k, v in registry.items()
            if isinstance(v, dict)
            and v.get("domain") == "equities"
            and v.get("status") == "production"
        ]
        assert len(prod_models) >= 1, (
            "No equities model has status=production. ADR-002 requires "
            "a canonical primary; check models/registry.json."
        )

    def test_v7_is_production(self):
        """Pin v7 specifically (it's the model name baked into configs + ADR-002)."""
        path = Path("models/registry.json")
        with open(path) as f:
            registry = json.load(f)
        assert "equities_v7" in registry, "v7 missing from registry"
        assert registry["equities_v7"]["status"] == "production", (
            f"Expected v7 production; got {registry['equities_v7']['status']}. "
            "If v8c (or later) has been promoted, update CLAUDE.md + ADR-002 first."
        )

    def test_v5a_registered(self):
        path = Path("models/registry.json")
        with open(path) as f:
            registry = json.load(f)
        assert "equities_v5a" in registry

    def test_v5b_has_model_files(self):
        model_dir = Path("models/equities_v5b")
        assert model_dir.exists()
        assert (model_dir / "model.json").exists()
        assert (model_dir / "feature_names.json").exists()
        assert (model_dir / "metadata.json").exists()


@pytest.mark.integration
class TestDeployConfig:
    """Validate deploy/config.paper-equities.toml."""

    def test_deploy_toml_loads(self):
        import tomllib

        path = Path("deploy/config.paper-equities.toml")
        assert path.exists()
        with open(path, "rb") as f:
            config = tomllib.load(f)
        assert config["paper_mode"] is True

    def test_deploy_has_contract_ids(self):
        import tomllib

        with open("deploy/config.paper-equities.toml", "rb") as f:
            config = tomllib.load(f)
        tickers = config["trader"]["contract_ids"]
        assert len(tickers) >= 10

    def test_systemd_units_exist(self):
        units = [
            "deploy/systemd/sibyl-equities-paper.service",
            "deploy/systemd/sibyl-ingest-equities.service",
            "deploy/systemd/sibyl-ingest-equities.timer",
            # sibyl-options-proxy moved to user-scope per 2026-05-21
            # unit-drift audit; canonical home is deploy/systemd-user/.
            "deploy/systemd-user/sibyl-options-proxy.service",
        ]
        for unit in units:
            assert Path(unit).exists(), f"Missing systemd unit: {unit}"
