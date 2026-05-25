"""Tests for the OCaml-shadow status probe (O1 #31)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_festina_ocaml_shadow_status.py"


@pytest.fixture(scope="module")
def probe():
    spec = importlib.util.spec_from_file_location("check_festina_ocaml_shadow_status", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_festina_ocaml_shadow_status"] = module
    spec.loader.exec_module(module)
    return module


def _write_deltas(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fp:
        for row in rows:
            fp.write(json.dumps(row) + "\n")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _hours_ago_iso(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


class TestIdleState:
    def test_missing_file_returns_idle(self, probe, tmp_path):
        deltas = tmp_path / "conviction_deltas.jsonl"
        rc = probe.main(["--deltas", str(deltas)])
        assert rc == 1

    def test_empty_file_returns_idle(self, probe, tmp_path):
        deltas = tmp_path / "conviction_deltas.jsonl"
        deltas.write_text("")
        rc = probe.main(["--deltas", str(deltas)])
        assert rc == 1

    def test_only_old_deltas_returns_idle(self, probe, tmp_path):
        deltas = tmp_path / "conviction_deltas.jsonl"
        _write_deltas(
            deltas,
            [
                {
                    "emitted_at": _hours_ago_iso(72),
                    "composite_prod": 0.50,
                    "composite_shadow": 0.51,
                }
            ],
        )
        rc = probe.main(["--deltas", str(deltas), "--window-hours", "48"])
        assert rc == 1


class TestHealthy:
    def test_recent_low_divergence_returns_healthy(self, probe, tmp_path, capsys):
        deltas = tmp_path / "conviction_deltas.jsonl"
        _write_deltas(
            deltas,
            [
                {
                    "emitted_at": _now_iso(),
                    "composite_prod": 0.50,
                    "composite_shadow": 0.51,
                },
                {
                    "emitted_at": _now_iso(),
                    "composite_prod": 0.30,
                    "composite_shadow": 0.32,
                },
            ],
        )
        rc = probe.main(["--deltas", str(deltas)])
        assert rc == 0
        out = capsys.readouterr().out.strip()
        body = json.loads(out)
        assert body["status"] == "healthy"
        assert body["n_recent"] == 2
        assert body["mean_abs_delta"] < 0.10


class TestDivergence:
    def test_high_mean_delta_returns_divergence(self, probe, tmp_path, capsys):
        deltas = tmp_path / "conviction_deltas.jsonl"
        _write_deltas(
            deltas,
            [
                {
                    "emitted_at": _now_iso(),
                    "composite_prod": 0.50,
                    "composite_shadow": 0.70,  # 0.20 delta
                },
                {
                    "emitted_at": _now_iso(),
                    "composite_prod": 0.30,
                    "composite_shadow": 0.50,  # 0.20 delta
                },
            ],
        )
        rc = probe.main(["--deltas", str(deltas)])
        assert rc == 2
        body = json.loads(capsys.readouterr().out.strip())
        assert body["status"] == "diverged"
        assert body["mean_abs_delta"] > 0.10
        assert body["n_diverged"] == 2  # both crossed 0.05 threshold

    def test_divergence_threshold_custom(self, probe, tmp_path, capsys):
        deltas = tmp_path / "conviction_deltas.jsonl"
        _write_deltas(
            deltas,
            [
                {
                    "emitted_at": _now_iso(),
                    "composite_prod": 0.50,
                    "composite_shadow": 0.55,  # 0.05 delta — below default 0.10
                }
            ],
        )
        # Default threshold (0.10) → healthy
        assert probe.main(["--deltas", str(deltas)]) == 0
        # Lowered threshold (0.04) → diverged
        assert probe.main(["--deltas", str(deltas), "--divergence-threshold", "0.04"]) == 2


class TestFailSoft:
    def test_malformed_json_lines_skipped(self, probe, tmp_path, capsys):
        deltas = tmp_path / "conviction_deltas.jsonl"
        deltas.parent.mkdir(parents=True, exist_ok=True)
        # mix one bad row, one good row
        with deltas.open("w") as fp:
            fp.write("not valid json\n")
            fp.write(
                json.dumps(
                    {
                        "emitted_at": _now_iso(),
                        "composite_prod": 0.50,
                        "composite_shadow": 0.51,
                    }
                )
                + "\n"
            )
        rc = probe.main(["--deltas", str(deltas)])
        # Bad line dropped, good line carried us to healthy
        assert rc == 0

    def test_missing_composite_fields_dropped(self, probe, tmp_path, capsys):
        deltas = tmp_path / "conviction_deltas.jsonl"
        _write_deltas(
            deltas,
            [
                {
                    "emitted_at": _now_iso(),
                    # missing composite_prod / composite_shadow
                    "ticker": "AAPL",
                }
            ],
        )
        rc = probe.main(["--deltas", str(deltas)])
        # Recent row exists but no usable diff → healthy with 0 diffs
        assert rc == 0
        body = json.loads(capsys.readouterr().out.strip())
        assert body["mean_abs_delta"] == 0.0

    def test_config_error_when_parent_dir_missing(self, probe, tmp_path, capsys):
        # parent dir doesn't exist at all
        deltas = tmp_path / "does_not_exist" / "conviction_deltas.jsonl"
        rc = probe.main(["--deltas", str(deltas)])
        assert rc == 3
        body = json.loads(capsys.readouterr().out.strip())
        assert body["status"] == "config_error"
