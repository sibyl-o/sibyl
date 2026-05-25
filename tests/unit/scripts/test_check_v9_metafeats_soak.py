"""Tests for the equities_v9_metafeats soak-gate enforcement script
(F2 / #44 follow-up)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_v9_metafeats_soak.py"


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("check_v9_metafeats_soak", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_v9_metafeats_soak"] = module
    spec.loader.exec_module(module)
    return module


def _write_metrics(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    return path


# ── Warming-up: too little data ─────────────────────────────────────


def test_missing_metrics_file_returns_warming(gate, tmp_path):
    path = tmp_path / "absent.json"
    rc = gate.main(["--metrics", str(path)])
    assert rc == 1


def test_below_min_window_returns_warming(gate, tmp_path):
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.9,
            "realized_hit_rate": 0.8,
            "realized_rank_ic": 0.15,
            "window_days": 14,  # < default 28
        },
    )
    rc = gate.main(["--metrics", str(path)])
    assert rc == 1


# ── Ready to promote: all metrics pass, window satisfied ────────────


def test_all_pass_returns_ready(gate, tmp_path, capsys):
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.90,
            "realized_hit_rate": 0.82,
            "realized_rank_ic": 0.16,
            "window_days": 28,
        },
    )
    rc = gate.main(["--metrics", str(path)])
    assert rc == 4
    body = json.loads(capsys.readouterr().out.strip())
    assert body["status"] == "ready_to_promote"
    assert body["hard_fails"] == []
    assert body["borderlines"] == []


# ── Hard reject: each kill-switch ──────────────────────────────────


def test_ir_below_threshold_rejects(gate, tmp_path, capsys):
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.50,  # < min_ir=0.70
            "realized_hit_rate": 0.82,
            "realized_rank_ic": 0.16,
            "window_days": 28,
        },
    )
    rc = gate.main(["--metrics", str(path)])
    assert rc == 2
    body = json.loads(capsys.readouterr().out.strip())
    assert body["status"] == "reject"
    assert any(f["metric"] == "realized_ir" for f in body["hard_fails"])


def test_hit_rate_below_threshold_rejects(gate, tmp_path, capsys):
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.90,
            "realized_hit_rate": 0.70,  # < min_hit_rate=0.75
            "realized_rank_ic": 0.16,
            "window_days": 28,
        },
    )
    rc = gate.main(["--metrics", str(path)])
    assert rc == 2
    body = json.loads(capsys.readouterr().out.strip())
    assert any(f["metric"] == "realized_hit_rate" for f in body["hard_fails"])


def test_rank_ic_below_v7_rejects(gate, tmp_path, capsys):
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.90,
            "realized_hit_rate": 0.82,
            "realized_rank_ic": 0.10,  # < v7's 0.1391
            "window_days": 28,
        },
    )
    rc = gate.main(["--metrics", str(path)])
    assert rc == 2
    body = json.loads(capsys.readouterr().out.strip())
    assert any(f["metric"] == "realized_rank_ic" for f in body["hard_fails"])


def test_multiple_failures_listed(gate, tmp_path, capsys):
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.50,
            "realized_hit_rate": 0.60,
            "realized_rank_ic": 0.10,
            "window_days": 28,
        },
    )
    rc = gate.main(["--metrics", str(path)])
    assert rc == 2
    body = json.loads(capsys.readouterr().out.strip())
    assert len(body["hard_fails"]) == 3


# ── Borderline: within margin of cut → extend soak ──────────────────


def test_borderline_just_above_threshold_extends(gate, tmp_path, capsys):
    """IR at 0.71 is 1.4% above the 0.70 cut → within 5% margin → borderline.
    Borderline band is [threshold, threshold * (1 + margin_pct)]."""
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.71,  # band 0.70..0.735 → borderline
            "realized_hit_rate": 0.82,
            "realized_rank_ic": 0.16,
            "window_days": 28,
        },
    )
    rc = gate.main(["--metrics", str(path)])
    assert rc == 3
    body = json.loads(capsys.readouterr().out.strip())
    assert body["status"] == "borderline"
    assert any(b["metric"] == "realized_ir" for b in body["borderlines"])


def test_borderline_promotes_when_clear_of_band(gate, tmp_path, capsys):
    """IR at 0.80 is 14% above 0.70 — outside borderline band → ready."""
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.80,
            "realized_hit_rate": 0.82,
            "realized_rank_ic": 0.16,
            "window_days": 28,
        },
    )
    rc = gate.main(["--metrics", str(path)])
    assert rc == 4


def test_custom_thresholds_honored(gate, tmp_path):
    """Operator can pass tighter thresholds for a more conservative gate."""
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.85,
            "realized_hit_rate": 0.82,
            "realized_rank_ic": 0.16,
            "window_days": 28,
        },
    )
    # Default thresholds (0.70 IR) → pass
    assert gate.main(["--metrics", str(path)]) == 4
    # Tightened IR threshold (0.90) → reject
    assert gate.main(["--metrics", str(path), "--min-ir", "0.90"]) == 2


# ── Missing fields after warm-up → reject (metrics pipeline broken) ─


def test_missing_realized_ir_after_warmup_rejects(gate, tmp_path, capsys):
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            # realized_ir absent
            "realized_hit_rate": 0.82,
            "realized_rank_ic": 0.16,
            "window_days": 28,
        },
    )
    rc = gate.main(["--metrics", str(path)])
    assert rc == 2
    body = json.loads(capsys.readouterr().out.strip())
    assert body["status"] == "reject"
    assert "missing metrics" in body["reason"]


# ── Output shape ────────────────────────────────────────────────────


def test_output_is_one_json_line(gate, tmp_path, capsys):
    """Downstream consumers (cron, chatops) parse stdout as one JSON
    object. Multi-line output would break them."""
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.9,
            "realized_hit_rate": 0.82,
            "realized_rank_ic": 0.16,
            "window_days": 28,
        },
    )
    gate.main(["--metrics", str(path)])
    out = capsys.readouterr().out.strip()
    # Exactly one line
    assert "\n" not in out
    # Valid JSON
    json.loads(out)


def test_output_includes_model_id_and_checked_at(gate, tmp_path, capsys):
    path = _write_metrics(
        tmp_path / "soak.json",
        {
            "realized_ir": 0.9,
            "realized_hit_rate": 0.82,
            "realized_rank_ic": 0.16,
            "window_days": 28,
        },
    )
    gate.main(["--metrics", str(path), "--model-id", "equities_v9_metafeats_2026-05-25"])
    body = json.loads(capsys.readouterr().out.strip())
    assert body["model_id"] == "equities_v9_metafeats_2026-05-25"
    assert "checked_at" in body
