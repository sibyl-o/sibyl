"""Proportional odds ordinal regression with strength-of-schedule adjustment.

Implements the cumulative logit model (proportional odds):

    P(Y <= k) = logistic(theta_k - X @ beta)

where theta_k are ordered thresholds (cut-points) and beta is the shared
coefficient vector. The proportional odds assumption means the effect of
covariates is constant across all cumulative splits.

SOS (strength of schedule) adjustment scales features before fitting:

    X_adj = X * (1 + sos_weight * sos)

This upweights performance against strong opponents and downweights
performance against weak ones, a common correction in sports prediction.

Reference: McCullagh, P. (1980). "Regression Models for Ordinal Data."
Journal of the Royal Statistical Society, Series B, 42(2), 109-142.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class OrdinalRegressionConfig:
    """Configuration for proportional odds ordinal regression."""

    categories: tuple[str, ...] = ("loss", "push", "win")
    sos_weight: float = 0.3
    regularization: float = 0.01
    max_iter: int = 200
    learning_rate: float = 0.01
    tol: float = 1e-5


@dataclass
class OrdinalPrediction:
    """Prediction result from ordinal regression."""

    category_probs: dict[str, float]
    predicted_category: str
    cumulative_probs: dict[str, float]
    confidence: float


class OrdinalRegressionModel:
    """Proportional odds ordinal regression with SOS adjustment.

    Fits a cumulative logit model where the log-odds of each cumulative
    probability share a common slope vector (proportional odds assumption).
    An optional strength-of-schedule vector rescales features so that
    performance against stronger opponents carries more weight.

    Reference: McCullagh, P. (1980). "Regression Models for Ordinal Data."
    Journal of the Royal Statistical Society, Series B, 42(2), 109-142.
    """

    def __init__(self, config: OrdinalRegressionConfig | None = None) -> None:
        self.config = config or OrdinalRegressionConfig()
        self._thresholds: np.ndarray | None = None
        self._beta: np.ndarray | None = None
        self._fitted = False

    def fit(
        self,
        X: np.ndarray,
        y: np.ndarray,
        sos: np.ndarray | None = None,
    ) -> OrdinalRegressionModel:
        """Fit the proportional odds model via gradient descent.

        Args:
            X: Feature matrix, shape (n_samples, n_features).
            y: Integer labels in {0, 1, ..., K-1}, shape (n_samples,).
            sos: Optional strength-of-schedule values, shape (n_samples,).

        Returns:
            self, for method chaining.
        """
        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.int64)

        if X.ndim == 1:
            X = X.reshape(-1, 1)

        n_samples, n_features = X.shape

        if y.shape[0] != n_samples:
            raise ValueError(
                f"X has {n_samples} samples but y has {y.shape[0]}"
            )

        K = len(self.config.categories)
        unique_labels = np.unique(y)
        if np.any(unique_labels < 0) or np.any(unique_labels >= K):
            raise ValueError(
                f"Labels must be in range [0, {K - 1}], got {unique_labels}"
            )

        X_adj = self._apply_sos(X, sos)

        # Initialize thresholds as evenly spaced, beta as zeros
        n_thresholds = K - 1
        self._thresholds = np.linspace(-1.0, 1.0, n_thresholds)
        self._beta = np.zeros(n_features, dtype=np.float64)

        prev_loss = float("inf")
        for iteration in range(self.config.max_iter):
            self._gradient_step(X_adj, y)

            # Enforce threshold ordering
            for i in range(1, len(self._thresholds)):
                if self._thresholds[i] <= self._thresholds[i - 1]:
                    self._thresholds[i] = self._thresholds[i - 1] + 1e-6

            loss = self._compute_loss(X_adj, y)
            if abs(prev_loss - loss) < self.config.tol:
                logger.debug(
                    "ordinal_regression_converged",
                    iteration=iteration,
                    loss=loss,
                )
                break
            prev_loss = loss

        self._fitted = True
        logger.info(
            "ordinal_regression_fitted",
            n_samples=n_samples,
            n_features=n_features,
            n_categories=K,
            final_loss=float(prev_loss),
        )
        return self

    def predict(
        self,
        X: np.ndarray,
        sos: np.ndarray | None = None,
    ) -> list[OrdinalPrediction]:
        """Predict ordinal probabilities for each row in X.

        Args:
            X: Feature matrix, shape (n_samples, n_features).
            sos: Optional strength-of-schedule values, shape (n_samples,).

        Returns:
            List of OrdinalPrediction, one per sample.
        """
        if not self._fitted:
            raise RuntimeError("Model has not been fitted. Call fit() first.")

        X = np.asarray(X, dtype=np.float64)
        if X.ndim == 1:
            X = X.reshape(-1, 1)

        X_adj = self._apply_sos(X, sos)

        results: list[OrdinalPrediction] = []
        for i in range(X_adj.shape[0]):
            results.append(self._predict_single(X_adj[i]))
        return results

    def predict_one(
        self,
        x: np.ndarray,
        sos_value: float | None = None,
    ) -> OrdinalPrediction:
        """Predict ordinal probabilities for a single sample.

        Args:
            x: Feature vector, shape (n_features,).
            sos_value: Optional scalar strength-of-schedule value.

        Returns:
            OrdinalPrediction for this sample.
        """
        if not self._fitted:
            raise RuntimeError("Model has not been fitted. Call fit() first.")

        x = np.asarray(x, dtype=np.float64)
        if x.ndim == 1:
            x_2d = x.reshape(1, -1)
        else:
            x_2d = x

        if sos_value is not None:
            sos_arr = np.array([sos_value])
        else:
            sos_arr = None

        x_adj = self._apply_sos(x_2d, sos_arr)
        return self._predict_single(x_adj[0])

    def _predict_single(self, x: np.ndarray) -> OrdinalPrediction:
        """Build an OrdinalPrediction for a single adjusted feature vector."""
        cum_probs = self._cumulative_probs(x)
        cat_probs = self._category_probs_from_cumulative(cum_probs)

        categories = self.config.categories
        category_probs = {
            categories[k]: float(cat_probs[k]) for k in range(len(categories))
        }
        cumulative_probs = {
            categories[k]: float(cum_probs[k])
            for k in range(len(cum_probs))
        }
        # Last category has cumulative prob 1.0
        cumulative_probs[categories[-1]] = 1.0

        best_k = int(np.argmax(cat_probs))
        predicted_category = categories[best_k]
        confidence = float(cat_probs[best_k])

        return OrdinalPrediction(
            category_probs=category_probs,
            predicted_category=predicted_category,
            cumulative_probs=cumulative_probs,
            confidence=confidence,
        )

    def _sigmoid(self, z: float | np.ndarray) -> float | np.ndarray:
        """Numerically stable sigmoid: 1 / (1 + exp(-z))."""
        z = np.asarray(z, dtype=np.float64)
        result = np.where(
            z >= 0,
            1.0 / (1.0 + np.exp(-z)),
            np.exp(z) / (1.0 + np.exp(z)),
        )
        if result.ndim == 0:
            return float(result)
        return result

    def _cumulative_probs(self, x: np.ndarray) -> np.ndarray:
        """Compute P(Y <= k) = sigmoid(theta_k - x @ beta) for each threshold.

        Returns:
            Array of shape (K-1,) with cumulative probabilities.
        """
        assert self._thresholds is not None and self._beta is not None
        linear = x @ self._beta
        cum = np.array([
            self._sigmoid(self._thresholds[k] - linear)
            for k in range(len(self._thresholds))
        ])
        return cum

    def _category_probs_from_cumulative(
        self, cum_probs: np.ndarray
    ) -> np.ndarray:
        """Convert cumulative P(Y <= k) to category P(Y = k).

        P(Y = 0) = P(Y <= 0)
        P(Y = k) = P(Y <= k) - P(Y <= k-1)  for k > 0
        P(Y = K-1) = 1 - P(Y <= K-2)
        """
        K = len(self.config.categories)
        probs = np.zeros(K, dtype=np.float64)
        probs[0] = cum_probs[0]
        for k in range(1, K - 1):
            probs[k] = cum_probs[k] - cum_probs[k - 1]
        probs[K - 1] = 1.0 - cum_probs[-1]

        # Clamp to [0, 1] for numerical safety
        probs = np.clip(probs, 0.0, 1.0)
        total = probs.sum()
        if total > 0:
            probs /= total
        return probs

    def _compute_loss(self, X: np.ndarray, y: np.ndarray) -> float:
        """Negative log-likelihood with L2 regularization.

        NLL = -sum_i sum_k [ I(y_i = k) * log P(Y = k | x_i) ]
        L2  = regularization * ||beta||^2
        """
        assert self._thresholds is not None and self._beta is not None
        n = X.shape[0]
        K = len(self.config.categories)
        eps = 1e-15
        nll = 0.0

        for i in range(n):
            cum = self._cumulative_probs(X[i])
            cat_probs = self._category_probs_from_cumulative(cum)
            k = y[i]
            nll -= np.log(max(cat_probs[k], eps))

        l2 = self.config.regularization * float(np.sum(self._beta ** 2))
        return nll / n + l2

    def _gradient_step(self, X: np.ndarray, y: np.ndarray) -> None:
        """One gradient descent update for thresholds and beta.

        Gradient of NLL w.r.t. theta_k and beta, computed via chain rule
        on the cumulative logit parameterization.
        """
        assert self._thresholds is not None and self._beta is not None
        n = X.shape[0]
        K = len(self.config.categories)
        n_thresholds = K - 1
        n_features = X.shape[1]

        grad_theta = np.zeros(n_thresholds, dtype=np.float64)
        grad_beta = np.zeros(n_features, dtype=np.float64)
        eps = 1e-15

        for i in range(n):
            linear = X[i] @ self._beta
            cum = np.array([
                self._sigmoid(self._thresholds[k] - linear)
                for k in range(n_thresholds)
            ])
            cat_probs = self._category_probs_from_cumulative(cum)

            yi = y[i]

            for k in range(n_thresholds):
                sig_k = cum[k]
                dsig_k = sig_k * (1.0 - sig_k)

                # Contribution from P(Y = k) and P(Y = k+1)
                contrib = 0.0
                if yi == k:
                    contrib += -dsig_k / max(cat_probs[k], eps)
                if yi == k + 1:
                    contrib += dsig_k / max(cat_probs[k + 1], eps)
                if k > 0 and yi == k:
                    pass  # Already handled above
                if k < n_thresholds - 1 and yi == k + 1:
                    pass  # Already handled above

                # For categories beyond k+1, threshold k has no effect
                # For category 0 with k=0: dP(Y=0)/dtheta_0 = dsig_0
                # General: threshold k affects P(Y=k) and P(Y=k+1)
                grad_theta[k] += contrib

                # Beta gradient: dP/dbeta = -dsig_k * x (sign flip from theta)
                grad_beta += -contrib * X[i]

        grad_theta /= n
        grad_beta /= n
        grad_beta += 2.0 * self.config.regularization * self._beta

        lr = self.config.learning_rate
        self._thresholds -= lr * grad_theta
        self._beta -= lr * grad_beta

    def _apply_sos(
        self, X: np.ndarray, sos: np.ndarray | None
    ) -> np.ndarray:
        """Apply strength-of-schedule adjustment to features."""
        if sos is None:
            return X.copy()
        sos = np.asarray(sos, dtype=np.float64)
        if sos.shape[0] != X.shape[0]:
            raise ValueError(
                f"SOS has {sos.shape[0]} entries but X has {X.shape[0]} rows"
            )
        return X * (1.0 + self.config.sos_weight * sos.reshape(-1, 1))
