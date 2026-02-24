"""Black-Litterman cross-domain capital allocation.

Uses domain model predictions as views and historical performance as
equilibrium to allocate bankroll across domains (NFL, crypto, economics,
MLB, NHL, weather).

Standard BL formula on a 6×6 domain covariance matrix (trivial numpy
inversion).  Weights constrained to [min_weight, max_weight] per domain,
normalized to 1.0.

Usage:
    allocator = BlackLittermanAllocator()
    allocator.update_views("crypto", expected_edge=0.08, confidence=0.7)
    allocator.update_views("nfl", expected_edge=0.05, confidence=0.6)
    result = allocator.allocate()
    weight = allocator.get_domain_weight("crypto")  # e.g. 0.35
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# All supported domains
_DOMAINS = ["nfl", "crypto", "economics", "mlb", "nhl", "weather"]


@dataclass
class PortfolioConfig:
    """Configuration for Black-Litterman portfolio allocation.

    Attributes:
        domains: List of domains to allocate across.
        risk_aversion: Risk aversion coefficient (delta).
        tau: Scaling factor for prior uncertainty (typically small).
        min_weight: Minimum weight per domain.
        max_weight: Maximum weight per domain.
        equilibrium_method: How to compute equilibrium ("equal" or "tracker").
        denoise_covariance: Apply Marchenko-Pastur RMT denoising to covariance.
    """

    domains: list[str] = field(default_factory=lambda: list(_DOMAINS))
    risk_aversion: float = 2.5
    tau: float = 0.05
    min_weight: float = 0.05
    max_weight: float = 0.60
    equilibrium_method: str = "equal"
    denoise_covariance: bool = True


@dataclass(frozen=True)
class AllocationResult:
    """Result of Black-Litterman portfolio allocation.

    Attributes:
        weights: Dict of domain → weight (sums to 1.0).
        posterior_returns: Expected posterior returns per domain.
        equilibrium_returns: Prior equilibrium returns.
        n_views: Number of active views.
    """

    weights: dict[str, float]
    posterior_returns: dict[str, float]
    equilibrium_returns: dict[str, float]
    n_views: int


class BlackLittermanAllocator:
    """Cross-domain capital allocation using Black-Litterman.

    Args:
        config: Portfolio configuration.
        tracker: Optional PerModelTracker for equilibrium from realized P&L.
    """

    def __init__(
        self,
        config: PortfolioConfig | None = None,
        tracker: Any = None,
    ) -> None:
        self._config = config or PortfolioConfig()
        self._tracker = tracker
        self._domains = list(self._config.domains)
        self._n = len(self._domains)

        # Views: domain → (expected_edge, confidence)
        self._views: dict[str, tuple[float, float]] = {}

        # Cached weights (updated on allocate())
        self._weights: dict[str, float] = {
            d: 1.0 / self._n for d in self._domains
        }

        # Historical covariance (estimated or assumed)
        self._cov: np.ndarray = np.eye(self._n) * 0.01

    @property
    def domains(self) -> list[str]:
        return list(self._domains)

    def update_views(
        self,
        domain: str,
        expected_edge: float,
        confidence: float,
    ) -> None:
        """Update the view (expected edge) for a domain.

        Args:
            domain: Domain name (e.g., "crypto").
            expected_edge: Expected edge as a fraction (e.g., 0.08 = 8%).
            confidence: View confidence in [0, 1].
        """
        if domain not in self._domains:
            logger.debug("Unknown domain %s, ignoring view", domain)
            return
        self._views[domain] = (expected_edge, max(0.01, min(1.0, confidence)))

    def update_from_tracker(self) -> None:
        """Pull equilibrium data from PerModelTracker if available.

        Updates the covariance matrix from realized per-domain P&L.
        """
        if self._tracker is None:
            return

        try:
            domain_pnls = {}
            for domain in self._domains:
                pnl = getattr(self._tracker, "get_domain_pnl", lambda d: None)(domain)
                if pnl is not None and len(pnl) > 1:
                    domain_pnls[domain] = np.array(pnl, dtype=np.float64)

            if len(domain_pnls) >= 2:
                # Build covariance from realized P&L
                min_len = min(len(v) for v in domain_pnls.values())
                pnl_matrix = np.column_stack([
                    domain_pnls.get(d, np.zeros(min_len))[:min_len]
                    for d in self._domains
                ])
                raw_cov = np.cov(pnl_matrix, rowvar=False)
                # Regularize
                raw_cov += np.eye(self._n) * 1e-6

                # Marchenko-Pastur denoising (requires n > p)
                if self._config.denoise_covariance and min_len > self._n:
                    from sibyl.trading.covariance_denoising import (
                        denoise_covariance,
                    )

                    self._cov = denoise_covariance(raw_cov, min_len)
                    logger.info(
                        "Updated BL covariance from tracker "
                        "(%d domains, %d observations, denoised)",
                        len(domain_pnls), min_len,
                    )
                else:
                    self._cov = raw_cov
                    logger.info(
                        "Updated BL covariance from tracker (%d domains, %d observations)",
                        len(domain_pnls), min_len,
                    )
        except Exception:
            logger.debug("Failed to update from tracker", exc_info=True)

    def allocate(self) -> AllocationResult:
        """Compute Black-Litterman posterior weights.

        Returns:
            AllocationResult with constrained weights.
        """
        delta = self._config.risk_aversion
        tau = self._config.tau
        sigma = self._cov

        # Step 1: Equilibrium returns
        eq_weights = self._equilibrium_weights()
        pi = delta * sigma @ eq_weights  # Implied equilibrium returns

        # Step 2: Views
        if self._views:
            n_views = len(self._views)
            P = np.zeros((n_views, self._n))  # Pick matrix
            Q = np.zeros(n_views)              # View returns
            omega_diag = np.zeros(n_views)     # View uncertainty

            for i, (domain, (edge, conf)) in enumerate(self._views.items()):
                idx = self._domains.index(domain)
                P[i, idx] = 1.0
                Q[i] = edge
                # Omega: view uncertainty = tau * sigma_ii * (1/conf - 1)
                omega_diag[i] = tau * sigma[idx, idx] * (1.0 / conf - 1.0 + 1e-6)

            # BL posterior: E[R] = [(tau*Sigma)^-1 + P'*Omega^-1*P]^-1
            #                       * [(tau*Sigma)^-1*pi + P'*Omega^-1*Q]
            tau_sigma_inv = np.linalg.inv(tau * sigma + np.eye(self._n) * 1e-8)
            omega_inv = np.diag(1.0 / (omega_diag + 1e-8))

            posterior_precision = tau_sigma_inv + P.T @ omega_inv @ P
            posterior_mean_term = tau_sigma_inv @ pi + P.T @ omega_inv @ Q

            posterior_returns = np.linalg.solve(posterior_precision, posterior_mean_term)
        else:
            posterior_returns = pi
            n_views = 0

        # Step 3: Optimal weights from posterior returns
        sigma_inv = np.linalg.inv(sigma + np.eye(self._n) * 1e-8)
        raw_weights = sigma_inv @ posterior_returns / delta

        # Step 4: Constrain and normalize
        constrained = np.clip(
            raw_weights,
            self._config.min_weight,
            self._config.max_weight,
        )
        total = constrained.sum()
        if total > 0:
            constrained = constrained / total
        else:
            constrained = np.full(self._n, 1.0 / self._n)

        self._weights = {
            d: float(constrained[i]) for i, d in enumerate(self._domains)
        }

        eq_returns_dict = {d: float(pi[i]) for i, d in enumerate(self._domains)}
        post_returns_dict = {
            d: float(posterior_returns[i]) for i, d in enumerate(self._domains)
        }

        logger.info(
            "BL allocation: %s (views=%d)",
            {d: f"{w:.2f}" for d, w in self._weights.items()},
            n_views,
        )

        return AllocationResult(
            weights=dict(self._weights),
            posterior_returns=post_returns_dict,
            equilibrium_returns=eq_returns_dict,
            n_views=n_views,
        )

    def get_domain_weight(self, domain: str) -> float:
        """Get the current weight for a domain.

        Returns 1.0 for unknown domains (no scaling).
        """
        return self._weights.get(domain, 1.0)

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        data = {
            "domains": self._domains,
            "weights": self._weights,
            "views": {
                d: {"edge": e, "confidence": c}
                for d, (e, c) in self._views.items()
            },
            "cov": self._cov.tolist(),
            "config": {
                "risk_aversion": self._config.risk_aversion,
                "tau": self._config.tau,
                "min_weight": self._config.min_weight,
                "max_weight": self._config.max_weight,
                "equilibrium_method": self._config.equilibrium_method,
                "denoise_covariance": self._config.denoise_covariance,
            },
        }
        path.write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: Path) -> BlackLittermanAllocator:
        data = json.loads(path.read_text())
        cfg_data = data.get("config", {})
        config = PortfolioConfig(
            domains=data.get("domains", list(_DOMAINS)),
            risk_aversion=cfg_data.get("risk_aversion", 2.5),
            tau=cfg_data.get("tau", 0.05),
            min_weight=cfg_data.get("min_weight", 0.05),
            max_weight=cfg_data.get("max_weight", 0.60),
            equilibrium_method=cfg_data.get("equilibrium_method", "equal"),
            denoise_covariance=cfg_data.get("denoise_covariance", True),
        )
        allocator = cls(config=config)
        allocator._weights = data.get("weights", allocator._weights)
        allocator._cov = np.array(data.get("cov", allocator._cov.tolist()))

        for domain, view_data in data.get("views", {}).items():
            allocator._views[domain] = (view_data["edge"], view_data["confidence"])

        return allocator

    # -- Internal ---------------------------------------------------------

    def _equilibrium_weights(self) -> np.ndarray:
        """Compute equilibrium weights.

        Either equal-weighted or from PerModelTracker historical performance.
        """
        if self._config.equilibrium_method == "tracker" and self._tracker is not None:
            try:
                tracker_weights = np.zeros(self._n)
                total_accuracy = 0.0
                for i, domain in enumerate(self._domains):
                    acc = getattr(
                        self._tracker, "get_domain_accuracy", lambda d: None,
                    )(domain)
                    if acc is not None and acc > 0:
                        tracker_weights[i] = acc
                        total_accuracy += acc

                if total_accuracy > 0:
                    tracker_weights /= total_accuracy
                    return tracker_weights
            except Exception:
                logger.debug("Tracker equilibrium failed, using equal", exc_info=True)

        # Default: equal-weighted
        return np.full(self._n, 1.0 / self._n)
