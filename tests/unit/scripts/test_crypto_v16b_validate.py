"""Smoke tests for scripts/crypto_v16b_validate.py.

Uses tiny synthetic crypto OHLCV data (20 rows) to verify the script runs
end-to-end and produces a parquet with the expected schema, plus a
markdown summary. Skips gracefully if heavy deps (pandas/pyarrow) are
unavailable.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "scripts" / "crypto_v16b_validate.py"


def _load_script_module():
    spec = importlib.util.spec_from_file_location("crypto_v16b_validate", _SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["crypto_v16b_validate"] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_synthetic_ohlcv(data_dir: Path, asset: str = "BTC", n: int = 20) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    dates = pd.date_range("2024-04-01", periods=n, freq="D", tz="UTC")
    prices = [50_000.0 + 100.0 * i + ((-1) ** i) * 250.0 for i in range(n)]
    df = pd.DataFrame(
        {
            "timestamp": dates,
            "open": prices,
            "high": [p * 1.01 for p in prices],
            "low": [p * 0.99 for p in prices],
            "close": prices,
            "volume": [1.0] * n,
        }
    )
    df.to_parquet(data_dir / f"{asset}_1d.parquet", index=False)


def test_script_end_to_end(tmp_path: Path) -> None:
    data_dir = tmp_path / "crypto"
    _write_synthetic_ohlcv(data_dir, "BTC", n=20)

    output_parquet = tmp_path / "validation" / "crypto_v16b_walkforward.parquet"
    md_dir = tmp_path / "decisions"

    mod = _load_script_module()
    result = mod.run(
        models=["v16b"],
        start_date="2024-04-01",
        end_date="2024-04-30",
        data_dir=str(data_dir),
        asset="BTC",
        window_days=5,
        step_days=3,
        output_parquet=output_parquet,
        output_md_dir=md_dir,
    )

    assert result["status"] == "ok"
    assert output_parquet.exists()

    df = pd.read_parquet(output_parquet)
    expected_cols = {
        "model",
        "window_start",
        "window_end",
        "n_obs",
        "ic",
        "sharpe",
        "max_dd_pct",
        "pbo",
        "hit_rate",
        "total_return_pct",
    }
    assert expected_cols.issubset(set(df.columns))

    md_files = list(md_dir.glob("crypto_v16b_validation_*.md"))
    assert md_files, "expected markdown summary to be written"
    body = md_files[0].read_text()
    assert "Crypto v16b Walk-Forward Validation" in body
    assert "Aggregate metrics" in body


def test_graceful_no_data(tmp_path: Path) -> None:
    # No parquet files in the data dir -> script returns status=no_data
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()

    mod = _load_script_module()
    result = mod.run(
        models=["v16b"],
        start_date="2024-04-01",
        end_date="2024-04-30",
        data_dir=str(empty_dir),
        asset="BTC",
        output_parquet=tmp_path / "out.parquet",
        output_md_dir=tmp_path / "decisions",
    )
    assert result["status"] == "no_data"
