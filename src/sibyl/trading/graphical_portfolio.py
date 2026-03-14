"""Graphical LASSO sparse precision matrix portfolio optimizer.

Estimates a sparse inverse covariance (precision) matrix via the graphical
LASSO algorithm, then derives minimum-variance portfolio weights from the
graph structure.  Sparsity in the precision matrix encodes conditional
independence between assets -- zero entries mean two assets are conditionally
independent given all others, yielding a cleaner signal for portfolio
construction than full sample covariance.

The precision-to-weights mapping follows Goto & Xu (2015): weights are
proportional to row sums of the precision matrix, which corresponds to the
minimum-variance portfolio under the estimated covariance.

Usage:
    optimizer = GraphicalPortfolioOptimizer()
    result = optimizer.optimize(returns_df)
    print(result.weights)   # {"BTC": 0.12, "ETH": 0.08, ...}
    print(result.sparsity_ratio)  # 0.43

References
----------
- Friedman, J., Hastie, T. & Tibshirani, R. (2008). "Sparse inverse
  covariance estimation with the graphical lasso." *Biostatistics*
  9(3):432-441.
- Goto, S. & Xu, Y. (2015). "Improving Mean Variance Optimization through
  Sparse Hedging Restrictions." *Journal of Financial and Quantitative
  Analysis* 50(6):1415-1441.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class GraphicalPortfolioConfig:
    """Configuration for :class:`GraphicalPortfolioOptimizer`."""

    alpha_lasso: float = 0.1
    max_iter: int = 500
    tol: float = 1e-4
    min_weight: float = 0.0
    max_weight: float = 0.15
    min_observations: int = 60


@dataclass
class GraphicalPortfolioResult:
    """Output of :meth:`GraphicalPortfolioOptimizer.optimize`."""

    weights: dict[str, float] = field(default_factory=dict)
    precision_matrix: np.ndarray = field(default_factory=lambda: np.array([]))
    covariance_matrix: np.ndarray = field(default_factory=lambda: np.array([]))
    sparsity_ratio: float = 0.0
    condition_number: float = 0.0
    n_edges: int = 0


class GraphicalPortfolioOptimizer:
    """Sparse precision matrix portfolio optimizer via graphical LASSO.

    Algorithm
    ---------
    1. Compute sample covariance from return data.
    2. Estimate sparse precision matrix via coordinate-descent GLASSO
       (Friedman, Hastie & Tibshirani, 2008).
    3. Derive minimum-variance weights from precision matrix row sums
       (Goto & Xu, 2015).
    4. Clip to ``[min_weight, max_weight]`` and renormalize to sum = 1.
    """

    def __init__(self, config: GraphicalPortfolioConfig | None = None) -> None:
        self._config = config or GraphicalPortfolioConfig()

    def optimize(
        self,
        returns: pd.DataFrame | np.ndarray,
        asset_names: list[str] | None = None,
    ) -> GraphicalPortfolioResult:
        """Estimate sparse precision matrix and derive portfolio weights.

        Parameters
        ----------
        returns:
            T x p matrix of asset returns (rows = observations, cols = assets).
        asset_names:
            Optional asset labels.  Inferred from DataFrame columns when
            *returns* is a :class:`~pandas.DataFrame`.

        Returns
        -------
        GraphicalPortfolioResult
            Weights, precision/covariance matrices, and graph diagnostics.

        Raises
        ------
        ValueError
            If fewer than ``config.min_observations`` rows are provided, or
            if the number of assets is < 1.
        """
        if isinstance(returns, pd.DataFrame):
            if asset_names is None:
                asset_names = [str(c) for c in returns.columns]
            X = returns.values.astype(np.float64)
        else:
            X = np.asarray(returns, dtype=np.float64)

        n_obs, n_assets = X.shape

        if n_obs < self._config.min_observations:
            raise ValueError(
                f"Need at least {self._config.min_observations} observations, "
                f"got {n_obs}"
            )
        if n_assets < 1:
            raise ValueError("Need at least 1 asset")

        if asset_names is None:
            asset_names = [f"asset_{i}" for i in range(n_assets)]

        if len(asset_names) != n_assets:
            raise ValueError(
                f"asset_names length ({len(asset_names)}) != number of assets ({n_assets})"
            )

        # Single asset edge case
        if n_assets == 1:
            var = float(np.var(X[:, 0], ddof=1))
            prec_val = 1.0 / var if var > 0 else 1.0
            precision = np.array([[prec_val]])
            covariance = np.array([[var if var > 0 else 1.0]])
            return GraphicalPortfolioResult(
                weights={asset_names[0]: 1.0},
                precision_matrix=precision,
                covariance_matrix=covariance,
                sparsity_ratio=0.0,
                condition_number=1.0,
                n_edges=0,
            )

        # Sample covariance (unbiased)
        S = np.cov(X, rowvar=False)

        # GLASSO
        precision, covariance = self._graphical_lasso(S)

        # Weights from precision matrix
        raw_weights = self._precision_to_weights(precision)

        weights_dict = {
            name: float(w) for name, w in zip(asset_names, raw_weights)
        }

        sparsity = self._compute_sparsity(precision)
        cond = float(np.linalg.cond(covariance))

        # Count non-zero off-diagonal entries (each pair counted once)
        off_diag_mask = ~np.eye(n_assets, dtype=bool)
        n_edges = int(np.sum(np.abs(precision[off_diag_mask]) > self._config.tol)) // 2

        logger.info(
            "graphical_portfolio_optimized",
            n_assets=n_assets,
            n_obs=n_obs,
            sparsity=round(sparsity, 4),
            n_edges=n_edges,
            condition_number=round(cond, 2),
        )

        return GraphicalPortfolioResult(
            weights=weights_dict,
            precision_matrix=precision,
            covariance_matrix=covariance,
            sparsity_ratio=sparsity,
            condition_number=cond,
            n_edges=n_edges,
        )

    def _graphical_lasso(
        self, S: np.ndarray
    ) -> tuple[np.ndarray, np.ndarray]:
        """Coordinate descent graphical LASSO (Friedman et al. 2008).

        Estimates a sparse precision matrix Theta = Sigma^{-1} by solving:

            max_Theta  log det(Theta) - tr(S Theta) - alpha ||Theta||_1

        via block coordinate descent.  For each variable j, the algorithm
        solves a LASSO regression of variable j on the remaining p-1
        variables, using the current covariance estimate as the design
        matrix.

        Parameters
        ----------
        S : np.ndarray
            p x p sample covariance matrix.

        Returns
        -------
        tuple[np.ndarray, np.ndarray]
            (precision_matrix, covariance_matrix)
        """
        p = S.shape[0]
        alpha = self._config.alpha_lasso

        # Initialize W (covariance estimate) = S + alpha * I for PD guarantee
        W = S.copy() + alpha * np.eye(p)
        Theta = np.linalg.inv(W)

        for iteration in range(self._config.max_iter):
            W_old = W.copy()

            for j in range(p):
                # Partition: solve for column j
                # idx = all indices except j
                idx = list(range(j)) + list(range(j + 1, p))

                # W_11 = W[idx][:, idx], s_12 = S[idx, j]
                W_11 = W[np.ix_(idx, idx)]
                s_12 = S[idx, j]

                # Solve LASSO subproblem for beta
                beta = self._coordinate_descent_lasso(
                    W_11, s_12, alpha
                )

                # Update W column/row j
                w_12 = W_11 @ beta
                W[idx, j] = w_12
                W[j, idx] = w_12

            # Check convergence: max change in W
            diff = np.max(np.abs(W - W_old))
            if diff < self._config.tol:
                logger.debug(
                    "glasso_converged", iteration=iteration + 1, diff=diff
                )
                break
        else:
            logger.warning(
                "glasso_max_iter_reached",
                max_iter=self._config.max_iter,
                final_diff=float(diff),
            )

        # Compute precision from final W using cached betas from the
        # last convergence sweep (Friedman et al. 2008, eq. 9-11).
        # Re-solve each column using the converged W_11 as Gram matrix
        # and the converged w_12 as target (not S).
        Theta = np.zeros((p, p))
        for j in range(p):
            idx = list(range(j)) + list(range(j + 1, p))
            W_11 = W[np.ix_(idx, idx)]
            w_12 = W[idx, j]

            # Use converged w_12 as target (not raw S column).
            beta = self._coordinate_descent_lasso(
                W_11, w_12, alpha
            )

            denom = W[j, j] - w_12 @ beta
            theta_jj = 1.0 / max(denom, 1e-10)  # numerical floor
            Theta[j, j] = theta_jj
            Theta[idx, j] = -beta * theta_jj
            Theta[j, idx] = -beta * theta_jj

        # Symmetrize
        Theta = (Theta + Theta.T) / 2.0

        return Theta, W

    def _coordinate_descent_lasso(
        self, W_11: np.ndarray, s_12: np.ndarray, rho: float
    ) -> np.ndarray:
        """Solve the LASSO subproblem for one row/column.

        Minimizes  0.5 * beta^T W_11 beta - s_12^T beta + rho ||beta||_1
        via cyclic coordinate descent.

        Parameters
        ----------
        W_11 : np.ndarray
            (p-1) x (p-1) covariance submatrix (acts as Gram matrix).
        s_12 : np.ndarray
            (p-1,) covariance vector between target and others.
        rho : float
            L1 penalty.

        Returns
        -------
        np.ndarray
            (p-1,) solution vector.
        """
        q = len(s_12)
        beta = np.zeros(q)

        # Inner loop: cap at 200 iterations (independent of outer max_iter).
        max_inner = min(200, self._config.max_iter)
        for _ in range(max_inner):
            beta_old = beta.copy()
            for k in range(q):
                # Partial residual
                r_k = s_12[k] - W_11[k, :] @ beta + W_11[k, k] * beta[k]
                # Coordinate update with soft thresholding
                beta[k] = self._soft_threshold(r_k, rho) / W_11[k, k]

            if np.max(np.abs(beta - beta_old)) < self._config.tol:
                break

        return beta

    def _precision_to_weights(self, precision: np.ndarray) -> np.ndarray:
        """Derive minimum-variance weights from precision matrix.

        Weights are proportional to the row sums of the precision matrix,
        which yields the minimum-variance portfolio (Goto & Xu, 2015).
        Results are clipped to ``[min_weight, max_weight]`` and renormalized.

        Parameters
        ----------
        precision : np.ndarray
            p x p sparse precision matrix.

        Returns
        -------
        np.ndarray
            (p,) weight vector summing to 1.
        """
        row_sums = precision.sum(axis=1)

        # Handle negative row sums: fall back to equal weights with warning.
        # Negative row sums indicate the long-only MV approximation is invalid.
        if np.any(row_sums < 0) or np.all(row_sums <= 0):
            p = len(row_sums)
            weights = np.ones(p) / p
            logger.warning(
                "negative_precision_row_sums",
                n_negative=int(np.sum(row_sums < 0)),
                msg="falling back to equal weights",
            )
        else:
            total = row_sums.sum()
            if total < 1e-12:
                weights = np.ones(len(row_sums)) / len(row_sums)
            else:
                weights = row_sums / total

        # Clip and renormalize
        weights = np.clip(weights, self._config.min_weight, self._config.max_weight)
        total = weights.sum()
        if total > 0:
            weights = weights / total

        return weights

    @staticmethod
    def _soft_threshold(x: float, lam: float) -> float:
        """Soft thresholding operator: sign(x) * max(|x| - lam, 0)."""
        if x > lam:
            return x - lam
        elif x < -lam:
            return x + lam
        else:
            return 0.0

    @staticmethod
    def _compute_sparsity(precision: np.ndarray) -> float:
        """Fraction of near-zero entries in the precision matrix.

        Diagonal entries are excluded (they are always non-zero for a
        valid precision matrix).
        """
        p = precision.shape[0]
        if p <= 1:
            return 0.0
        off_diag = precision[~np.eye(p, dtype=bool)]
        n_zero = np.sum(np.abs(off_diag) < 1e-8)
        return float(n_zero) / len(off_diag)
