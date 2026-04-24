"""Smoke tests for scripts/directional_converter_stress.py.

Runs a tiny (10-case) stress sweep against the real DirectionalConverter
and verifies the JSONL output has the expected structure. Skips if the
DirectionalConverter import fails.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "scripts" / "directional_converter_stress.py"


def _load_script_module():
    spec = importlib.util.spec_from_file_location(
        "directional_converter_stress", _SCRIPT
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["directional_converter_stress"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_converter_stress_end_to_end(tmp_path: Path) -> None:
    try:
        from sibyl.domains.crypto.directional_converter import DirectionalConverter  # noqa: F401
    except ImportError:
        pytest.skip("DirectionalConverter not importable")

    output = tmp_path / "directional_converter_stress.jsonl"

    mod = _load_script_module()
    result = mod.run(n_cases=15, seed=123, output_path=output)

    assert result["status"] == "ok"
    assert output.exists()

    lines = output.read_text().strip().split("\n")
    assert len(lines) >= 15 + 2  # header + 15 cases + summary

    # Header record -> stacker check
    header = json.loads(lines[0])
    assert header["record_type"] == "stacker_check"
    assert header["status"] in {"ok", "skipped", "failed"}

    # Body records
    case_records = [json.loads(ln) for ln in lines[1:-1]]
    assert all(r.get("record_type") == "case" for r in case_records)
    for r in case_records:
        assert "test_id" in r
        assert "passed" in r
        assert "probs_min" in r and "probs_max" in r
        # Probabilities must be valid cents range (no NaN/inf from converter)
        assert 0 <= r["probs_min"] <= 99
        assert 1 <= r["probs_max"] <= 100

    # Summary
    summary = json.loads(lines[-1])
    assert summary["record_type"] == "summary"
    assert summary["n_cases"] == 15
    assert summary["n_passed"] + summary["n_failed"] == 15


def test_graceful_missing_converter(tmp_path: Path, monkeypatch) -> None:
    """If DirectionalConverter cannot be imported, script exits cleanly."""
    mod = _load_script_module()
    monkeypatch.setattr(mod, "_try_import_converter", lambda: (None, None))
    output = tmp_path / "out.jsonl"
    result = mod.run(n_cases=5, seed=1, output_path=output)
    assert result["status"] == "no_converter"
