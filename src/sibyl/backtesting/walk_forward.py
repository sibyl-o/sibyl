"""Walk-forward analysis with out-of-sample protocol.

Implements anchored and rolling walk-forward backtesting with embargo
periods between train and test windows to prevent lookahead bias.

Usage::

    wf = WalkForwardBacktester(
        train_bars=252, test_bars=63, embargo_bars=5, anchored=True,
    )
    results = wf.run(timestamps, predictions, labels, prices)

Reference: walk-forward-analysis-oos-protocol [equities, P2].
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WalkForwardConfig:
    train_bars: int = 252
    test_bars: int = 63
    embargo_bars: int = 5
    anchored: bool = True
    min_train_bars: int = 126
    step_bars: int | None = None  # None → step = test_bars


@dataclass
class FoldResult:
    fold_idx: int
    train_start: int
    train_end: int
    test_start: int
    test_end: int
    n_train: int
    n_test: int
    accuracy: float = 0.0
    brier: float = 0.0
    sharpe: float = 0.0
    mean_return: float = 0.0
    max_drawdown_pct: float = 0.0
    predictions: list[float] = field(default_factory=list)
    labels: list[int] = field(default_factory=list)
    pnl_series: list[float] = field(default_factory=list)


@dataclass
class WalkForwardResult:
    config: WalkForwardConfig
    folds: list[FoldResult] = field(default_factory=list)
    oos_accuracy: float = 0.0
    oos_brier: float = 0.0
    oos_sharpe: float = 0.0
    oos_max_drawdown_pct: float = 0.0
    n_folds: int = 0
    total_oos_bars: int = 0
    degradation_ratio: float = 0.0

    def summary(self) -> dict[str, float]:
        return {
            "n_folds": float(self.n_folds),
            "total_oos_bars": float(self.total_oos_bars),
            "oos_accuracy": round(self.oos_accuracy, 4),
            "oos_brier": round(self.oos_brier, 4),
            "oos_sharpe": round(self.oos_sharpe, 4),
            "oos_max_drawdown_pct": round(self.oos_max_drawdown_pct, 4),
            "degradation_ratio": round(self.degradation_ratio, 4),
        }


class WalkForwardBacktester:
    """Walk-forward backtester with configurable windows.

    Supports anchored (expanding) and rolling train windows.
    Embargo period between train and test prevents lookahead.
    """

    def __init__(self, config: WalkForwardConfig | None = None) -> None:
        self._config = config or WalkForwardConfig()

    @property
    def config(self) -> WalkForwardConfig:
        return self._config

    def generate_folds(self, n_bars: int) -> list[tuple[int, int, int, int]]:
        """Generate (train_start, train_end, test_start, test_end) tuples.

        Indices are [inclusive, exclusive).
        """
        cfg = self._config
        step = cfg.step_bars if cfg.step_bars is not None else cfg.test_bars
        folds: list[tuple[int, int, int, int]] = []

        if cfg.anchored:
            train_start = 0
            train_end = cfg.train_bars
        else:
            train_start = 0
            train_end = cfg.train_bars

        while True:
            test_start = train_end + cfg.embargo_bars
            test_end = test_start + cfg.test_bars

            if test_end > n_bars:
                # Partial last fold — only if we have at least 1 test bar
                if test_start < n_bars:
                    folds.append((train_start, train_end, test_start, n_bars))
                break

            folds.append((train_start, train_end, test_start, test_end))

            # Advance
            if cfg.anchored:
                train_end += step
            else:
                train_start += step
                train_end += step

            # Check minimum train size
            if train_end - train_start < cfg.min_train_bars:
                break

        return folds

    def run(
        self,
        predictions: np.ndarray | list[float],
        labels: np.ndarray | list[int],
        *,
        pnl: np.ndarray | list[float] | None = None,
    ) -> WalkForwardResult:
        """Run walk-forward analysis on pre-computed predictions.

        Parameters
        ----------
        predictions : array-like
            Model probability predictions, one per bar.
        labels : array-like
            Binary outcomes, one per bar.
        pnl : array-like | None
            Pre-computed per-bar P&L. If None, computed from predictions.
        """
        preds = np.asarray(predictions, dtype=float)
        labs = np.asarray(labels, dtype=int)
        n_bars = len(preds)

        if len(labs) != n_bars:
            raise ValueError(f"predictions ({n_bars}) and labels ({len(labs)}) length mismatch")

        pnl_arr = np.asarray(pnl, dtype=float) if pnl is not None else None

        folds_spec = self.generate_folds(n_bars)
        folds: list[FoldResult] = []

        all_oos_preds: list[float] = []
        all_oos_labels: list[int] = []
        all_oos_pnl: list[float] = []

        for idx, (tr_s, tr_e, te_s, te_e) in enumerate(folds_spec):
            test_preds = preds[te_s:te_e]
            test_labels = labs[te_s:te_e]
            n_test = len(test_preds)

            if n_test == 0:
                continue

            # Accuracy
            correct = np.sum((test_preds >= 0.5) == (test_labels == 1))
            accuracy = float(correct / n_test) if n_test > 0 else 0.0

            # Brier
            brier = float(np.mean((test_preds - test_labels) ** 2))

            # P&L
            if pnl_arr is not None:
                fold_pnl = pnl_arr[te_s:te_e].tolist()
            else:
                fold_pnl = self._simple_pnl(test_preds, test_labels)

            # Sharpe
            if fold_pnl:
                pnl_a = np.array(fold_pnl)
                mean_r = float(np.mean(pnl_a))
                std_r = float(np.std(pnl_a, ddof=1)) if len(pnl_a) > 1 else 1.0
                sharpe = (mean_r / std_r * math.sqrt(252)) if std_r > 0 else 0.0
            else:
                mean_r = 0.0
                sharpe = 0.0

            # Max drawdown
            max_dd = self._max_drawdown(fold_pnl)

            fold = FoldResult(
                fold_idx=idx,
                train_start=tr_s,
                train_end=tr_e,
                test_start=te_s,
                test_end=te_e,
                n_train=tr_e - tr_s,
                n_test=n_test,
                accuracy=accuracy,
                brier=brier,
                sharpe=sharpe,
                mean_return=mean_r,
                max_drawdown_pct=max_dd,
                predictions=test_preds.tolist(),
                labels=test_labels.tolist(),
                pnl_series=fold_pnl,
            )
            folds.append(fold)

            all_oos_preds.extend(test_preds.tolist())
            all_oos_labels.extend(test_labels.tolist())
            all_oos_pnl.extend(fold_pnl)

        # Aggregate OOS metrics
        if all_oos_preds:
            oos_preds_a = np.array(all_oos_preds)
            oos_labels_a = np.array(all_oos_labels)
            oos_correct = np.sum((oos_preds_a >= 0.5) == (oos_labels_a == 1))
            oos_accuracy = float(oos_correct / len(oos_preds_a))
            oos_brier = float(np.mean((oos_preds_a - oos_labels_a) ** 2))
        else:
            oos_accuracy = 0.0
            oos_brier = 0.0

        if all_oos_pnl:
            oos_a = np.array(all_oos_pnl)
            oos_mean = float(np.mean(oos_a))
            oos_std = float(np.std(oos_a, ddof=1)) if len(oos_a) > 1 else 1.0
            oos_sharpe = (oos_mean / oos_std * math.sqrt(252)) if oos_std > 0 else 0.0
        else:
            oos_sharpe = 0.0

        oos_max_dd = self._max_drawdown(all_oos_pnl)

        # Degradation ratio: last fold accuracy / first fold accuracy
        if len(folds) >= 2 and folds[0].accuracy > 0:
            degradation = folds[-1].accuracy / folds[0].accuracy
        else:
            degradation = 1.0

        return WalkForwardResult(
            config=self._config,
            folds=folds,
            oos_accuracy=oos_accuracy,
            oos_brier=oos_brier,
            oos_sharpe=oos_sharpe,
            oos_max_drawdown_pct=oos_max_dd,
            n_folds=len(folds),
            total_oos_bars=len(all_oos_preds),
            degradation_ratio=degradation,
        )

    @staticmethod
    def _simple_pnl(preds: np.ndarray, labels: np.ndarray) -> list[float]:
        """Simple bet P&L: +1 if correct, -1 if wrong, scaled by edge."""
        pnl: list[float] = []
        for p, y in zip(preds, labels):
            edge = abs(p - 0.5)
            if edge < 0.02:
                pnl.append(0.0)
                continue
            correct = (p >= 0.5) == (y == 1)
            pnl.append(edge if correct else -edge)
        return pnl

    @staticmethod
    def _max_drawdown(pnl_series: list[float]) -> float:
        if not pnl_series:
            return 0.0
        equity = 1.0
        peak = 1.0
        max_dd = 0.0
        for ret in pnl_series:
            equity *= 1.0 + ret
            if equity > peak:
                peak = equity
            dd = (peak - equity) / peak if peak > 0 else 0.0
            if dd > max_dd:
                max_dd = dd
        return max_dd * 100.0
