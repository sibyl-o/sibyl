"""Engle (2002) DCC dynamic conditional correlation — pure-NumPy core.

Pins the statistical contract (a valid correlation matrix; None on degeneracy;
recovers stronger correlation from more-correlated data) rather than exact
numbers, so it's robust to optimizer tolerances.
"""

from __future__ import annotations

import numpy as np

from sibyl.risk.dcc import dcc_correlation, ewma_standardize


class TestEwmaStandardize:
    def test_shape_and_roughly_unit_scale(self):
        rng = np.random.default_rng(0)
        r = rng.normal(0.0, 0.02, (200, 3))
        z = ewma_standardize(r)
        assert z.shape == (200, 3)
        assert 0.5 < float(np.std(z)) < 2.0  # devol → ~unit variance

    def test_handles_a_constant_column(self):
        r = np.column_stack([np.random.default_rng(1).normal(0, 0.02, 100), np.zeros(100)])
        z = ewma_standardize(r)
        assert np.all(np.isfinite(z))  # zero-vol column must not produce inf/nan


class TestDccCorrelation:
    def test_none_on_short_history(self):
        rng = np.random.default_rng(0)
        assert dcc_correlation(rng.normal(0, 0.02, (10, 3))) is None

    def test_none_on_single_asset(self):
        rng = np.random.default_rng(0)
        assert dcc_correlation(rng.normal(0, 0.02, (100, 1))) is None

    def test_none_on_non_finite(self):
        r = np.full((100, 3), np.nan)
        assert dcc_correlation(r) is None

    def test_returns_valid_correlation_matrix(self):
        rng = np.random.default_rng(1)
        f = rng.normal(0.0, 0.02, (220, 1))  # common factor
        r = f + rng.normal(0.0, 0.01, (220, 3))  # → correlated 3-asset
        R = dcc_correlation(r)
        assert R is not None
        assert R.shape == (3, 3)
        assert np.allclose(np.diag(R), 1.0, atol=1e-6)
        assert np.allclose(R, R.T, atol=1e-8)
        assert float(np.min(np.linalg.eigvalsh(R))) > -1e-6  # PSD
        off = R[np.triu_indices(3, 1)]
        assert float(np.mean(off)) > 0.2  # correlated data → positive off-diagonals

    def test_recovers_stronger_correlation(self):
        rng = np.random.default_rng(2)
        f = rng.normal(0.0, 0.02, (260, 1))
        low = np.hstack([0.3 * f + rng.normal(0, 0.02, (260, 1)) for _ in range(2)])
        high = np.hstack([f + rng.normal(0, 0.005, (260, 1)) for _ in range(2)])
        R_low, R_high = dcc_correlation(low), dcc_correlation(high)
        assert R_low is not None and R_high is not None
        assert R_high[0, 1] > R_low[0, 1]


class TestStressGeneratorGating:
    """copula_scenarios uses DCC only under SIBYL_DCC_STRESS_CORR; else Spearman."""

    def _gen_returns(self):
        return np.random.default_rng(0).normal(0.0, 0.02, (100, 2))

    def test_dcc_consulted_when_flag_on(self, monkeypatch):
        import sibyl.risk.dcc as dcc_mod
        from sibyl.risk.stress_scenarios import StressScenarioGenerator

        called: list[int] = []

        def _fake(r, **k):
            called.append(1)
            return np.array([[1.0, 0.9], [0.9, 1.0]])

        monkeypatch.setattr(dcc_mod, "dcc_correlation", _fake)
        monkeypatch.setenv("SIBYL_DCC_STRESS_CORR", "1")
        StressScenarioGenerator().copula_scenarios(self._gen_returns(), 50)
        assert called  # DCC consulted

    def test_dcc_skipped_when_flag_off(self, monkeypatch):
        import sibyl.risk.dcc as dcc_mod
        from sibyl.risk.stress_scenarios import StressScenarioGenerator

        called: list[int] = []
        monkeypatch.setattr(dcc_mod, "dcc_correlation", lambda r, **k: called.append(1))
        monkeypatch.delenv("SIBYL_DCC_STRESS_CORR", raising=False)
        StressScenarioGenerator().copula_scenarios(self._gen_returns(), 50)
        assert not called  # Spearman path unchanged when the flag is off
