"""Tests for Marchenko-Pastur covariance denoising.

Tests denoise_covariance, detone_covariance, and BlackLittermanAllocator
integration.
"""

from __future__ import annotations

import numpy as np
import pytest

from sibyl.trading.covariance_denoising import (
    _mp_upper_bound,
    denoise_covariance,
    detone_covariance,
)

# ── Marchenko-Pastur upper bound ────────────────────────────────────


class TestMPUpperBound:
    """Tests for the _mp_upper_bound helper."""

    def test_known_values(self):
        """λ+ = σ²(1 + √(p/n))² for known p, n, σ²."""
        # p=4, n=100, σ²=1.0 → q=0.04, λ+ = (1+0.2)² = 1.44
        result = _mp_upper_bound(4, 100, 1.0)
        assert result == pytest.approx(1.44, abs=1e-10)

    def test_sigma_scaling(self):
        """λ+ scales linearly with σ²."""
        base = _mp_upper_bound(4, 100, 1.0)
        scaled = _mp_upper_bound(4, 100, 2.0)
        assert scaled == pytest.approx(2.0 * base, abs=1e-10)

    def test_large_ratio(self):
        """When p/n → 1, λ+ = σ²(1+1)² = 4σ²."""
        result = _mp_upper_bound(100, 100, 1.0)
        assert result == pytest.approx(4.0, abs=1e-10)

    def test_small_ratio(self):
        """When p/n → 0, λ+ → σ²."""
        result = _mp_upper_bound(1, 10000, 1.0)
        assert result == pytest.approx(1.0, abs=0.05)

    def test_zero_sigma(self):
        """σ² = 0 → λ+ = 0."""
        result = _mp_upper_bound(6, 100, 0.0)
        assert result == 0.0


# ── denoise_covariance ──────────────────────────────────────────────


class TestDenoiseCovariance:
    """Tests for denoise_covariance."""

    def test_identity_matrix_unchanged(self):
        """Identity matrix: all eigenvalues = 1, well above noise floor.

        With many observations, the median eigenvalue (σ²=1) sets
        λ+ = 1*(1+√(6/1000))² ≈ 1.16.  Since all eigenvalues = 1 < 1.16,
        they will be averaged.  But because they are all equal, the mean
        equals 1, so the matrix is effectively unchanged.
        """
        cov = np.eye(6)
        result = denoise_covariance(cov, n_observations=1000)
        np.testing.assert_allclose(result, cov, atol=1e-8)

    def test_denoise_random_noise(self):
        """Random noise matrix: eigenvalues should be compressed toward mean."""
        rng = np.random.default_rng(42)
        n_obs, n_feat = 200, 6
        X = rng.standard_normal((n_obs, n_feat))
        raw_cov = np.cov(X, rowvar=False)

        result = denoise_covariance(raw_cov, n_observations=n_obs)

        # Result should be PSD
        eigvals = np.linalg.eigvalsh(result)
        assert np.all(eigvals >= 0)

        # For pure noise, denoised eigenvalues should have less spread
        raw_eigvals = np.linalg.eigvalsh(raw_cov)
        denoised_eigvals = np.linalg.eigvalsh(result)
        assert np.std(denoised_eigvals) <= np.std(raw_eigvals) + 1e-10

    def test_denoise_preserves_signal(self):
        """Matrix with one large eigenvalue + noise: signal eigenvalue preserved."""
        rng = np.random.default_rng(123)
        n_feat = 6
        n_obs = 500

        # Create noise covariance
        noise_cov = np.eye(n_feat) * 0.01

        # Add a strong signal in one direction
        signal_direction = rng.standard_normal(n_feat)
        signal_direction /= np.linalg.norm(signal_direction)
        signal_cov = noise_cov + 10.0 * np.outer(signal_direction, signal_direction)

        result = denoise_covariance(signal_cov, n_observations=n_obs)

        # Largest eigenvalue should be close to original (signal preserved)
        raw_eigvals = np.linalg.eigvalsh(signal_cov)
        denoised_eigvals = np.linalg.eigvalsh(result)
        assert denoised_eigvals[-1] == pytest.approx(raw_eigvals[-1], rel=0.1)

    def test_positive_semidefinite(self):
        """Output is always positive semi-definite."""
        rng = np.random.default_rng(99)
        n_feat = 6
        n_obs = 100

        # Start with a PD matrix
        A = rng.standard_normal((n_feat, n_feat))
        cov = A @ A.T / n_feat

        result = denoise_covariance(cov, n_observations=n_obs)
        eigvals = np.linalg.eigvalsh(result)
        assert np.all(eigvals >= 0)

    def test_insufficient_observations_returns_raw(self):
        """When n_obs <= p, returns raw cov unchanged (MP doesn't apply)."""
        cov = np.eye(6) * 0.5
        result = denoise_covariance(cov, n_observations=6)
        np.testing.assert_array_equal(result, cov)

    def test_insufficient_observations_fewer(self):
        """When n_obs < p, returns raw cov unchanged."""
        cov = np.eye(6) * 0.5
        result = denoise_covariance(cov, n_observations=3)
        np.testing.assert_array_equal(result, cov)

    def test_symmetry_preserved(self):
        """Output matrix is symmetric."""
        rng = np.random.default_rng(77)
        A = rng.standard_normal((6, 6))
        cov = A @ A.T / 6
        result = denoise_covariance(cov, n_observations=100)
        np.testing.assert_allclose(result, result.T, atol=1e-14)

    def test_2x2_matrix(self):
        """Works on minimal 2x2 covariance matrix."""
        cov = np.array([[1.0, 0.5], [0.5, 1.0]])
        result = denoise_covariance(cov, n_observations=100)
        assert result.shape == (2, 2)
        eigvals = np.linalg.eigvalsh(result)
        assert np.all(eigvals >= 0)

    def test_singular_matrix(self):
        """Handles singular (rank-deficient) covariance gracefully."""
        # Rank-1 matrix
        v = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        cov = np.outer(v, v)
        result = denoise_covariance(cov, n_observations=100)
        eigvals = np.linalg.eigvalsh(result)
        assert np.all(eigvals >= 0)

    def test_all_zeros_matrix(self):
        """All-zero covariance: returns small-positive diagonal (PSD guarantee)."""
        cov = np.zeros((4, 4))
        result = denoise_covariance(cov, n_observations=100)
        eigvals = np.linalg.eigvalsh(result)
        assert np.all(eigvals >= 0)

    def test_negative_eigenvalue_input(self):
        """Matrix with negative eigenvalues gets fixed to PSD."""
        # Create matrix with a negative eigenvalue
        eigvals = np.array([-0.1, 0.5, 1.0, 2.0])
        Q = np.linalg.qr(np.random.default_rng(42).standard_normal((4, 4)))[0]
        cov = Q @ np.diag(eigvals) @ Q.T

        result = denoise_covariance(cov, n_observations=100)
        result_eigvals = np.linalg.eigvalsh(result)
        assert np.all(result_eigvals >= 0)

    def test_diagonal_matrix(self):
        """Diagonal covariance: denoising works on eigenvalues directly."""
        cov = np.diag([0.01, 0.01, 0.01, 0.01, 0.01, 5.0])
        result = denoise_covariance(cov, n_observations=500)
        # Signal eigenvalue (5.0) should be preserved
        eigvals = np.linalg.eigvalsh(result)
        assert eigvals[-1] == pytest.approx(5.0, rel=0.1)
        # PSD
        assert np.all(eigvals >= 0)

    def test_large_n_observations_less_denoising(self):
        """More observations → tighter MP bound → less denoising needed."""
        rng = np.random.default_rng(11)
        A = rng.standard_normal((6, 6))
        cov = A @ A.T / 6

        result_100 = denoise_covariance(cov, n_observations=100)
        result_10000 = denoise_covariance(cov, n_observations=10000)

        # With very many observations, MP bound is very tight around σ²,
        # so fewer eigenvalues are classified as noise
        diff_100 = np.linalg.norm(result_100 - cov, "fro")
        diff_10000 = np.linalg.norm(result_10000 - cov, "fro")
        assert diff_10000 <= diff_100 + 1e-10

    def test_non_square_raises(self):
        """Non-square input raises ValueError."""
        with pytest.raises(ValueError, match="square"):
            denoise_covariance(np.zeros((3, 4)), n_observations=100)

    def test_1d_raises(self):
        """1-D input raises ValueError."""
        with pytest.raises(ValueError, match="square"):
            denoise_covariance(np.array([1.0, 2.0]), n_observations=100)

    def test_returns_copy_not_reference(self):
        """Output is a new array, not a reference to input."""
        cov = np.eye(4)
        result = denoise_covariance(cov, n_observations=3)  # n<=p, returns copy
        assert result is not cov
        result[0, 0] = 999.0
        assert cov[0, 0] == 1.0

    def test_float32_input_promoted(self):
        """float32 input is promoted to float64 for numerical stability."""
        cov = np.eye(4, dtype=np.float32) * 0.5
        result = denoise_covariance(cov, n_observations=100)
        assert result.dtype == np.float64

    def test_trace_preserved_approximately(self):
        """Trace (total variance) is approximately preserved.

        Noise averaging does not change the sum of noise eigenvalues,
        and signal eigenvalues are kept. So the trace should be close.
        """
        rng = np.random.default_rng(55)
        A = rng.standard_normal((6, 6))
        cov = A @ A.T / 6
        result = denoise_covariance(cov, n_observations=200)
        # Noise averaging preserves sum → trace is approximately preserved
        assert np.trace(result) == pytest.approx(np.trace(cov), rel=0.3)


# ── detone_covariance ───────────────────────────────────────────────


class TestDetoneCovariance:
    """Tests for detone_covariance."""

    def test_removes_market_factor(self):
        """Top eigenvalue removed, rest preserved."""
        # Build matrix with known eigenstructure
        eigvals = np.array([0.1, 0.2, 0.3, 0.5, 1.0, 10.0])
        Q = np.linalg.qr(np.random.default_rng(42).standard_normal((6, 6)))[0]
        cov = Q @ np.diag(eigvals) @ Q.T

        result = detone_covariance(cov, n_remove=1)

        # Top eigenvalue should be gone (replaced with 1e-10 floor)
        result_eigvals = sorted(np.linalg.eigvalsh(result))
        # The largest eigenvalue should be much smaller than original 10.0
        assert result_eigvals[-1] < 2.0

    def test_detone_preserves_lower_eigenvalues(self):
        """Non-removed eigenvalues are preserved."""
        eigvals = np.array([0.5, 1.0, 2.0, 5.0])
        Q = np.linalg.qr(np.random.default_rng(7).standard_normal((4, 4)))[0]
        cov = Q @ np.diag(eigvals) @ Q.T

        result = detone_covariance(cov, n_remove=1)
        result_eigvals = sorted(np.linalg.eigvalsh(result))

        # Top eigenvalue was zeroed (replaced with 1e-10 floor),
        # so result_eigvals[0] is the floor.  The original lower 3
        # eigenvalues appear at indices 1, 2, 3.
        for i in range(3):
            assert result_eigvals[i + 1] == pytest.approx(eigvals[i], rel=0.01)

    def test_detone_psd(self):
        """Output is always positive semi-definite."""
        rng = np.random.default_rng(33)
        A = rng.standard_normal((6, 6))
        cov = A @ A.T / 6

        result = detone_covariance(cov, n_remove=1)
        eigvals = np.linalg.eigvalsh(result)
        assert np.all(eigvals >= 0)

    def test_detone_n_remove_zero(self):
        """n_remove=0: returns copy unchanged."""
        cov = np.eye(4) * 0.5
        result = detone_covariance(cov, n_remove=0)
        np.testing.assert_array_equal(result, cov)

    def test_detone_n_remove_too_large_raises(self):
        """n_remove >= p raises ValueError."""
        cov = np.eye(4)
        with pytest.raises(ValueError, match="n_remove"):
            detone_covariance(cov, n_remove=4)

    def test_detone_symmetry(self):
        """Output is symmetric."""
        rng = np.random.default_rng(44)
        A = rng.standard_normal((6, 6))
        cov = A @ A.T / 6
        result = detone_covariance(cov, n_remove=2)
        np.testing.assert_allclose(result, result.T, atol=1e-14)

    def test_detone_non_square_raises(self):
        """Non-square input raises ValueError."""
        with pytest.raises(ValueError, match="square"):
            detone_covariance(np.zeros((3, 4)), n_remove=1)


# ── BlackLittermanAllocator integration ─────────────────────────────


class TestAllocatorIntegration:
    """Tests for denoising wired into BlackLittermanAllocator."""

    def test_allocator_uses_denoised_cov(self):
        """BlackLittermanAllocator applies denoising via update_from_tracker."""
        from unittest.mock import MagicMock

        from sibyl.trading.portfolio_allocator import (
            BlackLittermanAllocator,
            PortfolioConfig,
        )

        # Mock tracker that returns enough P&L data
        rng = np.random.default_rng(42)
        n_obs = 100
        domains = ["nfl", "crypto", "economics", "mlb", "nhl", "weather"]
        pnl_data = {d: rng.standard_normal(n_obs).tolist() for d in domains}

        tracker = MagicMock()
        tracker.get_domain_pnl = MagicMock(side_effect=lambda d: pnl_data.get(d))

        config = PortfolioConfig(denoise_covariance=True)
        allocator = BlackLittermanAllocator(config=config, tracker=tracker)
        allocator.update_from_tracker()

        # Covariance should be updated (not the initial identity * 0.01)
        assert not np.allclose(allocator._cov, np.eye(6) * 0.01)

        # Denoised cov should be PSD
        eigvals = np.linalg.eigvalsh(allocator._cov)
        assert np.all(eigvals >= 0)

    def test_allocator_denoising_disabled(self):
        """When denoise_covariance=False, raw cov is used."""
        from unittest.mock import MagicMock

        from sibyl.trading.portfolio_allocator import (
            BlackLittermanAllocator,
            PortfolioConfig,
        )

        rng = np.random.default_rng(42)
        n_obs = 100
        domains = ["nfl", "crypto", "economics", "mlb", "nhl", "weather"]
        pnl_data = {d: rng.standard_normal(n_obs).tolist() for d in domains}

        tracker = MagicMock()
        tracker.get_domain_pnl = MagicMock(side_effect=lambda d: pnl_data.get(d))

        config_on = PortfolioConfig(denoise_covariance=True)
        allocator_on = BlackLittermanAllocator(config=config_on, tracker=tracker)
        allocator_on.update_from_tracker()

        config_off = PortfolioConfig(denoise_covariance=False)
        allocator_off = BlackLittermanAllocator(config=config_off, tracker=tracker)
        allocator_off.update_from_tracker()

        # Denoised and raw should differ
        assert not np.allclose(allocator_on._cov, allocator_off._cov)

    def test_allocator_insufficient_data_no_denoise(self):
        """When n_observations <= n_features, covariance is not denoised."""
        from unittest.mock import MagicMock

        from sibyl.trading.portfolio_allocator import (
            BlackLittermanAllocator,
            PortfolioConfig,
        )

        # Only 3 observations per domain — less than 6 features
        domains = ["nfl", "crypto", "economics", "mlb", "nhl", "weather"]
        pnl_data = {d: [0.1, 0.2, 0.3] for d in domains}

        tracker = MagicMock()
        tracker.get_domain_pnl = MagicMock(side_effect=lambda d: pnl_data.get(d))

        config = PortfolioConfig(denoise_covariance=True)
        allocator = BlackLittermanAllocator(config=config, tracker=tracker)
        allocator.update_from_tracker()

        # Cov should still be updated (not initial), but NOT denoised
        # (n_obs=3 <= n_features=6)
        assert not np.allclose(allocator._cov, np.eye(6) * 0.01)

    def test_allocator_allocate_after_denoise(self):
        """Full pipeline: update_from_tracker → update_views → allocate."""
        from unittest.mock import MagicMock

        from sibyl.trading.portfolio_allocator import (
            BlackLittermanAllocator,
            PortfolioConfig,
        )

        rng = np.random.default_rng(42)
        n_obs = 200
        domains = ["nfl", "crypto", "economics", "mlb", "nhl", "weather"]
        pnl_data = {d: rng.standard_normal(n_obs).tolist() for d in domains}

        tracker = MagicMock()
        tracker.get_domain_pnl = MagicMock(side_effect=lambda d: pnl_data.get(d))

        config = PortfolioConfig(denoise_covariance=True)
        allocator = BlackLittermanAllocator(config=config, tracker=tracker)
        allocator.update_from_tracker()
        allocator.update_views("crypto", expected_edge=0.08, confidence=0.7)
        result = allocator.allocate()

        assert sum(result.weights.values()) == pytest.approx(1.0)
        assert result.n_views == 1

    def test_config_save_load_denoise_field(self, tmp_path):
        """denoise_covariance field persists through save/load cycle."""
        from sibyl.trading.portfolio_allocator import (
            BlackLittermanAllocator,
            PortfolioConfig,
        )

        config = PortfolioConfig(denoise_covariance=False)
        allocator = BlackLittermanAllocator(config=config)
        path = tmp_path / "allocator.json"
        allocator.save(path)

        loaded = BlackLittermanAllocator.load(path)
        assert loaded._config.denoise_covariance is False
