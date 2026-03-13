"""Cross-domain model diagnostics toolkit.

Systematic evaluation of prediction models across calibration,
discrimination, and stability dimensions. Designed for sports and
prediction market models where calibration directly impacts P&L.

Metrics reimplemented inline (no dependency on calibration_metrics)
for module independence.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from scipy import stats
from sklearn.metrics import roc_auc_score


@dataclass(frozen=True)
class DiagnosticsConfig:
    """Configuration for model diagnostics."""

    n_bins: int = 10
    bootstrap_n: int = 500
    stability_windows: tuple[int, ...] = (50, 100, 200)
    significance_level: float = 0.05


@dataclass
class DiagnosticReport:
    """Complete diagnostic report for a prediction model."""

    model_name: str
    domain: str
    n_predictions: int
    # Calibration
    brier: float
    ece: float
    mce: float
    log_loss: float
    # Discrimination
    auc: float
    rank_ic: float
    # Stability
    rolling_brier: dict[int, list[float]] = field(default_factory=dict)
    brier_trend: float = 0.0
    # Subgroup analysis
    edge_bin_performance: dict[str, dict[str, float]] = field(default_factory=dict)


_EDGE_BUCKETS = [
    ("<-10%", -np.inf, -0.10),
    ("-10% to -5%", -0.10, -0.05),
    ("-5% to 0%", -0.05, 0.0),
    ("0% to 5%", 0.0, 0.05),
    ("5% to 10%", 0.05, 0.10),
    (">10%", 0.10, np.inf),
]

_CONFIDENCE_BUCKETS = [
    ("0-5%", 0.0, 0.05),
    ("5-10%", 0.05, 0.10),
    ("10-20%", 0.10, 0.20),
    ("20-30%", 0.20, 0.30),
    ("30-50%", 0.30, 0.50),
]


class ModelDiagnostics:
    """Cross-domain model diagnostics evaluator."""

    def __init__(self, config: DiagnosticsConfig | None = None) -> None:
        self.config = config or DiagnosticsConfig()

    def evaluate(
        self,
        predictions: np.ndarray,
        outcomes: np.ndarray,
        *,
        name: str = "",
        domain: str = "",
        market_prices: np.ndarray | None = None,
    ) -> DiagnosticReport:
        """Compute all diagnostic metrics and return a report."""
        predictions = np.asarray(predictions, dtype=float)
        outcomes = np.asarray(outcomes, dtype=float)
        if len(predictions) == 0:
            raise ValueError("predictions must not be empty")

        brier = self._brier(predictions, outcomes)
        ece, mce = self._calibration_errors(predictions, outcomes)
        ll = self._log_loss(predictions, outcomes)
        auc = self._auc(predictions, outcomes)
        ric = self._rank_ic(predictions, outcomes)

        rolling = {}
        for w in self.config.stability_windows:
            rb = self.rolling_brier(predictions, outcomes, w)
            if rb:
                rolling[w] = rb

        trend = 0.0
        longest = max(rolling.values(), key=len) if rolling else []
        if len(longest) >= 2:
            trend = self._brier_trend(longest)

        edge_perf = self.edge_bin_analysis(predictions, outcomes, market_prices)

        return DiagnosticReport(
            model_name=name,
            domain=domain,
            n_predictions=len(predictions),
            brier=brier,
            ece=ece,
            mce=mce,
            log_loss=ll,
            auc=auc,
            rank_ic=ric,
            rolling_brier=rolling,
            brier_trend=trend,
            edge_bin_performance=edge_perf,
        )

    def rolling_brier(
        self,
        predictions: np.ndarray,
        outcomes: np.ndarray,
        window: int,
    ) -> list[float]:
        """Compute Brier score over non-overlapping chunks."""
        predictions = np.asarray(predictions, dtype=float)
        outcomes = np.asarray(outcomes, dtype=float)
        n = len(predictions)
        n_chunks = n // window
        result: list[float] = []
        for i in range(n_chunks):
            s = i * window
            e = s + window
            result.append(self._brier(predictions[s:e], outcomes[s:e]))
        return result

    def edge_bin_analysis(
        self,
        predictions: np.ndarray,
        outcomes: np.ndarray,
        market_prices: np.ndarray | None = None,
    ) -> dict[str, dict[str, float]]:
        """Analyse performance by edge bucket or confidence bucket."""
        predictions = np.asarray(predictions, dtype=float)
        outcomes = np.asarray(outcomes, dtype=float)

        if market_prices is not None:
            market_prices = np.asarray(market_prices, dtype=float)
            values = predictions - market_prices
            buckets = _EDGE_BUCKETS
        else:
            values = np.abs(predictions - 0.5)
            buckets = _CONFIDENCE_BUCKETS

        result: dict[str, dict[str, float]] = {}
        for label, lo, hi in buckets:
            mask = (values >= lo) & (values < hi)
            count = int(mask.sum())
            if count > 0:
                b = self._brier(predictions[mask], outcomes[mask])
                hr = float(outcomes[mask].mean())
                result[label] = {"n": float(count), "brier": b, "hit_rate": hr}
        return result

    def compare_domains(
        self,
        reports: list[DiagnosticReport],
    ) -> dict[str, dict[str, float]]:
        """Compare metrics across domain reports."""
        metrics = ("brier", "ece", "mce", "log_loss", "auc", "rank_ic")
        comparison: dict[str, dict[str, float]] = {}
        for m in metrics:
            comparison[m] = {r.domain: getattr(r, m) for r in reports}
        return comparison

    def stability_score(self, rolling_briers: list[float]) -> float:
        """Stability score: 1 - CV of rolling Brier values (higher = more stable)."""
        if len(rolling_briers) < 2:
            return 1.0
        arr = np.array(rolling_briers)
        mean = arr.mean()
        if mean == 0:
            return 1.0
        cv = float(arr.std(ddof=0) / mean)
        return max(0.0, 1.0 - cv)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _brier(predictions: np.ndarray, outcomes: np.ndarray) -> float:
        return float(np.mean((predictions - outcomes) ** 2))

    def _calibration_errors(
        self, predictions: np.ndarray, outcomes: np.ndarray
    ) -> tuple[float, float]:
        """Return (ECE, MCE)."""
        n = len(predictions)
        n_bins = self.config.n_bins
        bin_boundaries = np.linspace(0, 1, n_bins + 1)
        ece = 0.0
        mce = 0.0
        for i in range(n_bins):
            lo, hi = bin_boundaries[i], bin_boundaries[i + 1]
            if i == n_bins - 1:
                mask = (predictions >= lo) & (predictions <= hi)
            else:
                mask = (predictions >= lo) & (predictions < hi)
            count = mask.sum()
            if count > 0:
                gap = abs(float(predictions[mask].mean()) - float(outcomes[mask].mean()))
                ece += count * gap
                mce = max(mce, gap)
        return ece / n, mce

    @staticmethod
    def _log_loss(predictions: np.ndarray, outcomes: np.ndarray) -> float:
        eps = 1e-15
        p = np.clip(predictions, eps, 1 - eps)
        return -float(np.mean(outcomes * np.log(p) + (1 - outcomes) * np.log(1 - p)))

    @staticmethod
    def _auc(predictions: np.ndarray, outcomes: np.ndarray) -> float:
        unique = np.unique(outcomes)
        if len(unique) < 2:
            return 0.5
        return float(roc_auc_score(outcomes, predictions))

    @staticmethod
    def _rank_ic(predictions: np.ndarray, outcomes: np.ndarray) -> float:
        if len(predictions) < 3:
            return 0.0
        corr, _ = stats.spearmanr(predictions, outcomes)
        if np.isnan(corr):
            return 0.0
        return float(corr)

    @staticmethod
    def _brier_trend(rolling_values: list[float]) -> float:
        x = np.arange(len(rolling_values))
        coeffs = np.polyfit(x, rolling_values, 1)
        return float(coeffs[0])
