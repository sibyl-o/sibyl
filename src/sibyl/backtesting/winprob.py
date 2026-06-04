"""Shared win-probability walk-forward backtest result types (F11).

The NHL and MLB walk-forward backtesters score per-game home-win probability
against the realized outcome. Unlike the NFL backtester, the NHL/MLB schemas
persist no closing-line / odds data (there is no ``nhl_odds`` / ``mlb_odds``
table and ``predict_full`` returns a single collapsed ``probability``), so
spread/total/CLV/Kelly-ROI metrics are not computable. That is fine: the
autopilot canary gate (``sibyl.autopilot.retrain_loop``) consumes only

  * ``hit_rate`` — directional accuracy (P(home) >= 0.5 matched home_won)
  * ``ic``       — Brier skill score, ``1 - brier / 0.25`` (0.25 = the Brier
                   of a constant 50%-on-everything predictor)

so these lightweight types carry exactly that and nothing more. ``winprob_metrics``
is duck-typed on ``season_reports[].predictions[].{predicted_win_prob, home_won}``,
so it also works on the NFL ``BacktestReport`` — the three sports domains share
one metric mapper.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np


@dataclass
class WinProbPrediction:
    """A single backtest game: predicted home-win probability vs the outcome."""

    game_id: str
    season: int
    game_date: date | None
    home_team: str
    away_team: str
    predicted_win_prob: float  # P(home win), in [0, 1]
    home_score: int
    away_score: int

    @property
    def home_won(self) -> bool:
        return self.home_score > self.away_score


@dataclass
class WinProbSeasonReport:
    """Per-test-season predictions + aggregate win-probability metrics."""

    season: int
    n_games: int
    predictions: list[WinProbPrediction] = field(default_factory=list)
    win_accuracy: float = 0.0
    win_brier: float = 0.0

    def summary_line(self) -> str:
        return (
            f"{self.season}: {self.n_games}g | "
            f"win={self.win_accuracy:.1%} brier={self.win_brier:.4f}"
        )


@dataclass
class WinProbReport:
    """Aggregated walk-forward results across all test seasons."""

    season_reports: list[WinProbSeasonReport] = field(default_factory=list)
    train_start: int = 0
    min_train_seasons: int = 2
    domain: str = ""

    @property
    def all_predictions(self) -> list[WinProbPrediction]:
        return [p for sr in self.season_reports for p in sr.predictions]

    def summary(self) -> str:
        lines = [
            "=" * 60,
            f"{self.domain.upper()} Win-Probability Backtest",
            f"Training start: {self.train_start}, min train seasons: {self.min_train_seasons}",
            "=" * 60,
        ]
        for sr in self.season_reports:
            lines.append(sr.summary_line())
        preds = self.all_predictions
        lines.append("-" * 60)
        if not preds:
            lines.append("No predictions.")
            return "\n".join(lines)
        metrics = winprob_metrics(self)
        lines.append(
            f"TOTAL: {len(preds)}g | hit_rate={metrics.get('hit_rate', 0.0):.1%} "
            f"ic(brier-skill)={metrics.get('ic', 0.0):+.4f}"
        )
        lines.append("=" * 60)
        return "\n".join(lines)


def compute_season_metrics(predictions: list[WinProbPrediction]) -> tuple[float, float]:
    """(win_accuracy, win_brier) for one season's predictions. (0, 0) if empty."""
    if not predictions:
        return 0.0, 0.0
    y_true = np.array([1.0 if p.home_won else 0.0 for p in predictions])
    y_pred = np.array([p.predicted_win_prob for p in predictions])
    accuracy = float(np.mean((y_pred >= 0.5).astype(float) == y_true))
    brier = float(np.mean((y_pred - y_true) ** 2))
    return accuracy, brier


def winprob_metrics(report: Any) -> dict[str, float]:
    """Map a win-probability report → autopilot canary gate metrics.

    ``hit_rate`` ← aggregate directional accuracy; ``ic`` ← Brier skill score
    (``1 - brier / 0.25``). Returns ``{}`` when there are no predictions, so
    the gate reports NO_BASELINE rather than scoring an empty run. Duck-typed:
    accepts any object exposing ``season_reports[].predictions[]`` whose entries
    have ``.predicted_win_prob`` and ``.home_won`` (incl. NFL ``BacktestReport``).
    """
    if report is None:
        return {}
    season_reports = getattr(report, "season_reports", None) or []
    all_preds = [p for sr in season_reports for p in getattr(sr, "predictions", []) or []]
    if not all_preds:
        return {}

    n = len(all_preds)
    correct = sum(1 for p in all_preds if (p.predicted_win_prob >= 0.5) == bool(p.home_won))
    hit_rate = correct / n
    brier = sum((p.predicted_win_prob - (1.0 if p.home_won else 0.0)) ** 2 for p in all_preds) / n
    skill = 1.0 - brier / 0.25
    return {"hit_rate": float(hit_rate), "ic": float(skill)}
