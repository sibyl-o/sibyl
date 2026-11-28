"""RSI S2', per tier since RSI S3: a MANUAL weather promote into a tier the book does not
serve proceeds, and warns loudly.

The autopilot refuses these writes (``retrain_loop._weather_serving_interlock``); the
operator's ``sibyl model promote`` stays an explicit override (tau, 2026-09-26). It must
still say what it does NOT do: the weather book serves its pinned ``model_dir`` and the
paper_active θ, never the production row, so a promote into production leaves the registry
naming a model the book does not trade. paper_active is served: no warning.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest

from sibyl.cli.models_cli import model_promote_impl
from sibyl.domains.weather import serving
from sibyl.models.registry import ModelEntry, ModelRegistry

CONSEQUENCE = "the weather book will keep trading weather_v2"


def _entry(model_id: str, domain: str, root: Path, status: str) -> ModelEntry:
    path = root / model_id
    path.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(UTC).isoformat()
    return ModelEntry(
        model_id=model_id,
        domain=domain,
        version=1,
        path=str(path),
        status=status,
        trained_at=ts,
        registered_at=ts,
        n_features=1,
        metrics={},
    )


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModelRegistry:
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    reg.register(_entry("weather_v2", "weather", tmp_path, "production"))
    reg.register(_entry("weather_blend_x", "weather", tmp_path, "shadow_production"))
    reg.register(_entry("nfl_x", "nfl", tmp_path, "shadow_production"))
    monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda *a, **kw: reg)
    return reg


@pytest.mark.parametrize("to_status", ["production"])
def test_a_manual_weather_serving_promote_warns_and_proceeds(
    registry: ModelRegistry,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    to_status: str,
) -> None:
    from sibyl.cli import models_cli

    printed: list[str] = []
    monkeypatch.setattr(models_cli.console, "print", lambda *a, **_k: printed.append(str(a[0])))
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.models_cli"):
        model_promote_impl("weather_blend_x", to_status)
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(CONSEQUENCE in m and "Proceeding because the operator asked" in m for m in warned)
    # The operator reads the console, not the log.
    assert any(CONSEQUENCE in p and p.startswith("[bold red]") for p in printed), printed
    assert registry.get("weather_blend_x").status == to_status


def test_a_manual_promote_into_the_served_tier_does_not_warn(
    registry: ModelRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    """RSI S3: the book serves the paper_active θ, so the registry and the book agree."""
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.models_cli"):
        model_promote_impl("weather_blend_x", "paper_active")
    assert not [r for r in caplog.records if CONSEQUENCE in r.getMessage()]
    assert registry.get("weather_blend_x").status == "paper_active"


@pytest.mark.parametrize("value", [{"paper_active"}, "paper_active", None])
def test_a_capability_that_is_not_a_frozenset_still_warns(
    registry: ModelRegistry,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    value: object,
) -> None:
    """The warning reads the capability as the autopilot's interlock does."""
    monkeypatch.setattr(serving, "SERVED_TIERS", value)
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.models_cli"):
        model_promote_impl("weather_blend_x", "paper_active")
    assert any(CONSEQUENCE in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("attr", ["SERVED_TIERS", "NOT_SERVED_CONSEQUENCE"])
def test_an_unreadable_capability_warns_and_the_promote_proceeds(
    registry: ModelRegistry,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    attr: str,
) -> None:
    """Round-2 verify: the warning must never stop the operator's command. A capability
    that cannot be read is treated as NOT served, loudly, and the promote goes on."""
    monkeypatch.delattr(serving, attr)
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.models_cli"):
        model_promote_impl("weather_blend_x", "production")
    warned = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "serving capability unreadable (AttributeError" in m and "treated as NOT served" in m
        for m in warned
    ), warned
    assert registry.get("weather_blend_x").status == "production"


def test_control_no_warning_for_a_non_serving_tier_or_another_domain(
    registry: ModelRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.models_cli"):
        model_promote_impl("weather_blend_x", "shadow_production")
        model_promote_impl("nfl_x", "production")
    assert not [r for r in caplog.records if CONSEQUENCE in r.getMessage()]


def test_control_no_warning_once_the_book_serves_the_production_row(
    registry: ModelRegistry, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(serving, "SERVED_TIERS", frozenset({"paper_active", "production"}))
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.models_cli"):
        model_promote_impl("weather_blend_x", "production")
    assert not [r for r in caplog.records if CONSEQUENCE in r.getMessage()]


def test_promote_from_shadow_into_production_warns_for_weather(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The operator's other manual path into production (`--promote-registry`) warns the
    same way and proceeds."""
    from .test_model_promote_from_shadow import _Entry, _patches, _run

    shadow = _Entry("weather_blend_x", "weather")
    registry, soak_cls, _chat, chat_cls = _patches(verdict="READY_FOR_APPROVAL", shadow=shadow)
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.models_cli"):
        _run("weather", registry, soak_cls, chat_cls, promote_registry=True)
    registry.promote.assert_called_once_with("weather_blend_x", "production")
    assert any(CONSEQUENCE in r.getMessage() for r in caplog.records)
