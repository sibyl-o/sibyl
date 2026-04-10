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
import time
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
        self._weights: dict[str, float] = {d: 1.0 / self._n for d in self._domains}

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
                pnl_matrix = np.column_stack(
                    [domain_pnls.get(d, np.zeros(min_len))[:min_len] for d in self._domains]
                )
                raw_cov = np.cov(pnl_matrix, rowvar=False)

                # Zero-PnL domains create singular/zero-variance columns —
                # add ridge regularization proportional to mean diagonal to
                # keep the matrix invertible for Black-Litterman.
                diag_mean = max(float(np.diag(raw_cov).mean()), 1e-8)
                raw_cov += np.eye(self._n) * (diag_mean * 1e-4)

                # Marchenko-Pastur denoising (requires n > p)
                if self._config.denoise_covariance and min_len > self._n:
                    from sibyl.trading.covariance_denoising import (
                        denoise_covariance,
                    )

                    self._cov = denoise_covariance(raw_cov, min_len)
                    logger.info(
                        "Updated BL covariance from tracker "
                        "(%d domains, %d observations, denoised)",
                        len(domain_pnls),
                        min_len,
                    )
                else:
                    self._cov = raw_cov
                    logger.info(
                        "Updated BL covariance from tracker (%d domains, %d observations)",
                        len(domain_pnls),
                        min_len,
                    )
                self._cov_updated_at = time.monotonic()
        except Exception:
            logger.warning(
                "Failed to update covariance from tracker — stale covariance "
                "may remain (last update: %.0fs ago)",
                time.monotonic() - getattr(self, "_cov_updated_at", 0.0),
                exc_info=True,
            )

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
            Q = np.zeros(n_views)  # View returns
            omega_diag = np.zeros(n_views)  # View uncertainty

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
        # NOTE: Negative raw weights (short signals from posterior_returns)
        # are clipped to min_weight.  This is intentional — Sibyl trades
        # long-only prediction-market contracts, so negative allocations
        # are not actionable.  The clipping converts "avoid" signals into
        # minimum-weight positions rather than zero, preserving
        # diversification.  If short selling becomes available, replace
        # np.clip with a long/short-aware constraint.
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

        self._weights = {d: float(constrained[i]) for i, d in enumerate(self._domains)}

        eq_returns_dict = {d: float(pi[i]) for i, d in enumerate(self._domains)}
        post_returns_dict = {d: float(posterior_returns[i]) for i, d in enumerate(self._domains)}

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

        Trading C4: Returns 0.0 for unknown domains (was 1.0 = full allocation).
        """
        return self._weights.get(domain, 0.0)

    # -- Persistence ------------------------------------------------------

    def save(self, path: Path) -> None:
        data = {
            "domains": self._domains,
            "weights": self._weights,
            "views": {d: {"edge": e, "confidence": c} for d, (e, c) in self._views.items()},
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

    @staticmethod
    def _equilibrium_weights_static(
        config: PortfolioConfig,
        tracker: Any,
        domains: list[str],
        n: int,
    ) -> np.ndarray:
        """Compute equilibrium weights (static helper for reuse)."""
        if config.equilibrium_method == "tracker" and tracker is not None:
            try:
                tracker_weights = np.zeros(n)
                total_accuracy = 0.0
                for i, domain in enumerate(domains):
                    acc = getattr(
                        tracker,
                        "get_domain_accuracy",
                        lambda d: None,
                    )(domain)
                    if acc is not None and acc > 0:
                        tracker_weights[i] = acc
                        total_accuracy += acc

                if total_accuracy > 0:
                    tracker_weights /= total_accuracy
                    return tracker_weights
            except Exception:
                logger.debug("Tracker equilibrium failed, using equal", exc_info=True)

        return np.full(n, 1.0 / n)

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
                        self._tracker,
                        "get_domain_accuracy",
                        lambda d: None,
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


class HRPAllocator:
    """Hierarchical Risk Parity allocator (Lopez de Prado).

    Allocates capital across domains using recursive bisection on a
    hierarchically-clustered covariance matrix.  Unlike Black-Litterman
    this requires no equilibrium or views -- only a return history per
    domain.

    Algorithm:
        1. Build return matrix from domain return histories
        2. Compute covariance and correlation matrices
        3. Distance matrix: sqrt(0.5 * (1 - corr))
        4. Hierarchical clustering via single-linkage
        5. Leaf ordering from dendrogram
        6. Recursive bisection: inverse-variance weights along dendrogram
        7. Clip to [min_weight, max_weight] and renormalize

    Args:
        config: Portfolio configuration (uses min_weight, max_weight).
    """

    def __init__(self, config: PortfolioConfig | None = None) -> None:
        self._config = config or PortfolioConfig()
        self._domains = list(self._config.domains)
        self._weights: dict[str, float] = {}

    def allocate(self, returns: dict[str, list[float]]) -> AllocationResult:
        """Compute HRP weights from domain return histories.

        Args:
            returns: Mapping of domain name to list of period returns.
                     All lists should have the same length.

        Returns:
            AllocationResult with HRP-derived weights.
        """
        domains = [d for d in self._domains if d in returns]
        n = len(domains)

        # Edge case: no domains
        if n == 0:
            self._weights = {}
            return AllocationResult(
                weights={},
                posterior_returns={},
                equilibrium_returns={},
                n_views=0,
            )

        # Edge case: single domain
        if n == 1:
            self._weights = {domains[0]: 1.0}
            return AllocationResult(
                weights={domains[0]: 1.0},
                posterior_returns={domains[0]: 0.0},
                equilibrium_returns={domains[0]: 0.0},
                n_views=0,
            )

        # Check minimum data points
        min_len = min(len(returns[d]) for d in domains)
        if min_len < 2:
            eq = 1.0 / n
            w = {d: eq for d in domains}
            self._weights = w
            return AllocationResult(
                weights=w,
                posterior_returns={d: 0.0 for d in domains},
                equilibrium_returns={d: 0.0 for d in domains},
                n_views=0,
            )

        # Build return matrix (observations x domains)
        ret_matrix = np.column_stack(
            [np.array(returns[d][:min_len], dtype=np.float64) for d in domains]
        )

        # Covariance and correlation
        cov = np.cov(ret_matrix, rowvar=False)
        # Handle 1D edge (np.cov returns scalar for single column)
        if cov.ndim == 0:
            cov = np.array([[float(cov)]])

        # Add epsilon for zero-variance domains
        diag = np.diag(cov)
        zero_mask = diag < 1e-16
        if zero_mask.any():
            cov[zero_mask, zero_mask] = 1e-10

        std = np.sqrt(np.diag(cov))
        std[std < 1e-10] = 1e-10
        corr = cov / np.outer(std, std)
        np.clip(corr, -1.0, 1.0, out=corr)

        # Distance matrix
        dist = np.sqrt(0.5 * (1.0 - corr))
        np.fill_diagonal(dist, 0.0)

        # Hierarchical clustering
        from scipy.cluster.hierarchy import leaves_list, linkage
        from scipy.spatial.distance import squareform

        condensed = squareform(dist, checks=False)
        link = linkage(condensed, method="single")
        order = list(leaves_list(link))

        # Recursive bisection
        raw_weights = self._recursive_bisection(cov, order)

        # Map back to domain names
        w = {domains[order[i]]: raw_weights[i] for i in range(n)}

        # Clip and renormalize
        w = self._clip_and_renormalize(w)
        self._weights = w

        # Mean returns for reporting
        mean_returns = {d: float(np.mean(returns[d][:min_len])) for d in domains}

        logger.info(
            "HRP allocation: %s",
            {d: f"{v:.3f}" for d, v in w.items()},
        )

        return AllocationResult(
            weights=dict(w),
            posterior_returns=mean_returns,
            equilibrium_returns=mean_returns,
            n_views=0,
        )

    @staticmethod
    def _recursive_bisection(
        cov: np.ndarray,
        order: list[int],
    ) -> list[float]:
        """Assign inverse-variance weights along the dendrogram.

        Args:
            cov: Full covariance matrix (n x n).
            order: Leaf ordering from hierarchical clustering.

        Returns:
            List of weights aligned with *order* (not original indices).
        """
        n = len(order)
        weights = np.ones(n, dtype=np.float64)

        # Stack: (start, end) index pairs into order
        stack = [(0, n)]
        while stack:
            start, end = stack.pop()
            if end - start <= 1:
                continue

            mid = (start + end) // 2
            left_indices = order[start:mid]
            right_indices = order[mid:end]

            # Cluster variance = inverse-variance portfolio variance
            left_var = HRPAllocator._cluster_variance(cov, left_indices)
            right_var = HRPAllocator._cluster_variance(cov, right_indices)

            total_var = left_var + right_var
            if total_var < 1e-16:
                alpha = 0.5
            else:
                alpha = 1.0 - left_var / total_var  # More weight to less risky

            # Scale weights
            weights[start:mid] *= alpha
            weights[mid:end] *= 1.0 - alpha

            stack.append((start, mid))
            stack.append((mid, end))

        return list(weights)

    @staticmethod
    def _cluster_variance(cov: np.ndarray, indices: list[int]) -> float:
        """Compute inverse-variance portfolio variance for a cluster.

        The cluster variance is the variance of the inverse-variance
        weighted portfolio of the assets in the cluster.
        """
        sub_cov = cov[np.ix_(indices, indices)]
        diag = np.diag(sub_cov)
        # Inverse variance weights
        inv_var = 1.0 / np.maximum(diag, 1e-10)
        w = inv_var / inv_var.sum()
        return float(w @ sub_cov @ w)

    def _clip_and_renormalize(self, w: dict[str, float]) -> dict[str, float]:
        """Clip weights to [min_weight, max_weight] and renormalize to 1.0.

        Iterative clip-and-renormalize until convergence (max 50 iters),
        then a final hard clip to guarantee bounds.
        """
        min_w = self._config.min_weight
        max_w = self._config.max_weight

        result = dict(w)
        for _ in range(50):
            clipped = {d: max(min_w, min(max_w, v)) for d, v in result.items()}
            total = sum(clipped.values())
            if total > 0:
                result = {d: v / total for d, v in clipped.items()}
            else:
                eq = 1.0 / len(result)
                result = {d: eq for d in result}
                break

            # Check if converged (all within bounds)
            if all(min_w - 1e-12 <= v <= max_w + 1e-12 for v in result.values()):
                break

        # Final hard clip to guarantee bounds (float precision).
        # After renormalization, weights may slightly exceed max_weight,
        # so we clip once more.  The resulting sum may deviate from 1.0
        # by at most N * float_eps, which is acceptable for allocation.
        result = {d: float(max(min_w, min(max_w, v))) for d, v in result.items()}
        total = sum(result.values())
        if total > 0 and abs(total - 1.0) > 1e-12:
            result = {d: v / total for d, v in result.items()}
            # Re-clip after renormalization to strictly honour max_weight
            result = {d: float(max(min_w, min(max_w, v))) for d, v in result.items()}

        return result

    # -- Persistence ------------------------------------------------------

    def save(self, path: str) -> None:
        """Save allocator state to JSON."""
        data = {
            "type": "hrp",
            "domains": self._domains,
            "weights": self._weights,
            "config": {
                "min_weight": self._config.min_weight,
                "max_weight": self._config.max_weight,
                "risk_aversion": self._config.risk_aversion,
                "tau": self._config.tau,
            },
        }
        Path(path).write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str) -> HRPAllocator:
        """Load allocator state from JSON."""
        data = json.loads(Path(path).read_text())
        cfg_data = data.get("config", {})
        config = PortfolioConfig(
            domains=data.get("domains", list(_DOMAINS)),
            min_weight=cfg_data.get("min_weight", 0.05),
            max_weight=cfg_data.get("max_weight", 0.60),
            risk_aversion=cfg_data.get("risk_aversion", 2.5),
            tau=cfg_data.get("tau", 0.05),
        )
        allocator = cls(config=config)
        allocator._weights = data.get("weights", {})
        return allocator


# =========================================================================
# Entropy Pooling (Meucci 2008)
# =========================================================================


@dataclass(frozen=True)
class EntropyView:
    """A view for entropy pooling.

    Attributes:
        domain: Target domain (e.g. "crypto", "nfl").
        expected_return: Expected return for this domain.
        confidence: View confidence (0-1). Scales constraint tightness.
        view_type: "equality", "inequality_gt", or "inequality_lt".
    """

    domain: str
    expected_return: float
    confidence: float = 0.5
    view_type: str = "equality"


class EntropyPoolingAllocator:
    """Meucci (2008) entropy pooling for distributional view combination.

    Minimizes KL(posterior || prior) subject to linear view constraints.
    More flexible than Black-Litterman: supports inequality views,
    distributional views, and rank-ordered views.

    Reference: Meucci, A. (2008) "Fully Flexible Views: Theory and Practice"

    Parameters
    ----------
    min_weight : float
        Minimum allocation weight per domain.
    max_weight : float
        Maximum allocation weight per domain.
    """

    def __init__(
        self,
        min_weight: float = 0.0,
        max_weight: float = 1.0,
    ) -> None:
        self._min_weight = min_weight
        self._max_weight = max_weight

    def allocate(
        self,
        returns: dict[str, list[float]],
        views: list[EntropyView],
    ) -> AllocationResult:
        """Allocate across domains using entropy pooling.

        Parameters
        ----------
        returns : dict[str, list[float]]
            Historical returns per domain. All lists must have the same length.
        views : list[EntropyView]
            Constraints from models, LLM signals, or market-implied data.

        Returns
        -------
        AllocationResult
            Domain weights summing to 1.0.
        """
        domains = sorted(returns.keys())
        n_domains = len(domains)

        if n_domains == 0:
            return AllocationResult(
                weights={},
                posterior_returns={},
                equilibrium_returns={},
                n_views=0,
            )

        if n_domains == 1:
            d = domains[0]
            eq_ret = float(np.mean(returns[d])) if returns[d] else 0.0
            return AllocationResult(
                weights={d: 1.0},
                posterior_returns={d: eq_ret},
                equilibrium_returns={d: eq_ret},
                n_views=len(views),
            )

        # Build scenario matrix (T × N)
        min_len = min(len(returns[d]) for d in domains)
        X = np.column_stack([np.array(returns[d][:min_len]) for d in domains])
        T, N = X.shape

        # Prior: equal weights (uniform distribution over scenarios)
        prior = np.ones(T) / T

        # Equilibrium returns (prior mean)
        eq_returns = {d: float(np.mean(returns[d][:min_len])) for d in domains}

        if not views:
            # No views → equal allocation (prior)
            w = self._clip_and_renormalize(
                {d: 1.0 / n_domains for d in domains},
            )
            return AllocationResult(
                weights=w,
                posterior_returns=eq_returns,
                equilibrium_returns=eq_returns,
                n_views=0,
            )

        # Build view constraints: H @ E_p[X] = h
        domain_idx = {d: i for i, d in enumerate(domains)}
        H_rows: list[np.ndarray] = []
        h_vals: list[float] = []
        confidences: list[float] = []
        for view in views:
            if view.domain not in domain_idx:
                continue
            row = np.zeros(N)
            row[domain_idx[view.domain]] = 1.0
            H_rows.append(row)
            h_vals.append(view.expected_return)
            confidences.append(view.confidence)

        if not H_rows:
            w = self._clip_and_renormalize(
                {d: 1.0 / n_domains for d in domains},
            )
            return AllocationResult(
                weights=w,
                posterior_returns=eq_returns,
                equilibrium_returns=eq_returns,
                n_views=len(views),
            )

        H = np.array(H_rows)  # (K × N)
        h = np.array(h_vals)  # (K,)
        conf = np.array(confidences)  # (K,)

        # Solve dual problem: find λ that minimizes KL
        # posterior_t ∝ prior_t × exp(λ @ H @ X_t)
        from scipy.optimize import minimize as sp_minimize

        HX = H @ X.T  # (K × T)

        def neg_dual(lam: np.ndarray) -> float:
            """Negative dual objective (to minimize)."""
            scaled_lam = lam * conf
            log_weights = scaled_lam @ HX  # (T,)
            max_lw = log_weights.max()
            log_weights_shifted = log_weights - max_lw
            weights = prior * np.exp(log_weights_shifted)
            Z = weights.sum()
            if Z <= 0:
                return 1e10
            return float(np.log(Z) + max_lw - scaled_lam @ h)

        K = len(H_rows)
        x0 = np.zeros(K)
        result = sp_minimize(neg_dual, x0, method="L-BFGS-B", options={"maxiter": 200})

        # Compute posterior weights
        scaled_lam = result.x * conf
        log_weights = scaled_lam @ HX
        log_weights -= log_weights.max()
        posterior = prior * np.exp(log_weights)
        Z = posterior.sum()
        if Z > 0:
            posterior /= Z
        else:
            posterior = prior

        # Posterior expected returns
        post_returns = posterior @ X  # (N,)
        post_ret_dict = {d: float(post_returns[i]) for i, d in enumerate(domains)}

        # Posterior covariance → inverse-variance weighting
        post_cov = np.cov(X.T, aweights=posterior)
        if post_cov.ndim == 0:
            post_cov = np.array([[float(post_cov)]])

        try:
            diag_var = np.diag(post_cov)
            diag_var = np.maximum(diag_var, 1e-10)
            inv_var = 1.0 / diag_var
            raw_weights = post_returns * inv_var
            # Clip negative weights to zero — long-only constraint.
            # Negative posterior returns indicate domains to avoid;
            # zeroing them out and renormalizing concentrates capital
            # on positive-expected-return domains.
            raw_weights = np.maximum(raw_weights, 0)
            total = raw_weights.sum()
            if total > 0:
                raw_weights /= total
            else:
                raw_weights = np.ones(N) / N
        except Exception:
            raw_weights = np.ones(N) / N

        raw_dict = {d: float(raw_weights[i]) for i, d in enumerate(domains)}
        weights = self._clip_and_renormalize(raw_dict)

        return AllocationResult(
            weights=weights,
            posterior_returns=post_ret_dict,
            equilibrium_returns=eq_returns,
            n_views=len(views),
        )

    def _clip_and_renormalize(
        self,
        weights: dict[str, float],
    ) -> dict[str, float]:
        """Clip weights to [min, max] and renormalize to 1.0.

        Iterates to handle the case where renormalization pushes
        weights back outside bounds.
        """
        w = dict(weights)
        for _ in range(20):  # converges in 2-3 iterations typically
            w = {d: max(self._min_weight, min(self._max_weight, v)) for d, v in w.items()}
            total = sum(w.values())
            if total <= 0:
                n = len(w)
                return {d: 1.0 / n for d in w}
            w = {d: v / total for d, v in w.items()}
            # Check convergence
            if all(self._min_weight - 1e-9 <= v <= self._max_weight + 1e-9 for v in w.values()):
                break
        return w

    def save(self, path: str) -> None:
        """Save configuration to JSON."""
        data = {
            "min_weight": self._min_weight,
            "max_weight": self._max_weight,
        }
        Path(path).write_text(json.dumps(data, indent=2))

    @classmethod
    def load(cls, path: str) -> EntropyPoolingAllocator:
        """Load from JSON."""
        data = json.loads(Path(path).read_text())
        return cls(
            min_weight=data.get("min_weight", 0.0),
            max_weight=data.get("max_weight", 1.0),
        )
