"""SDF cross-domain spillover analyzer (Diebold-Yilmaz 2012).

Measures how shocks in one domain (crypto, rates, commodities, FX)
propagate to equity returns via VAR-based forecast error variance
decomposition (FEVD).

The spillover index quantifies the fraction of forecast error variance
attributable to cross-domain shocks.  Directional decomposition reveals
which domains are net transmitters vs. receivers of volatility.

Reference:
    Diebold, F.X. & Yilmaz, K. (2012). Better to Give than to Receive:
    Predictive Directional Measurement of Volatility Spillovers.
    International Journal of Forecasting, 28(1), 57-66.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class SDFSpilloverConfig:
    """Configuration for spillover analysis."""

    domains: tuple[str, ...] = ("crypto", "rates", "commodities", "fx")
    lookback: int = 252
    var_lags: int = 5
    spillover_horizon: int = 10  # FEVD horizon


@dataclass
class SpilloverResult:
    """Result of spillover analysis."""

    spillover_index: float  # total spillover (0-100%)
    directional: dict[str, dict[str, float]]  # from->to spillover matrix
    net_spillover: dict[str, float]  # net transmitter (+) / receiver (-)
    dominant_channel: str  # domain with highest net transmission


class SDFSpilloverAnalyzer:
    """Compute Diebold-Yilmaz spillover indices from multi-domain returns.

    Parameters
    ----------
    config : SDFSpilloverConfig, optional
        Analysis configuration.  Uses defaults if not provided.
    """

    def __init__(self, config: SDFSpilloverConfig | None = None) -> None:
        self.config = config or SDFSpilloverConfig()

    def compute(self, returns: dict[str, np.ndarray]) -> SpilloverResult:
        """Compute spillover decomposition from domain return series.

        Parameters
        ----------
        returns : dict[str, np.ndarray]
            Mapping of domain name to 1-D return array.  All arrays must
            have the same length.  Minimum length is ``var_lags + 2``.

        Returns
        -------
        SpilloverResult
            Total and directional spillover measures.

        Raises
        ------
        ValueError
            If fewer than 2 domains provided, arrays have mismatched
            lengths, or insufficient observations.
        """
        domains = list(returns.keys())
        n_domains = len(domains)

        if n_domains < 1:
            raise ValueError("At least one domain required")

        # Single domain -> trivially zero spillover
        if n_domains == 1:
            name = domains[0]
            return SpilloverResult(
                spillover_index=0.0,
                directional={name: {name: 100.0}},
                net_spillover={name: 0.0},
                dominant_channel=name,
            )

        # Stack into (T, K) matrix
        arrays = [np.asarray(returns[d], dtype=np.float64) for d in domains]
        lengths = {len(a) for a in arrays}
        if len(lengths) != 1:
            raise ValueError(
                f"All return arrays must have the same length, got {lengths}"
            )

        T = arrays[0].shape[0]
        min_obs = self.config.var_lags + 2
        if T < min_obs:
            raise ValueError(
                f"Need at least {min_obs} observations, got {T}"
            )

        data = np.column_stack(arrays)  # (T, K)

        # Truncate to lookback window
        if T > self.config.lookback:
            data = data[-self.config.lookback :]

        coeffs, resid_cov = self._fit_var(data, self.config.var_lags)
        fevd = self._forecast_error_variance_decomposition(
            coeffs, resid_cov, self.config.spillover_horizon
        )

        # Build result
        spillover_index = self._spillover_index(fevd)
        directional = self._directional_matrix(fevd, domains)
        net = self._net_spillover(fevd, domains)

        # Dominant channel = domain with highest absolute net spillover
        dominant = max(net, key=lambda d: abs(net[d]))

        logger.debug(
            "spillover_computed",
            spillover_index=round(spillover_index, 2),
            dominant_channel=dominant,
            n_domains=n_domains,
        )

        return SpilloverResult(
            spillover_index=spillover_index,
            directional=directional,
            net_spillover=net,
            dominant_channel=dominant,
        )

    def _fit_var(
        self, data: np.ndarray, lags: int
    ) -> tuple[np.ndarray, np.ndarray]:
        """Fit VAR(p) model via OLS.

        Parameters
        ----------
        data : np.ndarray
            (T, K) matrix of observations.
        lags : int
            Number of lags.

        Returns
        -------
        coeffs : np.ndarray
            (K, K*lags + 1) coefficient matrix (includes intercept as last col).
        resid_cov : np.ndarray
            (K, K) residual covariance matrix.
        """
        T, K = data.shape

        # Build lagged design matrix
        # Y = (T-lags, K), X = (T-lags, K*lags + 1) with intercept
        Y = data[lags:]  # (T-lags, K)
        n = Y.shape[0]

        X_parts = []
        for lag in range(1, lags + 1):
            X_parts.append(data[lags - lag : T - lag])
        X_parts.append(np.ones((n, 1)))  # intercept
        X = np.hstack(X_parts)  # (n, K*lags + 1)

        # OLS: B = (X'X)^{-1} X'Y  ->  B is (K*lags+1, K)
        # Use lstsq for numerical stability
        B, _, _, _ = np.linalg.lstsq(X, Y, rcond=None)

        residuals = Y - X @ B  # (n, K)
        resid_cov = (residuals.T @ residuals) / max(n - B.shape[0], 1)

        # Return as (K, K*lags+1) for consistency with companion form
        return B.T, resid_cov

    def _forecast_error_variance_decomposition(
        self,
        coeffs: np.ndarray,
        cov: np.ndarray,
        horizon: int,
    ) -> np.ndarray:
        """Compute H-step ahead FEVD using orthogonalized IRFs.

        Uses Cholesky decomposition of residual covariance for
        orthogonalization.

        Parameters
        ----------
        coeffs : np.ndarray
            (K, K*lags + 1) coefficient matrix from VAR.
        cov : np.ndarray
            (K, K) residual covariance matrix.
        horizon : int
            Forecast horizon for variance decomposition.

        Returns
        -------
        fevd : np.ndarray
            (K, K) matrix where fevd[i, j] = fraction of variable i's
            forecast error variance due to shock j.  Rows sum to 1.
        """
        K = cov.shape[0]
        n_cols = coeffs.shape[1]
        lags = (n_cols - 1) // K  # subtract intercept column

        # Cholesky decomposition: cov = P @ P.T
        # Add small regularization for numerical stability
        cov_reg = cov + np.eye(K) * 1e-10
        P = np.linalg.cholesky(cov_reg)

        # Compute impulse response functions (IRFs)
        # Phi[h] = (K, K) response at horizon h
        # Extract VAR coefficient matrices A_1, ..., A_p
        A = []
        for lag in range(lags):
            A.append(coeffs[:, lag * K : (lag + 1) * K])

        # IRF via recursive MA representation
        # Phi[0] = I_K
        # Phi[h] = sum_{j=1}^{min(h,p)} Phi[h-j] @ A_j
        Phi = [np.eye(K)]
        for h in range(1, horizon + 1):
            phi_h = np.zeros((K, K))
            for j in range(1, min(h, lags) + 1):
                phi_h += Phi[h - j] @ A[j - 1]
            Phi.append(phi_h)

        # Orthogonalized IRFs: Theta[h] = Phi[h] @ P
        Theta = [phi @ P for phi in Phi]

        # FEVD: variance of variable i due to shock j over horizon H
        # numerator[i,j] = sum_{h=0}^{H} Theta[h][i,j]^2
        # denominator[i]  = sum_{h=0}^{H} sum_{k} Theta[h][i,k]^2
        numerator = np.zeros((K, K))
        for h in range(horizon + 1):
            numerator += Theta[h] ** 2

        denominator = numerator.sum(axis=1, keepdims=True)

        # Avoid division by zero
        denominator = np.where(denominator < 1e-15, 1.0, denominator)
        fevd = numerator / denominator

        return fevd

    def _spillover_index(self, fevd: np.ndarray) -> float:
        """Diebold-Yilmaz total spillover index.

        Total spillover = (sum of off-diagonal FEVD / total) * 100.
        """
        total = fevd.sum()
        diagonal = np.trace(fevd)
        off_diagonal = total - diagonal

        if total < 1e-15:
            return 0.0

        return float(off_diagonal / total * 100.0)

    def _directional_matrix(
        self, fevd: np.ndarray, domains: list[str]
    ) -> dict[str, dict[str, float]]:
        """Build pairwise directional spillover dictionary.

        directional[from_domain][to_domain] = FEVD contribution (%).
        """
        result: dict[str, dict[str, float]] = {}

        for j, from_d in enumerate(domains):
            result[from_d] = {}
            for i, to_d in enumerate(domains):
                # fevd[i, j] = fraction of variable i's variance from shock j
                result[from_d][to_d] = float(fevd[i, j] * 100.0)

        return result

    def _net_spillover(
        self, fevd: np.ndarray, domains: list[str]
    ) -> dict[str, float]:
        """Net spillover: total transmitted minus total received.

        Positive = net transmitter, negative = net receiver.
        """
        K = len(domains)
        net: dict[str, float] = {}

        for idx, domain in enumerate(domains):
            # Transmitted TO others: sum of column idx excluding diagonal
            to_others = float(
                sum(fevd[i, idx] for i in range(K) if i != idx) * 100.0
            )
            # Received FROM others: sum of row idx excluding diagonal
            from_others = float(
                sum(fevd[idx, j] for j in range(K) if j != idx) * 100.0
            )
            net[domain] = to_others - from_others

        return net
