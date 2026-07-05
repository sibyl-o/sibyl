import pandas as pd
from pathlib import Path

from sibyl.domains.crypto.trainer import _write_directional_oos_artifact  # new module-level helper


def test_writes_pristine_oos_artifact(tmp_path: Path):
    oos = pd.DataFrame({
        "as_of": pd.to_datetime(["2026-06-01", "2026-06-02", "2026-06-03"], utc=True),
        "asset": ["BTC", "BTC", "ETH"],
        "strike": [70000.0, 71000.0, 3800.0],
        "expiry_days": [3, 7, 3],
        "spot": [69000.0, 69500.0, 3750.0],
        "label": [1, 0, 1],
    })
    p_above = [0.61, 0.42, 0.55]
    out = tmp_path / "model"
    out.mkdir()
    _write_directional_oos_artifact(str(out), oos, p_above)
    art = out / "walkforward" / "directional_oos.parquet"
    assert art.exists()
    df = pd.read_parquet(art)
    assert list(df.columns) == ["as_of", "asset", "strike", "expiry_days", "spot", "p_above", "label"]
    assert len(df) == 3
    assert df["p_above"].tolist() == p_above
    assert df["label"].tolist() == [1, 0, 1]


def test_artifact_helper_noop_on_empty(tmp_path: Path):
    out = tmp_path / "model"
    out.mkdir()
    _write_directional_oos_artifact(str(out), pd.DataFrame(), [])
    assert not (out / "walkforward" / "directional_oos.parquet").exists()


def test_artifact_helper_length_mismatch_raises(tmp_path: Path):
    # Guard against silent row/label misalignment.
    out = tmp_path / "model"
    out.mkdir()
    rows = pd.DataFrame({
        "as_of": pd.to_datetime(["2026-06-01"], utc=True),
        "asset": ["BTC"],
        "strike": [1.0],
        "expiry_days": [3],
        "spot": [1.0],
        "label": [1],
    })
    import pytest

    with pytest.raises((ValueError, AssertionError)):
        _write_directional_oos_artifact(str(out), rows, [0.5, 0.6])  # 1 row, 2 preds
