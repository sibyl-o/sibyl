"""Economics feature_schema emit script + predictor wiring.

Economics is the only domain without a Python trainer (Bayesian-only, R/Stan).
Schema is emitted via ``scripts/emit_economics_feature_schema.py``; predictor
loads it best-effort in ``__init__``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
_SCRIPT = REPO_ROOT / "scripts" / "emit_economics_feature_schema.py"


def test_emit_script_writes_schema(tmp_path: Path):
    """The CLI script writes a schema with the canonical extractor feature list."""
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "--model-dir", str(tmp_path)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    schema_path = tmp_path / "feature_schema.json"
    assert schema_path.is_file()
    data = json.loads(schema_path.read_text())
    assert data["schema_version"] == 1
    assert data["model_version"] == "bayesian-v3"
    assert len(data["features"]) > 50  # extractor ships 83 features today
    # nullable=True policy matches the extractor's "every key present, NaN
    # when missing" contract.
    assert all(f["nullable"] for f in data["features"])


def test_emit_script_check_mode_passes_on_fresh_write(tmp_path: Path):
    # First write the schema.
    subprocess.run(
        [sys.executable, str(_SCRIPT), "--model-dir", str(tmp_path)],
        check=True,
    )
    # Then verify --check finds no drift.
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "--model-dir", str(tmp_path), "--check"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + "\n" + result.stderr


def test_emit_script_check_mode_detects_drift(tmp_path: Path):
    # Write a schema with the wrong feature list.
    (tmp_path / "feature_schema.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "model_id": tmp_path.name,
                "model_version": "bayesian-v3",
                "features": [{"name": "wrong_feature", "dtype": "float", "nullable": True}],
            }
        )
    )
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "--model-dir", str(tmp_path), "--check"],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "DRIFT" in result.stdout


def test_economics_predictor_init_has_schema_attrs(tmp_path: Path):
    """Predictor __init__ now exposes _feature_schema + _schema_warn_seen."""
    from sibyl.domains.economics.model import EconomicsPredictionModel

    m = EconomicsPredictionModel(str(tmp_path))
    assert hasattr(m, "_feature_schema")
    # tmp_path has no feature_schema.json → None loaded.
    assert m._feature_schema is None
    assert hasattr(m, "_schema_warn_seen")
    assert m._schema_warn_seen == set()


def test_economics_predictor_loads_schema_when_present(tmp_path: Path):
    """If feature_schema.json exists in model_dir, predictor loads it."""
    subprocess.run(
        [sys.executable, str(_SCRIPT), "--model-dir", str(tmp_path)],
        check=True,
    )
    from sibyl.domains.economics.model import EconomicsPredictionModel

    m = EconomicsPredictionModel(str(tmp_path))
    assert m._feature_schema is not None
    assert "fed_funds_rate" in m._feature_schema.feature_names()
