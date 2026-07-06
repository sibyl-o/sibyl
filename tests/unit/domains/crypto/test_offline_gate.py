from pathlib import Path

import numpy as np
import pandas as pd

from sibyl.domains.crypto.offline_gate import (
    evaluate_crypto_offline_gate,
    naive_base_rate_prob,
)

# Realistic (non-empty) trailing log-returns for a synthetic BTC fold where
# strike=70000.0/spot=69000.0 => log_moneyness = log(70000/69000) ~= 0.014390.
# Exactly 15 of these 30 returns exceed that threshold, so
# naive_base_rate_prob(...) == 0.5 — a real climatology, NOT the base-rate
# fallback (FIX 3 now BLOCKS a fold where every row has to fall back, so tests
# exercising a REAL skilled/broken challenger must supply genuine trailing
# return data rather than forcing the fallback via an empty array).
_REALISTIC_TRAILING_RETURNS = np.array(
    [
        0.015,
        0.018,
        0.02,
        0.022,
        0.025,
        0.028,
        0.03,
        0.032,
        0.035,
        0.04,
        0.045,
        0.05,
        0.055,
        0.06,
        0.065,  # 15 values > log_moneyness (~0.01439)
        -0.05,
        -0.045,
        -0.04,
        -0.035,
        -0.03,
        -0.025,
        -0.02,
        -0.018,
        -0.015,
        -0.012,
        -0.01,
        -0.008,
        -0.005,
        -0.002,
        0.0,  # 15 values < log_moneyness
    ]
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
    # Realistic (non-empty) trailing returns => naive baseline is a real ~0.5
    # climatology, not the base-rate fallback (which now BLOCKS via FIX 3).
    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate._trailing_returns_for_row",
        lambda *a, **k: _REALISTIC_TRAILING_RETURNS,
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
    # Realistic (non-empty) trailing returns => naive baseline is a real ~0.5
    # climatology, not the base-rate fallback (which now BLOCKS via FIX 3).
    monkeypatch.setattr(
        "sibyl.domains.crypto.offline_gate._trailing_returns_for_row",
        lambda *a, **k: _REALISTIC_TRAILING_RETURNS,
    )
    v = evaluate_crypto_offline_gate(str(tmp_path), min_folds=4)
    assert v.admitted is False


def test_nonfinite_p_above_blocks(tmp_path: Path):
    rows = pd.DataFrame(
        {
            "as_of": pd.to_datetime(["2026-06-01", "2026-06-02"], utc=True),
            "asset": ["BTC", "BTC"],
            "strike": [70000.0, 70000.0],
            "expiry_days": [3, 3],
            "spot": [69000.0, 69000.0],
            "p_above": [0.6, float("nan")],
            "label": [1, 0],
        }
    )
    _write_artifact(tmp_path, rows)
    v = evaluate_crypto_offline_gate(str(tmp_path))
    assert v.admitted is False
    assert "nonfinite" in v.reason


def test_non_binary_label_blocks(tmp_path: Path):
    rows = pd.DataFrame(
        {
            "as_of": pd.to_datetime(["2026-06-01", "2026-06-02"], utc=True),
            "asset": ["BTC", "BTC"],
            "strike": [70000.0, 70000.0],
            "expiry_days": [3, 3],
            "spot": [69000.0, 69000.0],
            "p_above": [0.6, 0.4],
            "label": [1, 2],  # non-binary — mis-specified artifact
        }
    )
    _write_artifact(tmp_path, rows)
    v = evaluate_crypto_offline_gate(str(tmp_path))
    assert v.admitted is False
    assert "non_binary" in v.reason


def test_degraded_baseline_blocks_when_no_price_history(tmp_path: Path, monkeypatch):
    # Same skilled-challenger setup as test_skilled_challenger_admitted, but
    # with NO real trailing-return data anywhere (empty array => every row
    # falls back). A fold with a wholly-degraded naive baseline must fail
    # CLOSED (FIX 3) rather than rubber-stamp the challenger against a
    # meaningless (prior-fold) baseline.
    n = 40
    days = pd.date_range("2026-06-01", periods=n, freq="6h", tz="UTC")
    rng = np.random.default_rng(0)
    label = rng.integers(0, 2, size=n)
    p_above = np.where(label == 1, 0.85, 0.15)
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
        lambda *a, **k: np.array([]),  # empty => every row falls back
    )
    v = evaluate_crypto_offline_gate(str(tmp_path), min_folds=4)
    assert v.admitted is False
    assert "degraded_baseline" in v.reason
