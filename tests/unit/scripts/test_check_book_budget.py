"""Tests for the book-allocation status probe (PR-6c / FU2)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO_ROOT / "scripts" / "check_book_budget.py"


@pytest.fixture(scope="module")
def probe():
    spec = importlib.util.spec_from_file_location("check_book_budget", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_book_budget"] = module
    spec.loader.exec_module(module)
    return module


def _write(path: Path, body: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))


def _fresh_iso() -> str:
    return datetime.now(UTC).isoformat()


def _hours_ago_iso(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).isoformat()


# ── absent (exit 3) ──────────────────────────────────────────────────


def test_missing_file_returns_absent(probe, tmp_path, capsys):
    rc = probe.main(["--path", str(tmp_path / "nope.json")])
    assert rc == 3
    body = json.loads(capsys.readouterr().out.strip())
    assert body["status"] == "absent"


def test_empty_domains_returns_absent(probe, tmp_path):
    p = tmp_path / "book_allocation.json"
    _write(p, {"updated_at": _fresh_iso(), "domains": {}})
    assert probe.main(["--path", str(p)]) == 3


def test_malformed_json_returns_absent(probe, tmp_path):
    p = tmp_path / "book_allocation.json"
    p.write_text("{not valid json")
    assert probe.main(["--path", str(p)]) == 3


# ── stale (exit 2) ───────────────────────────────────────────────────


def test_old_updated_at_returns_stale(probe, tmp_path, capsys):
    p = tmp_path / "book_allocation.json"
    _write(
        p,
        {
            "updated_at": _hours_ago_iso(72),  # > default 24h
            "domains": {"equities": {"weight": 0.7, "bankroll_cents": 700_000}},
        },
    )
    rc = probe.main(["--path", str(p)])
    assert rc == 2
    body = json.loads(capsys.readouterr().out.strip())
    assert body["status"] == "stale"
    assert body["age_hours"] > 24


def test_custom_max_age(probe, tmp_path):
    """Operator can tune the freshness threshold."""
    p = tmp_path / "book_allocation.json"
    _write(
        p,
        {
            "updated_at": _hours_ago_iso(6),
            "domains": {"equities": {"weight": 0.7, "bankroll_cents": 700_000}},
        },
    )
    # Default 24h → fresh
    assert probe.main(["--path", str(p)]) == 1  # base_only (no bias applied)
    # 4h threshold → stale
    assert probe.main(["--path", str(p), "--max-age-hours", "4"]) == 2


# ── base_only (exit 1) ───────────────────────────────────────────────


def test_no_bias_applied_returns_base_only(probe, tmp_path, capsys):
    """Fresh artifact but no book_bias_applied → kill-switch fired."""
    p = tmp_path / "book_allocation.json"
    _write(
        p,
        {
            "updated_at": _fresh_iso(),
            "domains": {
                "equities": {"weight": 0.7, "bankroll_cents": 700_000},
                "futures": {"weight": 0.3, "bankroll_cents": 300_000},
            },
            "book_bias_applied": None,
        },
    )
    rc = probe.main(["--path", str(p)])
    assert rc == 1
    body = json.loads(capsys.readouterr().out.strip())
    assert body["status"] == "base_only"


def test_bias_declined_returns_base_only(probe, tmp_path, capsys):
    """biased=False (ES missing or sign disagreement) → base_only."""
    p = tmp_path / "book_allocation.json"
    _write(
        p,
        {
            "updated_at": _fresh_iso(),
            "domains": {
                "equities": {"weight": 0.7, "bankroll_cents": 700_000},
                "futures": {"weight": 0.3, "bankroll_cents": 300_000},
            },
            "book_bias_applied": {
                "biased": False,
                "reason": "es_artifact_missing",
                "futures_share": 0.30,
                "base": 0.30,
            },
        },
    )
    rc = probe.main(["--path", str(p)])
    assert rc == 1
    body = json.loads(capsys.readouterr().out.strip())
    assert body["status"] == "base_only"
    assert body["book_bias_applied"]["reason"] == "es_artifact_missing"


# ── biased (exit 0) ──────────────────────────────────────────────────


def test_bias_active_returns_zero(probe, tmp_path, capsys):
    p = tmp_path / "book_allocation.json"
    _write(
        p,
        {
            "updated_at": _fresh_iso(),
            "domains": {
                "equities": {"weight": 0.75, "bankroll_cents": 750_000},
                "futures": {"weight": 0.25, "bankroll_cents": 250_000},
            },
            "book_bias_applied": {
                "biased": True,
                "reason": "stress_detected",
                "futures_share": 0.25,
                "base": 0.30,
                "es_mean": -0.15,
                "sign_agreement": True,
            },
        },
    )
    rc = probe.main(["--path", str(p)])
    assert rc == 0
    body = json.loads(capsys.readouterr().out.strip())
    assert body["status"] == "biased"
    assert body["book_bias_applied"]["reason"] == "stress_detected"


# ── output shape ─────────────────────────────────────────────────────


def test_output_is_one_json_line(probe, tmp_path, capsys):
    p = tmp_path / "book_allocation.json"
    _write(
        p,
        {
            "updated_at": _fresh_iso(),
            "domains": {"equities": {"weight": 0.7, "bankroll_cents": 700_000}},
        },
    )
    probe.main(["--path", str(p)])
    out = capsys.readouterr().out.strip()
    assert "\n" not in out
    parsed = json.loads(out)
    assert "path" in parsed
    assert "checked_at" in parsed
