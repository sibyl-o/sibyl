"""Marchenko-Pastur random matrix theory covariance denoising.

De Prado (2020) *Machine Learning for Asset Managers*, Ch. 2.

Two operations:

1. **denoise_covariance** — replace noise eigenvalues (below the
   Marchenko-Pastur upper bound) with their mean, preserving the
   signal subspace.

2. **detone_covariance** — remove the top eigenvalue(s) (market factor)
   to expose idiosyncratic structure.  Useful for correlation-based
   allocation; optional, not wired by default.

Both functions guarantee a positive semi-definite output.
"""

from __future__ import annotations

import logging

import numpy as np

logger = logging.getLogger(__name__)


def _mp_upper_bound(n_features: int, n_observations: int, sigma_sq: float) -> float:
    """Marchenko-Pastur upper bound for noise eigenvalues.

    λ+ = σ² (1 + √(p/n))²

    Args:
        n_features: Number of features (p).
        n_observations: Number of observations (n).
        sigma_sq: Noise variance estimate (σ²).

    Returns:
        Upper bound λ+.
    """
    q = n_features / n_observations
    return float(sigma_sq * (1.0 + np.sqrt(q)) ** 2)


def denoise_covariance(cov: np.ndarray, n_observations: int) -> np.ndarray:
    """Marchenko-Pastur random matrix theory denoising.

    Algorithm:
        1. Compute eigenvalues λ and eigenvectors V of *cov*.
        2. Marchenko-Pastur upper bound: λ+ = σ²(1 + √(p/n))²
           where p = n_features, n = n_observations,
           σ² = median(λ) (robust noise estimate).
        3. Replace eigenvalues below λ+ with their mean (noise averaging).
        4. Reconstruct: V @ diag(λ_denoised) @ V.T
        5. Ensure positive semi-definite (clip eigenvalues ≥ 1e-10).

    Returns *cov* unchanged when ``n_observations <= n_features``
    (Marchenko-Pastur requires n > p).

    Args:
        cov: Square covariance matrix (p × p).
        n_observations: Number of observations used to estimate *cov*.

    Returns:
        Denoised covariance matrix (p × p), guaranteed PSD.
    """
    cov = np.asarray(cov, dtype=np.float64)
    n_features = cov.shape[0]

    if cov.ndim != 2 or cov.shape[0] != cov.shape[1]:
        raise ValueError("cov must be a square 2-D matrix")

    # MP doesn't apply when n_obs <= p
    if n_observations <= n_features:
        logger.debug(
            "n_observations (%d) <= n_features (%d); skipping denoising",
            n_observations,
            n_features,
        )
        return cov.copy()

    # Eigen-decompose (symmetric → use eigh for numerical stability)
    eigenvalues, eigenvectors = np.linalg.eigh(cov)

    # Robust noise variance estimate: median eigenvalue
    sigma_sq = float(np.median(eigenvalues))
    # Guard against non-positive median (e.g. near-zero or degenerate matrix)
    if sigma_sq <= 0.0:
        sigma_sq = float(np.mean(np.maximum(eigenvalues, 0.0))) or 1e-10

    lambda_plus = _mp_upper_bound(n_features, n_observations, sigma_sq)

    # Identify noise eigenvalues (those at or below the MP bound)
    noise_mask = eigenvalues <= lambda_plus
    n_noise = int(noise_mask.sum())

    if n_noise == 0:
        # All eigenvalues above noise floor — nothing to denoise
        logger.debug("No noise eigenvalues found; returning original")
        denoised_eigenvalues = eigenvalues.copy()
    elif n_noise == len(eigenvalues):
        # All eigenvalues are noise — shrink to their mean
        mean_noise = float(np.mean(eigenvalues[noise_mask]))
        denoised_eigenvalues = np.full_like(eigenvalues, mean_noise)
        logger.debug("All %d eigenvalues below MP bound; averaged to %.6f", n_noise, mean_noise)
    else:
        denoised_eigenvalues = eigenvalues.copy()
        mean_noise = float(np.mean(eigenvalues[noise_mask]))
        denoised_eigenvalues[noise_mask] = mean_noise
        logger.debug(
            "Denoised %d/%d eigenvalues (MP bound=%.6f, noise avg=%.6f)",
            n_noise,
            n_features,
            lambda_plus,
            mean_noise,
        )

    # Guarantee PSD: clip eigenvalues to small positive floor
    denoised_eigenvalues = np.maximum(denoised_eigenvalues, 1e-10)

    # Reconstruct: V @ diag(λ) @ V.T
    result = eigenvectors @ np.diag(denoised_eigenvalues) @ eigenvectors.T

    # Enforce exact symmetry (numerical round-off)
    result = (result + result.T) / 2.0

    return np.asarray(result)


def detone_covariance(cov: np.ndarray, n_remove: int = 1) -> np.ndarray:
    """Remove top eigenvalues (market factor) to isolate idiosyncratic structure.

    Useful for correlation-based allocation where the dominant market
    factor obscures relative domain differences.

    Args:
        cov: Square covariance matrix (p × p).
        n_remove: Number of top eigenvalues to zero out (default 1 = market factor).

    Returns:
        Detoned covariance matrix (p × p), guaranteed PSD.
    """
    cov = np.asarray(cov, dtype=np.float64)

    if cov.ndim != 2 or cov.shape[0] != cov.shape[1]:
        raise ValueError("cov must be a square 2-D matrix")

    n_features = cov.shape[0]
    if n_remove <= 0:
        return cov.copy()
    if n_remove >= n_features:
        raise ValueError(
            f"n_remove ({n_remove}) must be less than matrix size ({n_features})"
        )

    eigenvalues, eigenvectors = np.linalg.eigh(cov)

    # eigh returns eigenvalues in ascending order — top are at the end
    detoned = eigenvalues.copy()
    detoned[-n_remove:] = 0.0

    # Guarantee PSD
    detoned = np.maximum(detoned, 1e-10)

    result = eigenvectors @ np.diag(detoned) @ eigenvectors.T
    result = (result + result.T) / 2.0

    logger.debug("Detoned covariance: removed top %d eigenvalues", n_remove)
    return np.asarray(result)
