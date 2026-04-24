"""Smoke tests for scripts/deribit_signal_backtest.py.

Uses synthetic BTC/ETH OHLCV and IV data (20 rows) to verify the script
runs end-to-end and produces a parquet with the expected schema, plus a
markdown decision memo.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT = _ROOT / "scripts" / "deribit_signal_backtest.py"


def _load_script_module():
    spec = importlib.util.spec_from_file_location("deribit_signal_backtest", _SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["deribit_signal_backtest"] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_synthetic(data_dir: Path, asset: str, n: int = 20) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    dates = pd.date_range("2026-02-01", periods=n, freq="D", tz="UTC")
    prices = [50_000.0 + 300.0 * i + ((-1) ** i) * 500.0 for i in range(n)]
    ohlc = pd.DataFrame(
        {
            "timestamp": dates,
            "open": prices,
            "high": [p * 1.02 for p in prices],
            "low": [p * 0.98 for p in prices],
            "close": prices,
            "volume": [1.0] * n,
        }
    )
    ohlc.to_parquet(data_dir / f"{asset}_1d.parquet", index=False)

    iv_df = pd.DataFrame(
        {
            "timestamp": dates,
            "vol": [50.0 + i * 0.5 for i in range(n)],
        }
    )
    iv_df.to_parquet(data_dir / f"{asset}_iv.parquet", index=False)


def test_backtest_end_to_end(tmp_path: Path) -> None:
    data_dir = tmp_path / "crypto"
    _write_synthetic(data_dir, "BTC", n=20)
    _write_synthetic(data_dir, "ETH", n=20)

    output_parquet = tmp_path / "validation" / "deribit_backtest.parquet"
    md_dir = tmp_path / "decisions"

    mod = _load_script_module()
    result = mod.run(
        assets=["BTC", "ETH"],
        days=15,
        data_dir=data_dir,
        output_parquet=output_parquet,
        output_md_dir=md_dir,
    )

    assert result["status"] == "ok"
    assert output_parquet.exists()

    df = pd.read_parquet(output_parquet)
    expected_cols = {
        "asset",
        "date",
        "spot",
        "iv",
        "rv",
        "signal",
        "size",
        "next_return",
        "pnl_bps",
        "kalshi_hit",
        "kalshi_pnl_bps",
    }
    assert expected_cols.issubset(set(df.columns))

    md_files = list(md_dir.glob("deribit_signal_backtest_*.md"))
    assert md_files, "expected markdown verdict memo"
    body = md_files[0].read_text()
    assert "Verdict" in body
    assert result["verdict"] in {
        "PROMOTE_TO_LIVE_Q3",
        "EXTEND_PAPER_TRADING_Q3",
        "DO_NOT_PROMOTE",
        "INSUFFICIENT_DATA",
    }


def test_graceful_no_data_dir(tmp_path: Path) -> None:
    mod = _load_script_module()
    result = mod.run(
        assets=["BTC"],
        days=30,
        data_dir=tmp_path / "does_not_exist",
        output_parquet=tmp_path / "out.parquet",
        output_md_dir=tmp_path / "decisions",
    )
    assert result["status"] == "no_data_dir"
