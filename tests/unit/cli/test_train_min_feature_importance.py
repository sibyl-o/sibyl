"""The `sibyl train nfl --min-feature-importance` flag binds and forwards.

The NFL v5 pruner sweep (docs/preregistration/2026-07-nfl-v5-sweep.md) varies
exactly this flag across the grid, so a silent regression in its binding or its
default would corrupt the sweep. This pins:
  1. the flag exists and its value reaches `train_impl`,
  2. the default is unchanged at 0.005 (0 disables pruning — an exact
     feature-allowlist pin, e.g. the ADR-024 LF-v4 rebaseline).
"""

from __future__ import annotations

from typer.testing import CliRunner

from sibyl.cli import app

runner = CliRunner()


def _capture_train_impl(monkeypatch) -> dict:
    """Patch the lazily-imported train_impl so the `train` command is a no-op
    that records the kwargs it was called with."""
    captured: dict[str, object] = {}

    def _fake_train_impl(*args, **kwargs):
        captured.update(kwargs)

    from sibyl.cli import training as t

    monkeypatch.setattr(t, "train_impl", _fake_train_impl)
    return captured


def test_flag_value_forwarded(monkeypatch):
    captured = _capture_train_impl(monkeypatch)
    result = runner.invoke(app, ["train", "nfl", "--min-feature-importance", "0.002"])
    assert result.exit_code == 0, result.output
    assert captured["min_feature_importance"] == 0.002


def test_default_is_0005(monkeypatch):
    captured = _capture_train_impl(monkeypatch)
    result = runner.invoke(app, ["train", "nfl"])
    assert result.exit_code == 0, result.output
    # default must stay 0.005 — the LF-v4 exact-pin path relies on it
    assert captured["min_feature_importance"] == 0.005


def test_zero_disables_pruning(monkeypatch):
    captured = _capture_train_impl(monkeypatch)
    result = runner.invoke(app, ["train", "nfl", "--min-feature-importance", "0"])
    assert result.exit_code == 0, result.output
    assert captured["min_feature_importance"] == 0.0
