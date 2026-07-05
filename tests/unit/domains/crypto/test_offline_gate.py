from pathlib import Path

import numpy as np
import pandas as pd

from sibyl.domains.crypto.offline_gate import (
    evaluate_crypto_offline_gate,
    naive_base_rate_prob,
)


def test_naive_base_rate_is_trailing_exceedance():
    r = np.array([-0.02, 0.01, 0.03, -0.01, 0.05])  # trailing log-returns
    # log_moneyness=0 (K==spot): fraction with r>0 = 3/5
    assert abs(naive_base_rate_prob(r, 0.0) - 0.6) < 1e-9
    # far OTM K (log_moneyness huge): ~0.01 floor
    assert naive_base_rate_prob(r, 5.0) <= 0.011


def test_missing_artifact_fail_closed(tmp_path: Path):
    v = evaluate_crypto_offline_gate(str(tmp_path))
    assert v.admitted is False
    assert "no_artifact" in v.reason


def _write_artifact(model_dir: Path, rows: pd.DataFrame):
    wf = model_dir / "walkforward"
    wf.mkdir(parents=True, exist_ok=True)
    rows.to_parquet(wf / "directional_oos.parquet", index=False)


def test_unreadable_parquet_fail_closed(tmp_path: Path):
    wf = tmp_path / "walkforward"
    wf.mkdir(parents=True, exist_ok=True)
    (wf / "directional_oos.parquet").write_bytes(b"not a parquet")
    v = evaluate_crypto_offline_gate(str(tmp_path))
    assert v.admitted is False
    assert "unreadable" in v.reason


def test_bad_schema_fail_closed(tmp_path: Path):
    rows = pd.DataFrame(
        {
            "as_of": pd.to_datetime(["2026-06-01", "2026-06-02"], utc=True),
            "asset": ["BTC", "BTC"],
        }
    )
    _write_artifact(tmp_path, rows)
    v = evaluate_crypto_offline_gate(str(tmp_path))
    assert v.admitted is False
    assert "bad_schema" in v.reason


def test_thin_artifact_below_min_folds_fail_closed(tmp_path: Path):
    rows = pd.DataFrame(
        {
            "as_of": pd.to_datetime(["2026-06-01", "2026-06-02"], utc=True),
            "asset": ["BTC", "BTC"],
            "strike": [70000.0, 70000.0],
            "expiry_days": [3, 3],
            "spot": [69000.0, 69000.0],
            "p_above": [0.6, 0.4],
            "label": [1, 0],
        }
    )
    _write_artifact(tmp_path, rows)
    v = evaluate_crypto_offline_gate(str(tmp_path), min_folds=4)
    assert v.admitted is False


def test_skilled_challenger_admitted(tmp_path: Path, monkeypatch):
    # 40 events over 8 chronological days; challenger p_above near-perfect,
    # naive base rate ~0.5 => challenger clearly beats climatology.
    n = 40
    days = pd.date_range("2026-06-01", periods=n, freq="6h", tz="UTC")
    rng = np.random.default_rng(0)
    label = rng.integers(0, 2, size=n)
    p_above = np.where(label == 1, 0.85, 0.15)  # confident & correct
    rows = pd.DataFrame(
        {
            "as_of": days,
            "asset": "BTC",
            "strike": 70000.0,
            "expiry_days": 3,
            "spot": 69000.0,
            "p_above": p_above,
            "label": label,
        }
    )
    _write_artifact(tmp_path, rows)
    # Force the naive fallback (no price store) to prior-fold base rate ~0.5.
    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate._trailing_returns_for_row",
        lambda *a, **k: np.array([]),  # empty => base-rate fallback
    )
    v = evaluate_crypto_offline_gate(str(tmp_path), min_folds=4)
    assert v.admitted is True
    assert v.ci_low is not None and v.ci_low > 0.01


def test_broken_challenger_blocked(tmp_path: Path, monkeypatch):
    # Inverted: p_above anti-correlated with label => worse than climatology.
    n = 40
    days = pd.date_range("2026-06-01", periods=n, freq="6h", tz="UTC")
    rng = np.random.default_rng(1)
    label = rng.integers(0, 2, size=n)
    p_above = np.where(label == 1, 0.15, 0.85)  # confidently WRONG
    rows = pd.DataFrame(
        {
            "as_of": days,
            "asset": "BTC",
            "strike": 70000.0,
            "expiry_days": 3,
            "spot": 69000.0,
            "p_above": p_above,
            "label": label,
        }
    )
    _write_artifact(tmp_path, rows)
    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate._trailing_returns_for_row",
        lambda *a, **k: np.array([]),
    )
    v = evaluate_crypto_offline_gate(str(tmp_path), min_folds=4)
    assert v.admitted is False
