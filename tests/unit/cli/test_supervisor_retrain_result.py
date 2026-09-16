"""Operator output preserves registry, restart and loaded-model distinctions."""

import io
from unittest.mock import patch

import pytest
from rich.console import Console

from sibyl.cli import supervisor_cli
from sibyl.models.registry import ModelRegistry
from sibyl.supervisor.config import SupervisorConfig
from sibyl.supervisor.retrainer import SupervisorRetrainer


def render(result):
    stream = io.StringIO()
    with (
        patch.object(supervisor_cli, "_load_supervisor_config", return_value=SupervisorConfig()),
        patch.object(SupervisorRetrainer, "process_queue", return_value=result),
        patch.object(supervisor_cli, "console", Console(file=stream, width=200, color_system=None)),
    ):
        supervisor_cli.retrain_impl(dry_run=False)
    return stream.getvalue()


def test_real_staging_result_explains_gate_and_candidate(tmp_path):
    result = SupervisorRetrainer(SupervisorConfig(dry_run=False))._deploy_model(
        "weather",
        tmp_path / "candidate",
        {},
        ModelRegistry(path=tmp_path / "registry.json", backend="json"),
    )
    output = render({**result, "domain": "weather"})
    assert result["reason"] in output
    assert result["model_id"] in output
    assert "Staged" in output
    assert "Loaded model: unconfirmed" in output


@pytest.mark.parametrize("restart", [None, {"status": "failed", "reason": "unit unavailable"}])
def test_promoted_does_not_imply_loaded_weights(restart):
    output = render(
        {
            "status": "promoted",
            "domain": "nfl",
            "model_id": "nfl_candidate",
            "reason": "sports gate passed",
            "serving_restart": restart,
            "serving_confirmed": False,
        }
    )
    assert "Promoted" in output
    assert "nfl_candidate" in output
    assert "sports gate passed" in output
    assert "Loaded model: unconfirmed" in output
    assert ("unit unavailable" if restart else "not reported") in output
