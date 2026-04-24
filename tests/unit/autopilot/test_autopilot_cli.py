"""Tests for the autopilot CLI sub-app."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sibyl.cli import app
from sibyl.models.registry import ModelEntry, ModelRegistry


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def stub_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModelRegistry:
    """Patch ModelRegistry() to return a tmp-path-backed registry everywhere."""
    reg_path = tmp_path / "registry.json"
    reg = ModelRegistry(path=reg_path, backend="json")

    # Seed a production + shadow for one domain.
    models_dir = tmp_path / "models"
    for mid, status, version, metrics in [
        ("crypto_v1", "production", 1, {"ic": 0.10, "sharpe": 1.0}),
        ("crypto_v2", "shadow_production", 2, {"ic": 0.12, "sharpe": 1.05}),
    ]:
        mpath = models_dir / mid
        mpath.mkdir(parents=True, exist_ok=True)
        reg.register(
            ModelEntry(
                model_id=mid,
                domain="crypto",
                version=version,
                path=str(mpath),
                status=status,
                trained_at=datetime.now(UTC).isoformat(),
                registered_at=datetime.now(UTC).isoformat(),
                n_features=10,
                metrics=metrics,
            )
        )

    # ModelRegistry is imported inside CLI function bodies; patch the
    # source module so every fresh instantiation returns our fixture.
    def _reg_factory(*args, **kwargs):  # noqa: ANN001
        return reg

    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", _reg_factory, raising=True)
    return reg


def test_cli_help_renders(runner: CliRunner) -> None:
    result = runner.invoke(app, ["autopilot", "--help"])
    assert result.exit_code == 0
    assert "retrain" in result.stdout
    assert "canary" in result.stdout
    assert "status" in result.stdout


def test_cli_status_table_renders(runner: CliRunner, stub_registry: ModelRegistry) -> None:
    result = runner.invoke(app, ["autopilot", "status", "--domain", "crypto"])
    assert result.exit_code == 0
    assert "crypto_v1" in result.stdout
    assert "crypto_v2" in result.stdout


def test_cli_retrain_dry_run(
    runner: CliRunner,
    stub_registry: ModelRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI retrain in dry-run mode runs without mutating registry."""

    # Stub subprocess.run so the real trainer is never invoked.
    def fake_run(cmd, **kwargs):  # noqa: ANN001
        # Register a fresh candidate for the CLI to pick up.
        mpath = tmp_path / "models" / "crypto_v99"
        mpath.mkdir(parents=True, exist_ok=True)
        stub_registry.register(
            ModelEntry(
                model_id="crypto_v99",
                domain="crypto",
                version=99,
                path=str(mpath),
                status="experimental",
                trained_at=datetime.now(UTC).isoformat(),
                registered_at=datetime.now(UTC).isoformat(),
                n_features=10,
                metrics={},
            )
        )
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="crypto_v99 ok", stderr=""
        )

    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop._run_training_subprocess",
        lambda *a, **k: _stub_result(0, "crypto_v99 ok"),
    )
    # Stub the walk-forward runner to avoid heavy data loading.
    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop._run_walk_forward",
        lambda *a, **k: {"ic": 0.12, "sharpe": 1.10, "hit_rate": 0.60},
    )

    result = runner.invoke(app, ["autopilot", "retrain", "--domain", "crypto", "--dry-run"])
    assert result.exit_code == 0
    # Registry NOT mutated (shadow still crypto_v2).
    assert stub_registry.get_shadow_production("crypto").model_id == "crypto_v2"


def _stub_result(rc: int, stdout: str = ""):
    from sibyl.autopilot.retrain_loop import _TrainResult

    return _TrainResult(returncode=rc, stdout=stdout, stderr="", output_dir=Path("/tmp"))


def test_cli_canary_dry_run(
    runner: CliRunner, stub_registry: ModelRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Canary --dry-run completes without promoting."""
    # Patch the metric lookup to make shadow beat prod, but confirm dry-run blocks promotion.
    # Force shadow to look old enough.
    shadow = stub_registry.get_shadow_production("crypto")
    shadow.registered_at = "2024-01-01T00:00:00+00:00"
    stub_registry.register(shadow)

    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop._attribution_proxy_metric",
        lambda domain, model_id, metric: 0.12 if model_id == "crypto_v2" else 0.10,
    )
    result = runner.invoke(app, ["autopilot", "canary", "--domain", "crypto", "--dry-run"])
    assert result.exit_code == 0
    # In dry-run the promotion is rendered in output but NOT applied.
    assert stub_registry.get_production("crypto").model_id == "crypto_v1"
