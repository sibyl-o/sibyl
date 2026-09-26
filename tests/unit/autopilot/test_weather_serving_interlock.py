"""RSI S2': no automatic weather write into a serving tier until the book serves it.

The weather book loads its pinned ``model_dir`` (weather_v2), not the registry's
``production`` or ``paper_active`` weather row, and it cannot serve a promoted θ at all
until RSI S3. So once weather is live-gated, a live PASS followed by a canary win would
promote a θ the book never trades: the registry would name one model while another
trades (panel ruling 2026-09-26, GLM/Kimi CRITICAL). While
``domains.weather.serving.SERVES_REGISTRY_PRODUCTION`` is False the autopilot HOLDS at
every serving-tier write, archives the verdict with the hold, and warns.

Driven through the real ``canary_check`` and ``run_once``. Each non-control test fails
at a0876d413: there, a weather live PASS advances the θ to paper_active.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

import sibyl.autopilot.retrain_loop as rl
from sibyl.autopilot.retrain_loop import canary_check, run_once
from sibyl.domains.weather import serving
from sibyl.models.registry import ModelRegistry

from .test_canary_mandatory_no_live_gate import (
    _beats,
    _cfg,
    _entry,
    _RecordingLiveFn,
    _Spy,
    _trainer,
)

INTERLOCK = "WEATHER SERVING INTERLOCK (RSI S3 not deployed)"


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    return ModelRegistry(path=tmp_path / "registry.json", backend="json")


@pytest.fixture(autouse=True)
def _audit_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No audit write outside tmp_path (#2328), as the sibling suite enforces."""
    real = rl._append_audit

    def guarded(path, event):  # noqa: ANN001, ANN202
        assert tmp_path.resolve() in Path(path).resolve().parents, path
        return real(path, event)

    monkeypatch.setattr(rl, "_append_audit", guarded)


def _weather(registry: ModelRegistry, root: Path, *, tier: str, with_prod: bool = True) -> None:
    if with_prod:
        registry.register(_entry("weather_v2", "weather", 2, root, status="production"))
    registry.register(_entry("weather_blend_x", "weather", 1, root, status=tier, age_weeks=5))


def test_the_capability_is_off_until_rsi_s3() -> None:
    assert serving.SERVES_REGISTRY_PRODUCTION is False
    assert rl._weather_serving_interlock("weather").startswith(INTERLOCK)
    assert "will keep trading weather_v2" in rl._weather_serving_interlock("weather")
    assert rl._weather_serving_interlock("crypto") is None


@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_a_live_pass_does_not_advance_a_weather_shadow(
    registry: ModelRegistry, tmp_path: Path, mode: str
) -> None:
    """Edge A: a shadow whose live confirm PASSES would advance to paper_active."""
    _weather(registry, tmp_path, tier="shadow_production")
    spy = _Spy(registry)
    result = canary_check(
        "weather",
        _cfg(tmp_path, mode),
        registry,
        metric_lookup=_beats("weather_blend_x"),
        live_confirmation_fn=_RecordingLiveFn(),
    )
    assert result["decision"] == "hold", result
    assert spy.calls == []
    assert registry.get("weather_blend_x").status == "shadow_production"
    assert "NOT advanced to paper_active" in result["reason"] and INTERLOCK in result["reason"]
    # The verdict is archived with the hold, not discarded.
    assert result["live_confirmation"]["passed"] is True


@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_a_canary_win_with_a_live_pass_does_not_promote_a_weather_paper_active(
    registry: ModelRegistry, tmp_path: Path, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    """The final production write: canary and live gate both say promote."""
    _weather(registry, tmp_path, tier="paper_active")
    spy = _Spy(registry)
    with caplog.at_level(logging.WARNING, logger="sibyl.autopilot.retrain_loop"):
        result = canary_check(
            "weather",
            _cfg(tmp_path, mode),
            registry,
            metric_lookup=_beats("weather_blend_x"),
            live_confirmation_fn=_RecordingLiveFn(),
        )
    assert result["decision"] == "hold", result
    assert spy.to("production") == []
    assert registry.get_production("weather").model_id == "weather_v2"
    assert result["reason"].endswith(rl._weather_serving_interlock("weather"))
    assert any(INTERLOCK in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


def test_an_empty_weather_production_slot_is_not_filled(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    _weather(registry, tmp_path, tier="shadow_production", with_prod=False)
    spy = _Spy(registry)
    result = canary_check(
        "weather",
        _cfg(tmp_path, "advisory"),
        registry,
        metric_lookup=_beats("weather_blend_x"),
        live_confirmation_fn=_RecordingLiveFn(),
    )
    assert result["decision"] == "hold", result
    assert spy.calls == [] and registry.get_production("weather") is None
    assert INTERLOCK in result["reason"]


def test_run_once_does_not_register_a_weather_candidate_as_production(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    spy = _Spy(registry)
    outcome = run_once(
        "weather",
        _cfg(tmp_path, "advisory"),
        registry,
        train_runner=_trainer(registry, tmp_path, "weather_v99", "weather"),
        backtest_runner=lambda *_: {"ic": 0.1, "sharpe": 1.0, "hit_rate": 0.55},
    )
    assert outcome.decision == "no_production_held", outcome
    assert spy.calls == [] and registry.get_production("weather") is None
    assert INTERLOCK in outcome.reason


def test_with_the_capability_on_the_same_live_pass_advances(
    registry: ModelRegistry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The interlock is the ONLY thing holding: with the capability on (what RSI S3's PR
    sets), the same live PASS advances the shadow to paper_active. Not a control: at
    a0876d413 weather is not live-gated, so no PASS reaches Edge A at all."""
    monkeypatch.setattr(serving, "SERVES_REGISTRY_PRODUCTION", True)
    _weather(registry, tmp_path, tier="shadow_production")
    result = canary_check(
        "weather",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=_beats("weather_blend_x"),
        live_confirmation_fn=_RecordingLiveFn(),
    )
    assert result["decision"] == "paper_active_advanced", result
    assert registry.get("weather_blend_x").status == "paper_active"


def test_control_another_domain_is_untouched(registry: ModelRegistry, tmp_path: Path) -> None:
    """CONTROL (passes before and after): the interlock names weather only."""
    registry.register(_entry("crypto_v16b", "crypto", 16, tmp_path, status="production"))
    registry.register(
        _entry("crypto_x", "crypto", 1, tmp_path, status="shadow_production", age_weeks=5)
    )
    result = canary_check(
        "crypto",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=_beats("crypto_x"),
        live_confirmation_fn=_RecordingLiveFn(),
    )
    assert result["decision"] == "paper_active_advanced", result
