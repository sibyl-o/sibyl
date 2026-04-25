"""Tests for scripts/equities_v8c_canary_decision.py.

Three canonical scenarios:
  1. PROMOTE — v8c beats v7 on 2+ metrics, no >10% regression
  2. REJECT  — v8c regresses >10% on at least one metric
  3. INSUFFICIENT_DATA — soak parquet missing or empty

Also verifies:
  - The date guard refuses early runs without --force
  - The autopilot canary subprocess is invoked (via mock) on promote
  - A markdown decision doc is always written
  - An audit-trail JSONL entry is always appended
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pandas as pd
import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parents[3] / "scripts"


@pytest.fixture
def canary_module():
    path = _SCRIPTS_DIR / "equities_v8c_canary_decision.py"
    spec = importlib.util.spec_from_file_location("equities_v8c_canary_decision", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["equities_v8c_canary_decision"] = mod
    spec.loader.exec_module(mod)
    try:
        yield mod
    finally:
        sys.modules.pop("equities_v8c_canary_decision", None)


# ---------------------------------------------------- parquet synth helpers


def _synth_soak_parquet(
    path: Path,
    *,
    v7_metrics: dict[str, float],
    v8c_metrics: dict[str, float],
    n_days: int = 7,
) -> None:
    """Build a minimal soak parquet with identical rows per day."""
    rows = []
    base = date(2026, 5, 14)
    for i in range(n_days):
        day = base.toordinal() + i
        as_of = date.fromordinal(day).isoformat()
        rows.append(
            {
                "as_of": as_of,
                "variant": "equities_baseline",
                "window_days": 14,
                "n_fills": 30,
                "rank_ic": v7_metrics["rank_ic"],
                "sharpe": v7_metrics["sharpe"],
                "hit_rate": v7_metrics["hit_rate"],
            }
        )
        rows.append(
            {
                "as_of": as_of,
                "variant": "equities_v8c_shadow",
                "window_days": 14,
                "n_fills": 30,
                "rank_ic": v8c_metrics["rank_ic"],
                "sharpe": v8c_metrics["sharpe"],
                "hit_rate": v8c_metrics["hit_rate"],
            }
        )
    pd.DataFrame(rows).to_parquet(path, index=False)


# ---------------------------------------------------------- date guard


def test_date_guard_refuses_early_without_force(tmp_path, canary_module):
    parquet = tmp_path / "soak.parquet"
    decisions = tmp_path / "decisions.jsonl"
    doc_dir = tmp_path / "docs"

    with pytest.raises(RuntimeError, match="before soak end"):
        canary_module.run(
            today=date(2026, 5, 10),
            parquet_path=parquet,
            decisions_path=decisions,
            doc_dir=doc_dir,
            force=False,
        )


def test_date_guard_allows_force(tmp_path, canary_module):
    parquet = tmp_path / "soak.parquet"
    decisions = tmp_path / "decisions.jsonl"
    doc_dir = tmp_path / "docs"

    # No parquet → insufficient_data, but the call must NOT raise
    summary = canary_module.run(
        today=date(2026, 5, 10),
        parquet_path=parquet,
        decisions_path=decisions,
        doc_dir=doc_dir,
        force=True,
    )
    assert summary["decision"] == "insufficient_data"


# ------------------------------------------------------ evaluate_soak logic


def test_evaluate_soak_promote(canary_module, tmp_path):
    parquet = tmp_path / "soak.parquet"
    _synth_soak_parquet(
        parquet,
        v7_metrics={"rank_ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
        v8c_metrics={"rank_ic": 0.13, "sharpe": 1.2, "hit_rate": 0.58},
    )
    df = pd.read_parquet(parquet)
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "promote"
    # All three metrics should count as wins
    assert set(result["wins"]) == {"rank_ic", "sharpe", "hit_rate"}
    assert result["losses"] == []


def test_evaluate_soak_reject_on_regression(canary_module, tmp_path):
    parquet = tmp_path / "soak.parquet"
    # v8c beats on rank_ic but regresses >10% on sharpe
    _synth_soak_parquet(
        parquet,
        v7_metrics={"rank_ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
        v8c_metrics={"rank_ic": 0.11, "sharpe": 0.80, "hit_rate": 0.56},
    )
    df = pd.read_parquet(parquet)
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "reject"
    assert "sharpe" in result["losses"]


def test_evaluate_soak_reject_insufficient_wins(canary_module, tmp_path):
    parquet = tmp_path / "soak.parquet"
    _synth_soak_parquet(
        parquet,
        v7_metrics={"rank_ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
        v8c_metrics={"rank_ic": 0.11, "sharpe": 0.95, "hit_rate": 0.54},
    )
    df = pd.read_parquet(parquet)
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "reject"
    # Only rank_ic is a win (1/3), below threshold of 2
    assert result["wins"] == ["rank_ic"]


def test_evaluate_soak_insufficient_data(canary_module, tmp_path):
    parquet = tmp_path / "empty.parquet"
    # Missing variant rows
    pd.DataFrame(
        [
            {
                "as_of": "2026-05-14",
                "variant": "equities_baseline",
                "window_days": 14,
                "n_fills": 30,
                "rank_ic": 0.1,
                "sharpe": 1.0,
                "hit_rate": 0.55,
            }
        ]
    ).to_parquet(parquet, index=False)
    df = pd.read_parquet(parquet)
    result = canary_module.evaluate_soak(df)
    assert result["decision"] == "insufficient_data"
    assert "equities_v8c_shadow" in result["reason"]


# ------------------------------------------------------ end-to-end scenarios


def test_run_promote_invokes_autopilot_canary(tmp_path, canary_module):
    parquet = tmp_path / "soak.parquet"
    decisions = tmp_path / "decisions.jsonl"
    doc_dir = tmp_path / "docs"
    _synth_soak_parquet(
        parquet,
        v7_metrics={"rank_ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
        v8c_metrics={"rank_ic": 0.13, "sharpe": 1.2, "hit_rate": 0.58},
    )

    calls: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        calls.append(cmd)
        return MagicMock(returncode=0, stdout="promoted", stderr="")

    summary = canary_module.run(
        today=date(2026, 5, 21),
        parquet_path=parquet,
        decisions_path=decisions,
        doc_dir=doc_dir,
        force=False,
        dry_run=False,
        subprocess_runner=fake_runner,
    )

    assert summary["decision"] == "promote"
    # Markdown doc exists
    doc_path = Path(summary["doc_path"])
    assert doc_path.exists()
    assert "PROMOTE" in doc_path.read_text().upper()
    # JSONL audit entry appended
    assert decisions.exists()
    rec = json.loads(decisions.read_text().strip().splitlines()[-1])
    assert rec["decision"] == "PROMOTE"
    # autopilot canary was invoked
    assert any("autopilot" in c and "canary" in c and "equities" in " ".join(c) for c in calls), (
        f"expected autopilot canary invocation, got: {calls}"
    )


def test_run_reject_does_not_invoke_autopilot(tmp_path, canary_module, monkeypatch):
    parquet = tmp_path / "soak.parquet"
    decisions = tmp_path / "decisions.jsonl"
    doc_dir = tmp_path / "docs"
    _synth_soak_parquet(
        parquet,
        v7_metrics={"rank_ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
        v8c_metrics={"rank_ic": 0.11, "sharpe": 0.80, "hit_rate": 0.56},
    )

    # Stub shadow-id resolution so the deprecate path is exercised
    monkeypatch.setattr(canary_module, "_resolve_shadow_id", lambda: "equities_v8c")

    calls: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        calls.append(cmd)
        return MagicMock(returncode=0, stdout="deprecated", stderr="")

    summary = canary_module.run(
        today=date(2026, 5, 21),
        parquet_path=parquet,
        decisions_path=decisions,
        doc_dir=doc_dir,
        force=False,
        dry_run=False,
        subprocess_runner=fake_runner,
    )

    assert summary["decision"] == "reject"
    # Ensure we did NOT invoke autopilot canary
    assert not any("autopilot" in c for c in calls)
    # Did invoke model deprecate
    assert any("model" in c and "deprecate" in c and "equities_v8c" in c for c in calls), (
        f"expected deprecate invocation, got: {calls}"
    )


def test_run_insufficient_data(tmp_path, canary_module):
    parquet = tmp_path / "soak.parquet"
    decisions = tmp_path / "decisions.jsonl"
    doc_dir = tmp_path / "docs"

    # No parquet file at all
    summary = canary_module.run(
        today=date(2026, 5, 21),
        parquet_path=parquet,
        decisions_path=decisions,
        doc_dir=doc_dir,
        force=False,
        dry_run=False,
    )
    assert summary["decision"] == "insufficient_data"
    # Still writes doc + audit
    assert Path(summary["doc_path"]).exists()
    assert decisions.exists()


def test_run_honours_early_demoted_flag(tmp_path, canary_module):
    parquet = tmp_path / "soak.parquet"
    decisions = tmp_path / "decisions.jsonl"
    doc_dir = tmp_path / "docs"

    # Seed parquet with *promote-worthy* numbers — but also seed the
    # decisions JSONL with an early-stop trip.  The canary must honour
    # the earlier recommendation and NOT promote.
    _synth_soak_parquet(
        parquet,
        v7_metrics={"rank_ic": 0.10, "sharpe": 1.0, "hit_rate": 0.55},
        v8c_metrics={"rank_ic": 0.15, "sharpe": 1.4, "hit_rate": 0.60},
    )
    decisions.parent.mkdir(parents=True, exist_ok=True)
    decisions.write_text(
        json.dumps(
            {
                "as_of": "2026-05-10",
                "ts": datetime.now(UTC).isoformat(),
                "variant": "equities_v8c_shadow",
                "decision": "RECOMMENDED_DEMOTE",
                "reason": "rolling IC below 0.08",
                "source": "equities_v8c_soak_monitor",
            },
            sort_keys=True,
        )
        + "\n"
    )

    calls: list[list[str]] = []

    def fake_runner(cmd, **kwargs):
        calls.append(cmd)
        return MagicMock(returncode=0, stdout="", stderr="")

    summary = canary_module.run(
        today=date(2026, 5, 21),
        parquet_path=parquet,
        decisions_path=decisions,
        doc_dir=doc_dir,
        force=False,
        dry_run=True,  # prevent real deprecate
        subprocess_runner=fake_runner,
    )
    assert summary["decision"] == "reject"
    assert "early" in summary["reason"].lower()
    # autopilot canary NOT invoked because we rejected
    assert not any("autopilot" in c and "canary" in c for c in calls)
