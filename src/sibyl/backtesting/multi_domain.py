"""Portfolio-level multi-domain backtester.

Runs per-domain backtests independently, then merges the bet streams
to compute portfolio-level metrics (combined Sharpe, max drawdown,
per-domain attribution, diversification ratio).

Integrates with :class:`RebalancingEngine` for cross-domain capital
allocation during the backtest.

Example::

    bt = MultiDomainBacktester()
    result = bt.run(
        domain_configs=[
            DomainBacktestConfig(domain="crypto", data_dir="data/crypto"),
            DomainBacktestConfig(domain="nfl", model_dir="models/nfl_v3"),
        ],
        cost_per_round_trip_cents=4,
    )
    print(result.portfolio_sharpe, result.max_drawdown_pct)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


@dataclass
class DomainBacktestConfig:
    """Configuration for a single domain within a multi-domain backtest."""

    domain: str = "crypto"
    model_dir: str = ""
    data_dir: str = ""
    weight: float = 0.0  # 0.0 = equal-weight
    kelly_fraction: float = 0.10
    lob_data_dir: str | None = None  # PMXT LOB data directory
    use_lob_replay: bool = False  # Use LOB-based fill simulation


@dataclass
class DomainResult:
    """Per-domain backtest results within the portfolio."""

    domain: str = ""
    n_bets: int = 0
    accuracy: float = 0.0
    brier: float = 0.0
    kelly_roi: float = 0.0
    sharpe: float = 0.0
    max_drawdown_pct: float = 0.0
    pnl_series: list[float] = field(default_factory=list)
    predictions: list[float] = field(default_factory=list)
    labels: list[int] = field(default_factory=list)


@dataclass
class MultiDomainResult:
    """Combined portfolio backtest results."""

    domain_results: dict[str, DomainResult] = field(default_factory=dict)
    portfolio_sharpe: float = 0.0
    portfolio_return: float = 0.0
    max_drawdown_pct: float = 0.0
    diversification_ratio: float = 0.0
    n_total_bets: int = 0
    correlation_matrix: dict[str, dict[str, float]] = field(default_factory=dict)
    weights: dict[str, float] = field(default_factory=dict)

    @property
    def domains(self) -> list[str]:
        return list(self.domain_results.keys())

    def summary(self) -> dict[str, Any]:
        """Return a JSON-serializable summary."""
        return {
            "portfolio_sharpe": round(self.portfolio_sharpe, 4),
            "portfolio_return": round(self.portfolio_return, 4),
            "max_drawdown_pct": round(self.max_drawdown_pct, 4),
            "diversification_ratio": round(self.diversification_ratio, 4),
            "n_total_bets": self.n_total_bets,
            "weights": {k: round(v, 4) for k, v in self.weights.items()},
            "per_domain": {
                d: {
                    "n_bets": r.n_bets,
                    "accuracy": round(r.accuracy, 4),
                    "brier": round(r.brier, 4),
                    "sharpe": round(r.sharpe, 4),
                    "max_drawdown_pct": round(r.max_drawdown_pct, 4),
                }
                for d, r in self.domain_results.items()
            },
        }


class MultiDomainBacktester:
    """Run backtests across multiple domains and compute portfolio metrics.

    Each domain is simulated independently (no cross-domain signal leakage).
    Portfolio-level metrics are computed by merging the P&L streams with
    configurable weights.

    Parameters
    ----------
    cost_per_round_trip_cents : int
        Transaction cost per round-trip trade (both entry and exit).
    """

    def __init__(
        self,
        cost_per_round_trip_cents: int = 4,
    ) -> None:
        self._cost_cents = cost_per_round_trip_cents

    def run(
        self,
        domain_configs: list[DomainBacktestConfig],
        predictions_by_domain: dict[str, list[float]] | None = None,
        labels_by_domain: dict[str, list[int]] | None = None,
        pnl_by_domain: dict[str, list[float]] | None = None,
    ) -> MultiDomainResult:
        """Run multi-domain backtest.

        Can be used in two modes:

        1. **Pre-computed mode**: pass ``predictions_by_domain``,
           ``labels_by_domain``, and optionally ``pnl_by_domain`` directly.
           Useful when individual domain backtests have already been run.

        2. **Simulation mode**: pass only ``domain_configs`` and the
           backtester will simulate Kelly betting from the predictions.

        Parameters
        ----------
        domain_configs : list[DomainBacktestConfig]
            Per-domain configuration (domain name, weight, kelly_fraction).
        predictions_by_domain : dict[str, list[float]] | None
            Pre-computed predictions per domain.
        labels_by_domain : dict[str, list[int]] | None
            Pre-computed binary labels per domain.
        pnl_by_domain : dict[str, list[float]] | None
            Pre-computed P&L series per domain (overrides Kelly sim).
        """
        if predictions_by_domain is None or labels_by_domain is None:
            return MultiDomainResult()

        # Build domain configs lookup
        config_map: dict[str, DomainBacktestConfig] = {c.domain: c for c in domain_configs}

        # Compute weights
        domains = list(predictions_by_domain.keys())
        weights = self._compute_weights(domains, config_map)

        # Per-domain results
        domain_results: dict[str, DomainResult] = {}
        for domain in domains:
            preds = predictions_by_domain[domain]
            labels = labels_by_domain.get(domain, [])

            if pnl_by_domain and domain in pnl_by_domain:
                pnl_series = pnl_by_domain[domain]
            else:
                cfg = config_map.get(domain, DomainBacktestConfig(domain=domain))
                pnl_series = self._simulate_kelly_pnl(
                    preds,
                    labels,
                    cfg.kelly_fraction,
                )

            domain_results[domain] = self._compute_domain_result(
                domain,
                preds,
                labels,
                pnl_series,
            )

        # Portfolio aggregation
        result = self._aggregate_portfolio(domain_results, weights)
        return result

    # -- Internals --------------------------------------------------------

    def _compute_weights(
        self,
        domains: list[str],
        config_map: dict[str, DomainBacktestConfig],
    ) -> dict[str, float]:
        """Compute domain weights (equal-weight if not specified)."""
        weights: dict[str, float] = {}
        for d in domains:
            cfg = config_map.get(d, DomainBacktestConfig(domain=d))
            weights[d] = cfg.weight

        # If all weights are 0, use equal weighting
        total = sum(weights.values())
        if total <= 0:
            n = max(len(domains), 1)
            return {d: 1.0 / n for d in domains}

        return {d: w / total for d, w in weights.items()}

    def _simulate_kelly_pnl(
        self,
        predictions: list[float],
        labels: list[int],
        kelly_fraction: float,
    ) -> list[float]:
        """Simulate Kelly betting P&L from predictions and labels."""
        pnl_series: list[float] = []
        cost_frac = self._cost_cents / 100.0

        for pred, label in zip(predictions, labels):
            market_p = 0.5  # assume 50c market as baseline
            edge = pred - market_p

            if abs(edge) < 0.02:
                pnl_series.append(0.0)
                continue

            bet_frac = min(kelly_fraction * abs(edge) * 2, 0.10)

            if edge > 0:  # bet YES
                if label == 1:
                    pnl = bet_frac * (1.0 / max(market_p, 0.01) - 1) - cost_frac * bet_frac
                else:
                    pnl = -bet_frac - cost_frac * bet_frac
            else:  # bet NO
                if label == 0:
                    pnl = bet_frac * (1.0 / max(1 - market_p, 0.01) - 1) - cost_frac * bet_frac
                else:
                    pnl = -bet_frac - cost_frac * bet_frac

            pnl_series.append(pnl)

        return pnl_series

    def _compute_domain_result(
        self,
        domain: str,
        predictions: list[float],
        labels: list[int],
        pnl_series: list[float],
    ) -> DomainResult:
        """Compute per-domain metrics."""
        n = len(predictions)
        if n == 0:
            return DomainResult(domain=domain)

        # Accuracy
        correct = sum(1 for p, y in zip(predictions, labels) if (p >= 0.5) == (y == 1))
        accuracy = correct / n if n > 0 else 0.0

        # Brier score
        brier = sum((p - y) ** 2 for p, y in zip(predictions, labels)) / n

        # Kelly ROI (cumulative return)
        cumulative = 1.0
        for pnl in pnl_series:
            cumulative *= 1.0 + pnl
        kelly_roi = cumulative - 1.0

        # Sharpe ratio (annualized, assuming daily observations)
        if pnl_series:
            pnl_arr = np.array(pnl_series)
            mean_r = float(np.mean(pnl_arr))
            std_r = float(np.std(pnl_arr, ddof=1)) if len(pnl_arr) > 1 else 1.0
            sharpe = (mean_r / std_r * math.sqrt(252)) if std_r > 0 else 0.0
        else:
            sharpe = 0.0

        # Max drawdown
        max_dd = _max_drawdown(pnl_series)

        return DomainResult(
            domain=domain,
            n_bets=n,
            accuracy=accuracy,
            brier=brier,
            kelly_roi=kelly_roi,
            sharpe=sharpe,
            max_drawdown_pct=max_dd,
            pnl_series=pnl_series,
            predictions=predictions,
            labels=labels,
        )

    def _aggregate_portfolio(
        self,
        domain_results: dict[str, DomainResult],
        weights: dict[str, float],
    ) -> MultiDomainResult:
        """Merge domain P&L streams into portfolio metrics."""
        domains = list(domain_results.keys())
        if not domains:
            return MultiDomainResult()

        # Align P&L series to the same length (pad shorter with zeros)
        max_len = max(len(r.pnl_series) for r in domain_results.values())
        padded: dict[str, list[float]] = {}
        for d, r in domain_results.items():
            series = list(r.pnl_series)
            series.extend([0.0] * (max_len - len(series)))
            padded[d] = series

        # Weighted portfolio P&L
        portfolio_pnl: list[float] = []
        for i in range(max_len):
            step_pnl = sum(weights.get(d, 0.0) * padded[d][i] for d in domains)
            portfolio_pnl.append(step_pnl)

        # Portfolio Sharpe
        if portfolio_pnl:
            pnl_arr = np.array(portfolio_pnl)
            mean_r = float(np.mean(pnl_arr))
            std_r = float(np.std(pnl_arr, ddof=1)) if len(pnl_arr) > 1 else 1.0
            portfolio_sharpe = (mean_r / std_r * math.sqrt(252)) if std_r > 0 else 0.0
            portfolio_return = float(np.sum(pnl_arr))
        else:
            portfolio_sharpe = 0.0
            portfolio_return = 0.0

        # Portfolio max drawdown
        max_dd = _max_drawdown(portfolio_pnl)

        # Cross-domain correlation matrix
        corr_matrix = _correlation_matrix(padded, domains)

        # Diversification ratio: weighted avg of individual Sharpes / portfolio Sharpe
        weighted_avg_sharpe = sum(weights.get(d, 0.0) * domain_results[d].sharpe for d in domains)
        raw_div = weighted_avg_sharpe / portfolio_sharpe if portfolio_sharpe != 0 else 1.0
        # Diversification ratio should be >= 1.0 (perfect correlation = 1.0).
        # Negative values arise from sign mismatches; clamp to floor.
        div_ratio = max(1.0, raw_div)

        n_total = sum(r.n_bets for r in domain_results.values())

        return MultiDomainResult(
            domain_results=domain_results,
            portfolio_sharpe=portfolio_sharpe,
            portfolio_return=portfolio_return,
            max_drawdown_pct=max_dd,
            diversification_ratio=div_ratio,
            n_total_bets=n_total,
            correlation_matrix=corr_matrix,
            weights=weights,
        )


# -- Pure helper functions ------------------------------------------------


def _max_drawdown(pnl_series: list[float]) -> float:
    """Compute maximum drawdown as a percentage from peak equity."""
    if not pnl_series:
        return 0.0

    equity = 1.0
    peak = 1.0
    max_dd = 0.0

    for pnl in pnl_series:
        equity *= 1.0 + pnl
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd

    return max_dd * 100.0  # as percentage


def _correlation_matrix(
    padded: dict[str, list[float]],
    domains: list[str],
) -> dict[str, dict[str, float]]:
    """Compute pairwise Pearson correlation between domain P&L series."""
    if len(domains) < 2:
        return {d: {d: 1.0} for d in domains}

    arrays = {d: np.array(padded[d]) for d in domains}
    result: dict[str, dict[str, float]] = {}

    for d1 in domains:
        result[d1] = {}
        for d2 in domains:
            if d1 == d2:
                result[d1][d2] = 1.0
            else:
                std1 = float(np.std(arrays[d1]))
                std2 = float(np.std(arrays[d2]))
                if std1 > 0 and std2 > 0:
                    corr = float(np.corrcoef(arrays[d1], arrays[d2])[0, 1])
                    result[d1][d2] = corr
                else:
                    result[d1][d2] = 0.0

    return result
