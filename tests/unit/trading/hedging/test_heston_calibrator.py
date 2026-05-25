"""Tests for the per-underlying Heston seed calibrator."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime

from sibyl.trading.hedging.heston_calibrator import (
    _MAX_VAR,
    _MIN_VAR,
    calibrate_heston_seed,
)

PRESET = {
    "spot": 95000.0,
    "strike": 100000.0,
    "v0": 0.36,
    "kappa": 2.0,
    "theta": 0.36,
    "sigma": 0.9,
    "rho": -0.6,
    "rate": 0.05,
}


def _write_vol_term(tmp_path, ticker: str, front_minus_back: float) -> None:
    payload = {
        "as_of": datetime.now(UTC).isoformat(),
        "source": "vol_term",
        "scores": {ticker: {"front_minus_back_iv": front_minus_back}},
    }
    (tmp_path / "vol_term.json").write_text(json.dumps(payload))


def test_no_data_falls_back_to_preset(tmp_path) -> None:
    seed = calibrate_heston_seed("BTC", preset=PRESET, ipc_dir=tmp_path)
    assert seed.calibrated is False
    assert seed.source == "preset_fallback"
    assert seed.v0 == PRESET["v0"]
    assert seed.theta == PRESET["theta"]
    # Priors always preserved.
    assert seed.kappa == PRESET["kappa"]
    assert seed.sigma == PRESET["sigma"]
    assert seed.rho == PRESET["rho"]


def test_realized_vol_sets_v0_level(tmp_path) -> None:
    seed = calibrate_heston_seed(
        "BTC", preset=PRESET, realized_vol=0.5, ipc_dir=tmp_path
    )
    assert seed.source == "realized_only"
    assert seed.calibrated is True
    assert math.isclose(seed.v0, 0.25, rel_tol=1e-9)  # 0.5**2


def test_term_structure_sets_theta(tmp_path) -> None:
    # BTC ticker is "BTC" in the calibrator's map. Contango (front<back) ⇒
    # front_minus_back < 0 ⇒ theta > v0.
    _write_vol_term(tmp_path, "BTC", front_minus_back=-0.1)
    seed = calibrate_heston_seed(
        "BTC", preset=PRESET, realized_vol=0.4, ipc_dir=tmp_path
    )
    assert seed.source == "realized_and_term"
    assert seed.calibrated is True
    # v0 = 0.16 (0.4**2); front_iv = 0.4; back_iv = 0.4 - (-0.1) = 0.5; theta=0.25.
    assert math.isclose(seed.v0, 0.16, rel_tol=1e-9)
    assert math.isclose(seed.theta, 0.25, rel_tol=1e-6)
    assert seed.theta > seed.v0  # contango


def test_spy_reads_spy_ticker(tmp_path) -> None:
    # SPX/SPY/ES all read the SPY surface ticker.
    _write_vol_term(tmp_path, "SPY", front_minus_back=0.02)
    spy_preset = {**PRESET, "v0": 0.04, "theta": 0.04, "sigma": 0.3, "rho": -0.7}
    seed = calibrate_heston_seed("ES", preset=spy_preset, ipc_dir=tmp_path)
    assert seed.source == "term_only"
    assert seed.calibrated is True


def test_outputs_clamped(tmp_path) -> None:
    seed = calibrate_heston_seed(
        "BTC", preset=PRESET, realized_vol=100.0, ipc_dir=tmp_path
    )
    assert _MIN_VAR <= seed.v0 <= _MAX_VAR
    assert _MIN_VAR <= seed.theta <= _MAX_VAR


def test_stale_vol_term_ignored(tmp_path) -> None:
    payload = {
        "as_of": "2020-01-01T00:00:00+00:00",
        "source": "vol_term",
        "scores": {"BTC": {"front_minus_back_iv": -0.1}},
    }
    (tmp_path / "vol_term.json").write_text(json.dumps(payload))
    seed = calibrate_heston_seed(
        "BTC", preset=PRESET, realized_vol=0.4, ipc_dir=tmp_path, max_age_s=3600.0
    )
    # Stale term feed ignored → realized_only, theta stays at preset.
    assert seed.source == "realized_only"
    assert seed.theta == PRESET["theta"]
