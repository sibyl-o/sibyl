"""Cheap, parameter-free baselines scored against the market ladder (spec P0-7)."""

from __future__ import annotations

from dataclasses import dataclass
from math import log, sqrt
from typing import Protocol

import numpy as np
from scipy.special import ndtr  # scipy>=1.17 is a declared dependency
from scipy.stats import poisson


class ExceedanceModel(Protocol):
    def exceedance(self, thresholds: np.ndarray) -> np.ndarray: ...


def _norm_sf(z: np.ndarray) -> np.ndarray:
    return np.asarray(1.0 - ndtr(np.asarray(z, dtype=float)), dtype=float)


@dataclass(frozen=True)
class LogNormalModel:
    mu: float  # log-scale location
    sigma: float

    def exceedance(self, thresholds: np.ndarray) -> np.ndarray:
        t = np.maximum(np.asarray(thresholds, dtype=float), 1e-6)
        return _norm_sf((np.log(t) - self.mu) / self.sigma)


@dataclass(frozen=True)
class PoissonModel:
    lam: float

    def exceedance(self, thresholds: np.ndarray) -> np.ndarray:
        # P(Y > t) = P(Y >= floor(t)+1) = poisson.sf(floor(t), lam); numerically stable
        k = np.floor(np.asarray(thresholds, dtype=float))
        return np.asarray(np.clip(poisson.sf(k, self.lam), 0.0, 1.0), dtype=float)


def empirical_player(
    history: np.ndarray, *, prior_mean: float, prior_sd: float, n_prior: float = 4.0
) -> ExceedanceModel:
    """Shrunk lognormal on the player's trailing same-stat games; prior = position/season mean."""
    h = np.asarray(history, dtype=float)
    h = h[h > 0]
    pm = log(max(prior_mean, 1.0)) - 0.5 * log(1 + (prior_sd / max(prior_mean, 1.0)) ** 2)
    ps = sqrt(log(1 + (prior_sd / max(prior_mean, 1.0)) ** 2))
    if h.size == 0:
        return LogNormalModel(pm, ps)
    lh = np.log(h)
    n = h.size
    mu = (n * lh.mean() + n_prior * pm) / (n + n_prior)
    sd = sqrt((n * lh.var(ddof=0) + n_prior * ps**2) / (n + n_prior)) if n > 1 else ps
    return LogNormalModel(mu, max(sd, 0.05))


def empirical_count(
    history: np.ndarray, *, prior_mean: float, n_prior: float = 4.0
) -> ExceedanceModel:
    h = np.asarray(history, dtype=float)
    lam = (h.sum() + n_prior * prior_mean) / (h.size + n_prior)
    return PoissonModel(max(lam, 1e-3))


def sportsbook_anchor(line: float, over_prob: float, *, scale: float) -> ExceedanceModel:
    """Lognormal with P(Y > line) = over_prob and log-sd = scale (from player_game_stats
    residuals)."""
    from statistics import NormalDist

    z = NormalDist().inv_cdf(1.0 - over_prob)  # P(Z > z) = over_prob
    mu = log(max(line, 1e-6)) - z * scale
    return LogNormalModel(mu, scale)
