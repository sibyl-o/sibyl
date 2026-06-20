"""Tests for the tail-inflated Festina covariance (lights monitoring/tail_dependence)."""

from __future__ import annotations

import numpy as np

from sibyl.trading.festina.covariance import (
    _nearest_psd,
    returns_to_covariance,
    tail_inflated_covariance,
)


def _closes_from_returns(returns: np.ndarray, start: float = 100.0) -> list[float]:
    """Cumulative price path from a daily-return series (close[0] = start)."""
    return [start, *(start * np.cumprod(1.0 + returns)).tolist()]


def _corr(cov: dict[str, dict[str, float]], a: str, b: str) -> float:
    return cov[a][b] / np.sqrt(cov[a][a] * cov[b][b])


def _cocrash_universe(seed: int = 0, n_days: int = 200):
    """A, B share large joint drawdowns (high lower-tail dependence) but are
    otherwise independent; C is independent of both."""
    rng = np.random.default_rng(seed)
    ra = rng.normal(0.0, 0.01, n_days)
    rb = rng.normal(0.0, 0.01, n_days)
    rc = rng.normal(0.0, 0.01, n_days)
    for k in (10, 30, 55, 80, 110, 140, 170, 190):
        ra[k] = rb[k] = -0.08  # co-crash days
    return {
        "A": _closes_from_returns(ra),
        "B": _closes_from_returns(rb),
        "C": _closes_from_returns(rc),
    }


def test_kappa_zero_is_base_identical() -> None:
    closes = _cocrash_universe()
    base = returns_to_covariance(closes)
    inflated = tail_inflated_covariance(closes, kappa=0.0)
    assert inflated == base  # exact no-op at the default


def test_inflation_raises_cocrash_correlation() -> None:
    closes = _cocrash_universe()
    base = returns_to_covariance(closes)
    inflated = tail_inflated_covariance(closes, kappa=1.0)
    assert base is not None and inflated is not None

    # The co-crashing pair's correlation is pulled up; the independent pair barely moves.
    assert _corr(inflated, "A", "B") > _corr(base, "A", "B") + 0.02
    assert abs(_corr(inflated, "A", "C") - _corr(base, "A", "C")) < 0.05


def test_output_stays_psd() -> None:
    closes = _cocrash_universe()
    inflated = tail_inflated_covariance(closes, kappa=1.0)
    assert inflated is not None
    tickers = sorted(inflated)
    mat = np.array([[inflated[i][j] for j in tickers] for i in tickers])
    assert np.min(np.linalg.eigvalsh(mat)) >= -1e-8


def test_variances_preserved_within_tolerance() -> None:
    closes = _cocrash_universe()
    base = returns_to_covariance(closes)
    inflated = tail_inflated_covariance(closes, kappa=1.0)
    assert base is not None and inflated is not None
    for t in base:
        # Only off-diagonals are inflated; PSD repair perturbs the diagonal only slightly.
        assert np.isclose(inflated[t][t], base[t][t], rtol=0.05)


def test_failsafe_none_propagates() -> None:
    assert tail_inflated_covariance({"A": [1.0, 2.0]}, kappa=1.0) is None  # < 2 tickers
    short = {"A": [100.0, 101.0, 102.0], "B": [100.0, 99.0, 101.0]}
    assert tail_inflated_covariance(short, kappa=1.0) is None  # too few obs


def test_nearest_psd_repairs_indefinite() -> None:
    indefinite = np.array([[1.0, 0.9, 0.9], [0.9, 1.0, -0.9], [0.9, -0.9, 1.0]])
    assert np.min(np.linalg.eigvalsh(indefinite)) < 0  # genuinely indefinite
    repaired = _nearest_psd(indefinite)
    assert np.min(np.linalg.eigvalsh(repaired)) >= -1e-12
    assert np.allclose(repaired, repaired.T)


def test_env_kappa_parsing(monkeypatch) -> None:
    from sibyl.cli.festina_cli import _tail_inflation_kappa

    monkeypatch.delenv("SIBYL_FESTINA_TAIL_KAPPA", raising=False)
    assert _tail_inflation_kappa() == 0.0
    monkeypatch.setenv("SIBYL_FESTINA_TAIL_KAPPA", "0.5")
    assert _tail_inflation_kappa() == 0.5
    monkeypatch.setenv("SIBYL_FESTINA_TAIL_KAPPA", "-1.0")
    assert _tail_inflation_kappa() == 0.0  # negative fails safe to off
    monkeypatch.setenv("SIBYL_FESTINA_TAIL_KAPPA", "garbage")
    assert _tail_inflation_kappa() == 0.0  # malformed fails safe to off
