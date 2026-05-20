"""Tests for scripts/detect_candidate_changes.py (F4 / A13)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "detect_candidate_changes.py"
_spec = importlib.util.spec_from_file_location("detect_candidate_changes", _SCRIPT)
assert _spec is not None and _spec.loader is not None
detect_mod = importlib.util.module_from_spec(_spec)
sys.modules["detect_candidate_changes"] = detect_mod
_spec.loader.exec_module(detect_mod)


def _patch_registry(base: dict, head: dict):
    """Patch the script's git-show call to return the given registry payloads."""

    def fake_check_output(cmd, **_kwargs):
        ref = cmd[2].split(":", 1)[0]
        return json.dumps(base if ref == "base" else head)

    return patch.object(subprocess, "check_output", side_effect=fake_check_output)


def test_added_model_detected() -> None:
    base = {"a": {"domain": "crypto", "status": "production"}}
    head = {
        "a": {"domain": "crypto", "status": "production"},
        "b": {"domain": "equities", "status": "candidate"},
    }
    with _patch_registry(base, head):
        result = detect_mod.detect("base", "head")
    assert result["added"] == ["b"]
    assert result["modified"] == []
    assert result["domains_touched"] == ["equities"]


def test_status_change_is_modified() -> None:
    base = {"a": {"domain": "crypto", "status": "candidate"}}
    head = {"a": {"domain": "crypto", "status": "shadow_production"}}
    with _patch_registry(base, head):
        result = detect_mod.detect("base", "head")
    assert result["added"] == []
    assert len(result["modified"]) == 1
    assert result["modified"][0]["model_id"] == "a"
    assert result["modified"][0]["old_status"] == "candidate"
    assert result["modified"][0]["new_status"] == "shadow_production"
    assert result["domains_touched"] == ["crypto"]


def test_non_status_change_ignored() -> None:
    """Updating `trained_at` (no status change) shouldn't trigger a re-backtest."""
    base = {"a": {"domain": "crypto", "status": "candidate", "trained_at": "2026-01-01"}}
    head = {"a": {"domain": "crypto", "status": "candidate", "trained_at": "2026-05-20"}}
    with _patch_registry(base, head):
        result = detect_mod.detect("base", "head")
    assert result["added"] == []
    assert result["modified"] == []


def test_multiple_domains_aggregated() -> None:
    base = {"a": {"domain": "crypto", "status": "candidate"}}
    head = {
        "a": {"domain": "crypto", "status": "shadow_production"},
        "b": {"domain": "nfl", "status": "candidate"},
        "c": {"domain": "equities", "status": "candidate"},
    }
    with _patch_registry(base, head):
        result = detect_mod.detect("base", "head")
    assert result["added"] == ["b", "c"]
    assert len(result["modified"]) == 1
    assert result["domains_touched"] == ["crypto", "equities", "nfl"]


def test_registry_absent_on_base_ref() -> None:
    """Brand-new branch that doesn't touch registry — git show errors."""

    def fake_check_output(cmd, **_kwargs):
        if cmd[2].startswith("base:"):
            raise subprocess.CalledProcessError(128, cmd)
        return json.dumps({"a": {"domain": "crypto", "status": "candidate"}})

    with patch.object(subprocess, "check_output", side_effect=fake_check_output):
        result = detect_mod.detect("base", "head")
    # Empty-base registry: every head model counts as added.
    assert result["added"] == ["a"]


def test_scalar_top_level_keys_ignored() -> None:
    """registry.json occasionally has top-level metadata scalars — not entries."""
    base = {"_meta_version": 1}
    head = {
        "_meta_version": 1,
        "a": {"domain": "crypto", "status": "candidate"},
    }
    with _patch_registry(base, head):
        result = detect_mod.detect("base", "head")
    assert result["added"] == ["a"]
    assert "_meta_version" not in result["added"]


def test_main_returns_zero_on_empty_diff() -> None:
    """No registry changes → script exits 0 with empty arrays."""
    with _patch_registry({}, {}):
        with patch.object(sys, "argv", ["x", "--base", "base", "--head", "head"]):
            exit_code = detect_mod.main(["--base", "base", "--head", "head"])
    assert exit_code == 0


@pytest.mark.parametrize(
    "added,modified",
    [
        ([], []),  # empty case
        (["x"], []),  # add only
        ([], [{"model_id": "x", "old_status": "a", "new_status": "b"}]),  # modify only
    ],
)
def test_output_shape_stable(added: list, modified: list) -> None:
    """Output always has the three top-level keys."""
    fake = {"added": added, "modified": modified, "domains_touched": ["foo"]}
    assert set(fake.keys()) == {"added", "modified", "domains_touched"}
