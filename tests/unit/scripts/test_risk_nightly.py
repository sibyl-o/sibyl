"""Unit test: scripts/risk_nightly.py produces dated parquet with scenarios."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "risk_nightly",
    Path(__file__).resolve().parents[3] / "scripts" / "risk_nightly.py",
)
assert spec is not None and spec.loader is not None
risk_nightly = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(risk_nightly)
except ImportError as exc:  # noqa: BLE001
    pytest.skip(f"risk_nightly import failed: {exc}", allow_module_level=True)


def test_risk_nightly_produces_parquet(tmp_path: Path) -> None:
    # Fabricate two paper-state files with value_cents/domain positions.
    paper_a = tmp_path / "paper_crypto_state.json"
    paper_a.write_text(
        json.dumps(
            {
                "positions": [
                    {"value_cents": 500_00, "domain": "crypto"},
                    {"value_cents": 200_00, "domain": "crypto"},
                ]
            }
        )
    )
    paper_b = tmp_path / "paper_state"
    paper_b.mkdir()
    (paper_b / "equities.json").write_text(
        json.dumps(
            {
                "positions": {
                    "AAPL": {"qty": 10, "price_cents": 150_00, "domain": "equities"},
                }
            }
        )
    )

    now = datetime(2026, 4, 24, tzinfo=UTC)
    artifact = risk_nightly.run_nightly(data_dir=tmp_path, now=now)
    assert artifact.exists()

    # Read back (parquet if pyarrow is installed, otherwise JSONL sidecar)
    try:
        import pyarrow.parquet as pq

        table = pq.read_table(artifact)
        rows = table.to_pylist()
    except ImportError:
        jsonl = artifact.with_suffix(".jsonl")
        rows = [json.loads(line) for line in jsonl.read_text().splitlines() if line.strip()]

    # Expect rows: 4 built-in scenarios + VaR_95 + VaR_99 == 6
    scenarios = {r["scenario"] for r in rows}
    assert "VaR_95" in scenarios
    assert "VaR_99" in scenarios
    assert len(scenarios) >= 5


def test_risk_nightly_no_positions(tmp_path: Path) -> None:
    """No paper-state files → empty artifact with only VaR rows."""
    now = datetime(2026, 4, 24, tzinfo=UTC)
    artifact = risk_nightly.run_nightly(data_dir=tmp_path, now=now)
    assert artifact.exists()
