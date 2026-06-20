"""Tests for the Festina regime gross-scaling lever (dark by default)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from sibyl.trading.festina.regime_gross import (
    compute_regime_probs,
    market_return_panel_from_dir,
    regime_gross_multiplier,
    sensitivity_from_env,
)


def test_dark_by_default_is_exactly_one() -> None:
    # sensitivity 0 → 1.0 regardless of the regime posterior (the no-op default).
    assert regime_gross_multiplier({"stress": 0.9}, sensitivity=0.0) == 1.0
    assert regime_gross_multiplier({}, sensitivity=0.0) == 1.0


def test_scales_down_in_risk_off_and_floors() -> None:
    # No risk-off mass → no scaling even when on.
    assert regime_gross_multiplier({"normal": 1.0}, sensitivity=1.0) == 1.0
    # Risk-off mass scales gross down, monotonically in sensitivity, floored.
    m_lo = regime_gross_multiplier({"stress": 0.5}, sensitivity=0.5)
    m_hi = regime_gross_multiplier({"stress": 0.5}, sensitivity=1.0)
    assert m_lo == 1.0 - 0.5 * 0.5
    assert m_hi < m_lo
    # Floor caps the cut.
    assert regime_gross_multiplier({"stress": 1.0}, sensitivity=5.0, floor=0.5) == 0.5


def test_risk_off_keys_sum() -> None:
    m = regime_gross_multiplier(
        {"stress": 0.2, "bear": 0.3, "normal": 0.5}, sensitivity=1.0, floor=0.0
    )
    assert m == 1.0 - (0.2 + 0.3)  # stress + bear are both risk-off


def test_sensitivity_from_env(monkeypatch) -> None:
    monkeypatch.delenv("SIBYL_FESTINA_REGIME_SENSITIVITY", raising=False)
    assert sensitivity_from_env() == 0.0
    monkeypatch.setenv("SIBYL_FESTINA_REGIME_SENSITIVITY", "1.5")
    assert sensitivity_from_env() == 1.5
    monkeypatch.setenv("SIBYL_FESTINA_REGIME_SENSITIVITY", "-1")
    assert sensitivity_from_env() == 0.0
    monkeypatch.setenv("SIBYL_FESTINA_REGIME_SENSITIVITY", "garbage")
    assert sensitivity_from_env() == 0.0


def test_compute_regime_probs_returns_distribution() -> None:
    rng = np.random.default_rng(0)
    df = pd.DataFrame(
        rng.normal(0, 0.01, (300, 6)), columns=[f"a{i}" for i in range(5)] + ["target"]
    )
    probs = compute_regime_probs(df)
    assert probs and abs(sum(probs.values()) - 1.0) < 1e-6
    # Too little history → empty (caller leaves gross unscaled).
    assert compute_regime_probs(df.iloc[:10]) == {}


def test_market_panel_from_dir(tmp_path) -> None:
    rng = np.random.default_rng(1)
    dates = pd.date_range("2022-01-01", periods=300, tz="UTC")
    for i in range(6):
        close = 100 * np.cumprod(1 + rng.normal(0, 0.01, 300))
        pd.DataFrame({"date": dates, "close": close}).to_parquet(tmp_path / f"T{i}.parquet")
    panel = market_return_panel_from_dir(str(tmp_path), n_assets=4)
    assert panel is not None
    assert "target" in panel.columns
    assert panel.shape[1] == 5  # 4 assets + target
    # Fewer than 5 usable names → None.
    assert market_return_panel_from_dir(str(tmp_path / "empty")) is None


def test_cli_factor_dark_without_env(monkeypatch) -> None:
    # The CLI consumption helper is a pure 1.0 no-op when the lever is off.
    monkeypatch.delenv("SIBYL_FESTINA_REGIME_SENSITIVITY", raising=False)
    from sibyl.cli.festina_cli import _regime_gross_factor

    assert _regime_gross_factor() == 1.0
