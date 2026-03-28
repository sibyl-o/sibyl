"""LambdaMART-style listwise ranking for cross-sectional equity selection.

Uses XGBoost's pairwise/NDCG ranking objectives to learn a listwise ranker
that predicts which stocks will outperform within each cross-sectional date
group.  This complements the pointwise approach in ``cross_sectional.py``
(``build_quintile_targets`` / ``compute_rank_ic``) by directly optimizing a
ranking loss instead of a classification or regression loss.

Academic basis:
    Burges (2010) "From RankNet to LambdaRank to LambdaMART: An Overview"
    Gu, Kelly & Xiu (2020) "Empirical Asset Pricing via Machine Learning" (RFS)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import numpy as np
import xgboost as xgb
from scipy.stats import spearmanr

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ListwiseRankerConfig:
    """Configuration for the XGBoost listwise ranker."""

    objective: str = "rank:pairwise"  # or "rank:ndcg"
    n_quintiles: int = 5
    long_quintile: int = 0  # top quintile (highest scores)
    short_quintile: int = 4  # bottom quintile (lowest scores)
    n_estimators: int = 200
    max_depth: int = 4
    learning_rate: float = 0.05
    eval_metric: str = "ndcg@5"
    early_stopping_rounds: int = 20


@dataclass
class RankingResult:
    """Output of ``ListwiseRanker.assign_quintiles``."""

    scores: np.ndarray
    quintile_assignments: np.ndarray
    long_tickers: list[str]
    short_tickers: list[str]
    ndcg_score: float
    rank_ic: float


class ListwiseRanker:
    """XGBoost-based listwise ranker for cross-sectional equity selection.

    Groups represent trading dates — all stocks observed on the same date
    form one ranking group.  The ranker learns to order stocks within each
    group by expected forward return.
    """

    def __init__(self, config: ListwiseRankerConfig | None = None) -> None:
        self._config = config or ListwiseRankerConfig()
        self._model: xgb.Booster | None = None

    # ------------------------------------------------------------------
    # Training
    # ------------------------------------------------------------------

    def train(
        self,
        X: np.ndarray,
        y_rank: np.ndarray,
        groups: list[int],
        *,
        X_val: np.ndarray | None = None,
        y_val: np.ndarray | None = None,
        groups_val: list[int] | None = None,
    ) -> xgb.Booster:
        """Train the XGBoost ranker.

        Args:
            X: Feature matrix (n_samples, n_features).
            y_rank: Relevance labels (0 = worst quintile, 4 = best).
            groups: List of group sizes — each entry is the number of
                stocks on a single date.
            X_val: Optional validation features.
            y_val: Optional validation labels.
            groups_val: Optional validation group sizes.

        Returns:
            Trained ``xgb.Booster``, also stored internally as
            ``self._model``.
        """
        dtrain = xgb.DMatrix(X, label=y_rank)
        dtrain.set_group(groups)

        params: dict = {
            "objective": self._config.objective,
            "max_depth": self._config.max_depth,
            "learning_rate": self._config.learning_rate,
            "eval_metric": self._config.eval_metric,
            "nthread": 1,  # Prevent segfaults under parallel test runners (xdist)
            "verbosity": 0,
        }

        evals: list[tuple[xgb.DMatrix, str]] = [(dtrain, "train")]
        early_stopping: int | None = None

        if X_val is not None and y_val is not None and groups_val is not None:
            dval = xgb.DMatrix(X_val, label=y_val)
            dval.set_group(groups_val)
            evals.append((dval, "val"))
            early_stopping = self._config.early_stopping_rounds

        callbacks = []
        if early_stopping is not None:
            callbacks.append(
                xgb.callback.EarlyStopping(
                    rounds=early_stopping,
                    metric_name=self._config.eval_metric,
                )
            )

        self._model = xgb.train(
            params,
            dtrain,
            num_boost_round=self._config.n_estimators,
            evals=evals,
            verbose_eval=False,
            callbacks=callbacks if callbacks else None,
        )
        logger.info(
            "ListwiseRanker trained — %d samples, %d groups",
            len(y_rank),
            len(groups),
        )
        return self._model

    # ------------------------------------------------------------------
    # Prediction
    # ------------------------------------------------------------------

    def predict_ranks(self, X: np.ndarray) -> np.ndarray:
        """Return ranking scores.  Higher values indicate better rank."""
        if self._model is None:
            raise RuntimeError("Model not trained — call train() first")
        dmat = xgb.DMatrix(X)
        return self._model.predict(dmat)

    # ------------------------------------------------------------------
    # Quintile assignment
    # ------------------------------------------------------------------

    def assign_quintiles(
        self,
        scores: np.ndarray,
        tickers: list[str],
    ) -> RankingResult:
        """Partition tickers into quintiles based on predicted scores.

        Q0 contains the highest-scoring tickers (long candidates),
        Q(n_quintiles-1) contains the lowest (short candidates).

        Also computes NDCG (using quintile assignment as relevance) and
        rank IC (Spearman correlation between scores and quintile index).
        """
        n = len(scores)
        if n == 0:
            return RankingResult(
                scores=scores,
                quintile_assignments=np.array([], dtype=int),
                long_tickers=[],
                short_tickers=[],
                ndcg_score=0.0,
                rank_ic=0.0,
            )

        nq = self._config.n_quintiles

        # Rank descending — highest score gets rank 0
        order = np.argsort(-scores)
        quintiles = np.empty(n, dtype=int)
        for idx, pos in enumerate(order):
            quintiles[pos] = min(idx * nq // n, nq - 1)

        long_q = self._config.long_quintile
        short_q = self._config.short_quintile
        long_tickers = [tickers[i] for i in range(n) if quintiles[i] == long_q]
        short_tickers = [tickers[i] for i in range(n) if quintiles[i] == short_q]

        # Compute NDCG using quintile index as relevance (0 = best → highest rel)
        relevance = (nq - 1) - quintiles  # invert so Q0 → rel (nq-1)
        ndcg = self.compute_ndcg(relevance.astype(float), scores, k=min(5, n))

        # Rank IC: Spearman correlation between scores and (inverted) quintile
        if n < 2:
            rank_ic = 0.0
        else:
            corr, _ = spearmanr(scores, -quintiles.astype(float))
            rank_ic = 0.0 if np.isnan(corr) else float(corr)

        return RankingResult(
            scores=scores,
            quintile_assignments=quintiles,
            long_tickers=long_tickers,
            short_tickers=short_tickers,
            ndcg_score=ndcg,
            rank_ic=rank_ic,
        )

    # ------------------------------------------------------------------
    # Evaluation
    # ------------------------------------------------------------------

    def evaluate(
        self,
        model: xgb.Booster,
        X_val: np.ndarray,
        y_val: np.ndarray,
        groups_val: list[int],
    ) -> dict[str, float]:
        """Evaluate a trained ranker on held-out data.

        Returns:
            Dict with ``ndcg``, ``rank_ic``, and ``long_short_return``
            (proxy: mean-relevance-label difference between top and bottom
            quintile predictions).
        """
        dval = xgb.DMatrix(X_val, label=y_val)
        dval.set_group(groups_val)
        preds = model.predict(dval)

        nq = self._config.n_quintiles
        ndcg_scores: list[float] = []
        ic_scores: list[float] = []
        ls_diffs: list[float] = []

        offset = 0
        for g in groups_val:
            g_preds = preds[offset : offset + g]
            g_labels = y_val[offset : offset + g]
            offset += g

            if g < 2:
                continue

            ndcg_scores.append(self.compute_ndcg(g_labels, g_preds, k=min(5, g)))

            corr, _ = spearmanr(g_preds, g_labels)
            if not np.isnan(corr):
                ic_scores.append(float(corr))

            # Long-short proxy: top quintile mean label − bottom quintile
            order = np.argsort(-g_preds)
            top_k = max(1, g // nq)
            top_mean = float(np.mean(g_labels[order[:top_k]]))
            bot_mean = float(np.mean(g_labels[order[-top_k:]]))
            ls_diffs.append(top_mean - bot_mean)

        return {
            "ndcg": float(np.mean(ndcg_scores)) if ndcg_scores else 0.0,
            "rank_ic": float(np.mean(ic_scores)) if ic_scores else 0.0,
            "long_short_return": float(np.mean(ls_diffs)) if ls_diffs else 0.0,
        }

    # ------------------------------------------------------------------
    # NDCG
    # ------------------------------------------------------------------

    @staticmethod
    def compute_ndcg(y_true: np.ndarray, y_pred: np.ndarray, k: int = 5) -> float:
        """Compute NDCG@k (Normalized Discounted Cumulative Gain).

        Uses the exponential gain formulation:
            DCG@k = sum_{i=1}^{k} (2^{rel_i} - 1) / log2(i + 1)

        Args:
            y_true: Ground-truth relevance scores (higher = more relevant).
            y_pred: Predicted scores used to rank items.
            k: Truncation depth.

        Returns:
            NDCG in [0, 1].  Returns 0.0 for empty inputs.
        """
        n = len(y_true)
        if n == 0:
            return 0.0
        k = min(k, n)

        # DCG of the predicted ranking
        pred_order = np.argsort(-y_pred)[:k]
        dcg = 0.0
        for i, idx in enumerate(pred_order):
            dcg += (2.0 ** y_true[idx] - 1.0) / np.log2(i + 2.0)

        # Ideal DCG
        ideal_order = np.argsort(-y_true)[:k]
        idcg = 0.0
        for i, idx in enumerate(ideal_order):
            idcg += (2.0 ** y_true[idx] - 1.0) / np.log2(i + 2.0)

        if idcg == 0.0:
            return 0.0
        return float(dcg / idcg)
