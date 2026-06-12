"""Tests for the ``scripts/backtest_sweep.py`` CLI driver (OPS_TICKET #1284).

The nightly ``sibyl-backtest-sweep.service`` is fired by a timer that operators
``enable --now`` even though ``SIBYL_SWEEP_CONFIG`` is opt-in. Before the fix the
unit's inline ``/bin/bash`` guard treated an unset config as a hard error
(``exit 64``), so an enabled-but-unconfigured timer *failed every night* and
raised an OPS_TICKET. The CLI now resolves the config from the environment and a
new ``--skip-if-unset`` flag turns "nothing configured" into a clean exit 0.

These tests pin that contract:
  * ``--skip-if-unset`` + no config (arg/flag/env) → exit 0 (the timer path).
  * no config + no flag → exit 2 (manual/Prefect callers still get a usage error).
  * a config set but pointing at a missing file → exit 2 *even under the flag*
    (we forgive an *unset* config, never a *broken* one).
  * ``$SIBYL_SWEEP_CONFIG`` / ``$SIBYL_SWEEP_OUTPUT_DIR`` are honored as fallbacks.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "backtest_sweep.py"

_VALID_YAML = """\
name: t1284
backtester: walk_forward
grid:
  min_edge_cents: [2, 3]
"""


@pytest.fixture(scope="module")
def sweep_cli():
    spec = importlib.util.spec_from_file_location("sibyl_backtest_sweep_cli", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["sibyl_backtest_sweep_cli"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _clear_sweep_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop ambient sweep env so a dev ``.env`` cannot leak into assertions."""
    monkeypatch.delenv("SIBYL_SWEEP_CONFIG", raising=False)
    monkeypatch.delenv("SIBYL_SWEEP_OUTPUT_DIR", raising=False)


def _write_yaml(tmp_path: Path) -> Path:
    path = tmp_path / "sweep.yaml"
    path.write_text(_VALID_YAML, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# Clean-skip semantics (the OPS_TICKET #1284 regression)
# ---------------------------------------------------------------------------


def test_skip_if_unset_with_no_config_exits_zero(sweep_cli):
    """The nightly timer path: nothing configured → clean no-op, not a failure."""
    assert sweep_cli.main(["from-yaml", "--skip-if-unset"]) == 0


def test_no_config_without_skip_flag_exits_two(sweep_cli):
    """Manual/Prefect callers (no flag) still get a usage error, not a silent skip."""
    assert sweep_cli.main(["from-yaml"]) == 2


def test_missing_config_file_exits_two_even_with_skip(sweep_cli, monkeypatch, tmp_path):
    """A *set* config pointing at a missing file is a real misconfiguration: the
    --skip-if-unset escape forgives only an *unset* config, never a broken one."""
    monkeypatch.setenv("SIBYL_SWEEP_CONFIG", str(tmp_path / "does_not_exist.yaml"))
    assert sweep_cli.main(["from-yaml", "--skip-if-unset"]) == 2


# ---------------------------------------------------------------------------
# Environment-variable resolution (replaces the broken inline-bash wrapper)
# ---------------------------------------------------------------------------


def _patch_run_sweep(sweep_cli, monkeypatch) -> dict[str, Any]:
    """Replace the real (expensive) ``run_sweep`` with a capturing stub."""
    captured: dict[str, Any] = {}

    def _fake_run_sweep(configs, *, workers, output_dir, timeout_s):
        captured["configs"] = list(configs)
        captured["workers"] = workers
        captured["output_dir"] = output_dir
        captured["timeout_s"] = timeout_s
        return [SimpleNamespace(status="ok") for _ in configs]

    monkeypatch.setattr(sweep_cli, "run_sweep", _fake_run_sweep)
    return captured


def test_config_resolved_from_env(sweep_cli, monkeypatch, tmp_path):
    """With no positional/--config, the CLI reads $SIBYL_SWEEP_CONFIG."""
    yaml_path = _write_yaml(tmp_path)
    monkeypatch.setenv("SIBYL_SWEEP_CONFIG", str(yaml_path))
    captured = _patch_run_sweep(sweep_cli, monkeypatch)

    assert sweep_cli.main(["from-yaml", "--skip-if-unset"]) == 0
    # 2 grid cells → 2 configs handed to the runner, walk_forward backtester.
    assert len(captured["configs"]) == 2
    assert captured["configs"][0].backtester == "walk_forward"


def test_output_dir_resolved_from_env(sweep_cli, monkeypatch, tmp_path):
    """$SIBYL_SWEEP_OUTPUT_DIR overrides the YAML's output_dir (the override that
    the old ``${OUT_ARG}`` bash local silently dropped)."""
    yaml_path = _write_yaml(tmp_path)
    out_dir = tmp_path / "nightly_out"
    monkeypatch.setenv("SIBYL_SWEEP_CONFIG", str(yaml_path))
    monkeypatch.setenv("SIBYL_SWEEP_OUTPUT_DIR", str(out_dir))
    captured = _patch_run_sweep(sweep_cli, monkeypatch)

    assert sweep_cli.main(["from-yaml", "--skip-if-unset"]) == 0
    assert captured["output_dir"] == out_dir
    assert all(cfg.output_dir == out_dir for cfg in captured["configs"])


def test_cli_flag_beats_env_for_output_dir(sweep_cli, monkeypatch, tmp_path):
    """An explicit --output-dir wins over $SIBYL_SWEEP_OUTPUT_DIR."""
    yaml_path = _write_yaml(tmp_path)
    flag_dir = tmp_path / "from_flag"
    monkeypatch.setenv("SIBYL_SWEEP_CONFIG", str(yaml_path))
    monkeypatch.setenv("SIBYL_SWEEP_OUTPUT_DIR", str(tmp_path / "from_env"))
    captured = _patch_run_sweep(sweep_cli, monkeypatch)

    assert sweep_cli.main(["from-yaml", "--output-dir", str(flag_dir)]) == 0
    assert captured["output_dir"] == flag_dir


def test_positional_config_beats_env(sweep_cli, monkeypatch, tmp_path):
    """A positional CONFIG_YAML wins over $SIBYL_SWEEP_CONFIG (Prefect's path)."""
    yaml_path = _write_yaml(tmp_path)
    monkeypatch.setenv("SIBYL_SWEEP_CONFIG", str(tmp_path / "wrong.yaml"))
    captured = _patch_run_sweep(sweep_cli, monkeypatch)

    assert sweep_cli.main(["from-yaml", str(yaml_path)]) == 0
    assert len(captured["configs"]) == 2
