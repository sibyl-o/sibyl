"""Walk-forward backtesting for NFL prediction models.

Trains on seasons 1..N, predicts season N+1, advances the window.
Evaluates: accuracy, Brier score, log loss, calibration, ROI at
various Kelly fractions, and the mean model edge against the closing line.

Spreads are graded in the nflverse convention of ``games.spread_close`` (expected home
margin, positive = home favored) through :mod:`sibyl.domains.nfl.spread_convention`.
Until 2026-10-25 this module added the line instead (the sportsbook rule), which graded
Game Outcome v2's 2025 regular season 73.9% against the spread; correctly graded it is
131-140-1 (48.3%). Every ATS, edge and Kelly figure computed before that date is wrong.

Usage:
    from sibyl.domains.nfl.backtest import NFLBacktester
    from sibyl.domains.nfl.db import NFLDatabase, NFLDatabaseConfig

    db = NFLDatabase(NFLDatabaseConfig.from_env())
    bt = NFLBacktester(db, model_dir="/tmp/bt_models")
    report = bt.run(
        train_start=2022,
        test_seasons=[2024, 2025],
        min_train_seasons=2,
    )
    print(report.summary())
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from sibyl.backtesting.winprob import WalkForwardDeadline
from sibyl.domains.nfl import spread_convention

logger = logging.getLogger(__name__)


def _normal_cdf(x: float, loc: float = 0.0, scale: float = 1.0) -> float:
    """Standard normal CDF via erfc (no scipy)."""
    z = (x - loc) / scale
    return 0.5 * math.erfc(-z / math.sqrt(2))


def _log_loss(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Binary log loss, clipping predictions to avoid log(0)."""
    eps = 1e-15
    y_pred = np.clip(y_pred, eps, 1 - eps)
    return float(-np.mean(y_true * np.log(y_pred) + (1 - y_true) * np.log(1 - y_pred)))


def _brier_score(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Mean squared error between predicted probabilities and binary outcomes."""
    return float(np.mean((y_pred - y_true) ** 2))


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class GamePrediction:
    """Single game backtest prediction with outcome."""

    game_id: str
    season: int
    week: int
    home_team: str
    away_team: str

    # Model outputs
    predicted_spread: float
    predicted_total: float
    predicted_win_prob: float
    spread_std: float
    total_std: float

    # Actuals
    home_score: int
    away_score: int
    spread_close: float | None
    total_close: float | None

    @property
    def actual_spread(self) -> float:
        return float(self.home_score - self.away_score)

    @property
    def actual_total(self) -> float:
        return float(self.home_score + self.away_score)

    @property
    def home_won(self) -> bool:
        return self.home_score > self.away_score

    # --- Spread betting ---

    @property
    def spread_prob(self) -> float | None:
        """P(home covers the closing line); ``spread_close`` is nflverse (+ = home favored)."""
        if self.spread_close is None:
            return None
        return spread_convention.home_cover_probability(
            self.predicted_spread, self.spread_close, self.spread_std
        )

    @property
    def home_covered(self) -> bool | None:
        """Did home cover the closing line? None for a push or a missing line.

        A push drops out of ATS accuracy, the edge average and the Kelly simulation
        through their ``home_covered is not None`` / ``won is None`` filters.
        """
        return spread_convention.home_covered(self.actual_spread, self.spread_close)

    # --- Total betting ---

    @property
    def total_over_prob(self) -> float | None:
        """P(game total > closing total)."""
        if self.total_close is None:
            return None
        return 1.0 - _normal_cdf(
            self.total_close,
            loc=self.predicted_total,
            scale=self.total_std,
        )

    @property
    def total_went_over(self) -> bool | None:
        """Did game total exceed the closing total?"""
        if self.total_close is None:
            return None
        return self.actual_total > self.total_close


@dataclass
class SeasonReport:
    """Metrics for a single test season."""

    season: int
    n_games: int
    predictions: list[GamePrediction]

    # Win probability metrics
    win_accuracy: float = 0.0
    win_brier: float = 0.0
    win_log_loss: float = 0.0

    # Spread metrics
    spread_mae: float = 0.0
    spread_rmse: float = 0.0
    spread_ats_accuracy: float = 0.0  # Against the spread, pushes excluded
    # Mean signed model edge against the close, predicted margin - spread_close, in points,
    # over every graded game: the model's average home lean against the line, not the edge
    # on the bets it takes (a model whose large leans cancel prints +0.0). The name is
    # historical: this is not closing-line value either (the backtest bets AT the close, so
    # there is no earlier price to compare). summary_line prints it as "edge".
    spread_clv: float = 0.0

    # Total metrics
    total_mae: float = 0.0
    total_rmse: float = 0.0
    total_ou_accuracy: float = 0.0  # Over/under
    total_clv: float = 0.0

    # ROI at various Kelly fractions (spread bets at -110)
    roi_quarter_kelly: float = 0.0
    roi_half_kelly: float = 0.0
    roi_full_kelly: float = 0.0

    # Calibration (10 bins)
    calibration_bins: list[tuple[float, float, int]] = field(
        default_factory=list,
    )

    def summary_line(self) -> str:
        """One-line summary for table display."""
        return (
            f"{self.season}: {self.n_games}g | "
            f"win={self.win_accuracy:.1%} brier={self.win_brier:.4f} | "
            f"spread_mae={self.spread_mae:.1f} ATS={self.spread_ats_accuracy:.1%} "
            f"edge={self.spread_clv:+.1f} | "
            f"ROI(½K)={self.roi_half_kelly:+.1%}"
        )


@dataclass
class BacktestReport:
    """Aggregated results across all test seasons."""

    season_reports: list[SeasonReport]
    train_start: int
    min_train_seasons: int

    def summary(self) -> str:
        """Multi-line summary."""
        lines = [
            "=" * 70,
            "NFL Backtest Report",
            f"Training start: {self.train_start}, min train seasons: {self.min_train_seasons}",
            "=" * 70,
        ]
        for sr in self.season_reports:
            lines.append(sr.summary_line())
        lines.append("-" * 70)

        # Aggregate
        all_preds = [p for sr in self.season_reports for p in sr.predictions]
        n = len(all_preds)
        if n == 0:
            lines.append("No predictions.")
            return "\n".join(lines)

        y_true = np.array([int(p.home_won) for p in all_preds])
        y_pred = np.array([p.predicted_win_prob for p in all_preds])

        agg_acc = float(np.mean((y_pred >= 0.5) == y_true))
        agg_brier = _brier_score(y_true, y_pred)

        lines.append(f"TOTAL: {n}g | win={agg_acc:.1%} brier={agg_brier:.4f}")
        lines.append("=" * 70)
        return "\n".join(lines)

    @property
    def all_predictions(self) -> list[GamePrediction]:
        return [p for sr in self.season_reports for p in sr.predictions]

    def calibration_error(self) -> float:
        """Expected Calibration Error (ECE) across all predictions.

        ECE = sum(|predicted_mean - observed_freq| * count / total) per bin.
        Lower is better. < 0.02 is well-calibrated.
        """
        all_preds = self.all_predictions
        if not all_preds:
            return 0.0

        y_true = np.array([int(p.home_won) for p in all_preds])
        y_pred = np.array([p.predicted_win_prob for p in all_preds])
        bins = NFLBacktester._calibration_bins(y_true, y_pred)

        total = sum(c for _, _, c in bins)
        if total == 0:
            return 0.0

        ece = sum(abs(pred - obs) * count / total for pred, obs, count in bins if count > 0)
        return float(ece)

    def calibration_analysis(self) -> str:
        """Human-readable calibration analysis."""
        all_preds = self.all_predictions
        if not all_preds:
            return "No predictions to analyze."

        y_true = np.array([int(p.home_won) for p in all_preds])
        y_pred = np.array([p.predicted_win_prob for p in all_preds])
        bins = NFLBacktester._calibration_bins(y_true, y_pred)

        lines = ["Calibration Analysis (10 bins)", "-" * 50]
        lines.append(f"{'Pred':>8s} {'Obs':>8s} {'Count':>6s} {'Error':>8s}")

        for pred, obs, count in bins:
            if count > 0:
                err = pred - obs
                lines.append(
                    f"{pred:8.3f} {obs:8.3f} {count:6d} {err:+8.3f}",
                )

        ece = self.calibration_error()
        lines.append("-" * 50)
        lines.append(f"ECE: {ece:.4f}")

        if ece < 0.02:
            lines.append("Assessment: Well calibrated")
        elif ece < 0.05:
            lines.append("Assessment: Slightly miscalibrated — Platt scaling recommended")
        else:
            lines.append("Assessment: Significantly miscalibrated — recalibration needed")

        return "\n".join(lines)

    def kelly_analysis(self) -> str:
        """Compare ROI across Kelly fractions and recommend optimal fraction."""
        lines = ["Kelly Fraction Analysis", "-" * 50]

        for sr in self.season_reports:
            lines.append(
                f"  {sr.season}: "
                f"¼K={sr.roi_quarter_kelly:+.1%}  "
                f"½K={sr.roi_half_kelly:+.1%}  "
                f"1K={sr.roi_full_kelly:+.1%}"
            )

        # Aggregate recommendation
        if not self.season_reports:
            lines.append("No seasons to analyze.")
            return "\n".join(lines)

        avg_quarter = np.mean([sr.roi_quarter_kelly for sr in self.season_reports])
        avg_half = np.mean([sr.roi_half_kelly for sr in self.season_reports])
        avg_full = np.mean([sr.roi_full_kelly for sr in self.season_reports])

        lines.append("-" * 50)
        lines.append(f"  AVG:  ¼K={avg_quarter:+.1%}  ½K={avg_half:+.1%}  1K={avg_full:+.1%}")

        # Recommend based on Sharpe-like analysis
        rois = {
            0.25: [sr.roi_quarter_kelly for sr in self.season_reports],
            0.50: [sr.roi_half_kelly for sr in self.season_reports],
            1.00: [sr.roi_full_kelly for sr in self.season_reports],
        }

        best_fraction = 0.25  # Conservative default
        best_sharpe = -float("inf")
        for frac, roi_list in rois.items():
            mean = float(np.mean(roi_list))
            std = float(np.std(roi_list)) if len(roi_list) > 1 else 1.0
            sharpe = mean / std if std > 0 else 0.0
            if sharpe > best_sharpe:
                best_sharpe = sharpe
                best_fraction = frac

        lines.append(
            f"Recommendation: {best_fraction:.0%} Kelly "
            f"(best risk-adjusted return, Sharpe={best_sharpe:.2f})"
        )

        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Backtester
# ---------------------------------------------------------------------------


class NFLBacktester:
    """Walk-forward backtesting harness for NFL models.

    For each test season T:
      1. Train on [train_start .. T-1]
      2. For each game in T: extract features → predict
      3. Compare predictions to actuals and closing lines
      4. Compute metrics (accuracy, calibration, ROI)
    """

    VIG = 0.0455  # Standard -110 juice = 4.55% vig

    def __init__(
        self,
        db: Any,
        model_dir: str | Path = "/tmp/sibyl_backtest",
    ) -> None:
        self._db = db
        self._model_dir = Path(model_dir)

    def run(
        self,
        train_start: int = 2022,
        test_seasons: list[int] | None = None,
        min_train_seasons: int = 2,
        max_runtime_seconds: float | None = None,
    ) -> BacktestReport:
        """Run walk-forward backtest.

        Args:
            train_start: First season of training data.
            test_seasons: Seasons to test on. Defaults to [train_start+min_train, ...latest].
            min_train_seasons: Minimum training seasons before first test.
            max_runtime_seconds: Wall-clock budget for the (per-fold
                model-retraining) sweep. Raises :class:`TimeoutError` between
                folds once spent, so a slow leg can't blow ``autopilot retrain
                --all``'s systemd budget and trip a SIGTERM (OPS #2306). ``None``
                / ``<= 0`` disables the bound.

        Returns:
            BacktestReport with per-season and aggregate metrics.

        Raises:
            spread_convention.SpreadConventionError: a test season's lines are not
                nflverse (:meth:`_check_line_convention`). Every test season is checked
                before the first fold trains, so a refused run trains nothing.
        """
        available = self._available_seasons()
        if not available:
            raise ValueError("No completed seasons found in database")

        if test_seasons is None:
            first_test = train_start + min_train_seasons
            test_seasons = [s for s in available if s >= first_test]

        if not test_seasons:
            raise ValueError(
                f"No test seasons available. Available: {available}, "
                f"first eligible: {train_start + min_train_seasons}"
            )

        logger.info(
            "Backtest: train_start=%d, test_seasons=%s, min_train=%d",
            train_start,
            test_seasons,
            min_train_seasons,
        )

        deadline = WalkForwardDeadline(max_runtime_seconds)
        season_reports: list[SeasonReport] = []

        folds: list[tuple[int, list[int]]] = []
        for test_season in test_seasons:
            train_seasons = [s for s in available if train_start <= s < test_season]
            if len(train_seasons) < min_train_seasons:
                logger.warning(
                    "Skipping %d: only %d train seasons (need %d)",
                    test_season,
                    len(train_seasons),
                    min_train_seasons,
                )
                continue
            folds.append((test_season, train_seasons))

        # Every fold's test games and lines come first, so a season whose lines are not
        # nflverse is refused before any fold trains. Checked fold by fold, a negation in
        # the current season's ingest surfaced only after the earlier folds had trained.
        test_games = {season: self._fetch_test_games(season) for season, _ in folds}
        for season, games in test_games.items():
            if not games.empty:
                self._check_line_convention(season, games)

        for test_season, train_seasons in folds:
            deadline.check(domain="nfl", completed_folds=len(season_reports))
            logger.info(
                "Testing season %d (training on %s)",
                test_season,
                train_seasons,
            )
            report = self._run_single_season(train_seasons, test_season, test_games[test_season])
            season_reports.append(report)

        return BacktestReport(
            season_reports=season_reports,
            train_start=train_start,
            min_train_seasons=min_train_seasons,
        )

    def _available_seasons(self) -> list[int]:
        """Get seasons with completed games."""
        rows = self._db.fetch_all(
            """
            SELECT DISTINCT season FROM games
            WHERE home_score IS NOT NULL
              AND game_type = 'REG'
            ORDER BY season
            """,
            (),
        )
        return [int(r[0]) for r in rows]

    def _run_single_season(
        self,
        train_seasons: list[int],
        test_season: int,
        test_games: pd.DataFrame,
    ) -> SeasonReport:
        """Train, predict the test season, compute metrics.

        ``test_games`` is the season's ``_fetch_test_games`` frame, whose lines ``run()``
        has already checked. A season without completed games gets an empty report and no
        fold model: training on it would fail ("Validation set is empty") and abort the run.
        """
        from sibyl.domains.nfl.trainer import NFLModelTrainer

        if test_games.empty:
            return SeasonReport(season=test_season, n_games=0, predictions=[])

        # Train model for this fold
        output_dir = self._model_dir / f"fold_{test_season}"
        trainer = NFLModelTrainer(self._db, output_dir=output_dir)

        all_seasons = train_seasons + [test_season]
        metrics = trainer.train(
            seasons=all_seasons,
            val_season=test_season,
            # Backtest folds never ship — a fold whose calibrator fit fails
            # should still produce walk-forward metrics, not abort the sweep
            # (the fail-closed default protects SHIPPING models only).
            require_calibration=False,
        )

        logger.info("Fold %d train metrics: %s", test_season, metrics)

        # Load the just-trained model for inference
        from sibyl.domains.nfl.model import NFLModelLoadError, NFLPredictionModel

        model = NFLPredictionModel(model_dir=str(output_dir), db=self._db)
        try:
            model.load()
        except NFLModelLoadError:
            # An explicit model_dir that won't load now RAISES (so a registry
            # promotion to a missing artifact can't silently degrade a live book
            # to a 0.5 stub). A backtest fold keeps its old contract: log and
            # return an empty report rather than aborting the whole sweep.
            logger.exception("Model failed to load for fold %d", test_season)
            return SeasonReport(season=test_season, n_games=0, predictions=[])

        if not model._loaded:
            logger.error("Model failed to load for fold %d", test_season)
            return SeasonReport(season=test_season, n_games=0, predictions=[])

        # Generate predictions
        predictions = self._predict_games(model, test_games, test_season)

        # Compute metrics
        report = self._compute_metrics(test_season, predictions)

        model.unload()
        return report

    def _fetch_test_games(self, season: int) -> pd.DataFrame:
        """Fetch completed games with closing lines for a season."""
        df = self._db.fetch_dataframe(
            """
            SELECT game_id, season, week, home_team, away_team,
                   home_score, away_score,
                   spread_close, total_close,
                   home_moneyline, away_moneyline
            FROM games
            WHERE season = %s
              AND game_type = 'REG'
              AND home_score IS NOT NULL
              AND away_score IS NOT NULL
            ORDER BY week
            """,
            (season,),
        )
        if df is None:
            return pd.DataFrame()
        logger.info("Test season %d: %d games", season, len(df))
        return df

    @staticmethod
    def _check_line_convention(season: int, games: pd.DataFrame) -> None:
        """Refuse to grade a season whose lines are not nflverse; warn when it cannot tell.

        Every ATS, edge and Kelly figure assumes ``spread_close`` is nflverse
        ``spread_line`` (positive = home favored). The check compares the line's sign with
        the moneyline favorite (:func:`spread_convention.check_nflverse_convention`); on
        nflverse's 2018-2025 seasons they disagree in at most two games a season. Raises
        :class:`spread_convention.SpreadConventionError` when fewer than 90% of the decided
        games agree (``MIN_FAVORITE_AGREEMENT``). Logs a WARNING and goes on when fewer than
        20 games decide anything (``MIN_DECIDED_GAMES``): a game decides nothing without a
        nonzero line and two valid moneylines that name a favorite.
        """

        def column(name: str) -> list[float | None]:
            if name not in games.columns:
                return [None] * len(games)
            return [_safe_float(v) for v in games[name]]

        result = spread_convention.check_nflverse_convention(
            zip(column("spread_close"), column("home_moneyline"), column("away_moneyline"))
        )
        if result.verdict == "not_nflverse":
            raise spread_convention.SpreadConventionError(
                f"season {season}: spread_close names the moneyline favorite in only "
                f"{result.agreeing} of {result.decided} games, so it is not nflverse "
                "spread_line (positive = home favored) and cannot be graded"
            )
        if result.verdict == "insufficient":
            logger.warning(
                "Test season %d: only %d games have a nonzero line and two valid moneylines "
                "that name a favorite (%d needed), too few to check that spread_close is "
                "nflverse; grading it unchecked",
                season,
                result.decided,
                spread_convention.MIN_DECIDED_GAMES,
            )

    def _predict_games(
        self,
        model: Any,
        games_df: pd.DataFrame,
        season: int,
    ) -> list[GamePrediction]:
        """Run model inference on each test game."""
        from sibyl.domains.base import ContractMetadata

        predictions: list[GamePrediction] = []

        for _, row in games_df.iterrows():
            home = row["home_team"]
            away = row["away_team"]
            week = int(row["week"])

            model.set_week(season, week)

            meta = ContractMetadata(
                domain="nfl",
                contract_type="win",
                raw_id=f"BT-{row['game_id']}",
                extra={"home_team": home, "away_team": away, "season": season},
            )

            result = model.predict_full(f"BT-{row['game_id']}", meta, week=week)

            pred = GamePrediction(
                game_id=row["game_id"],
                season=season,
                week=week,
                home_team=home,
                away_team=away,
                predicted_spread=result.get("home_spread", 0.0),
                predicted_total=result.get("total_points", 0.0),
                predicted_win_prob=result.get("home_win_probability", 0.5),
                spread_std=result.get("spread_std", 13.5),
                total_std=result.get("total_std", 13.1),
                home_score=int(row["home_score"]),
                away_score=int(row["away_score"]),
                spread_close=_safe_float(row.get("spread_close")),
                total_close=_safe_float(row.get("total_close")),
            )
            predictions.append(pred)

        logger.info(
            "Generated %d predictions for season %d",
            len(predictions),
            season,
        )
        return predictions

    def _compute_metrics(
        self,
        season: int,
        predictions: list[GamePrediction],
    ) -> SeasonReport:
        """Compute all metrics from predictions."""
        n = len(predictions)
        if n == 0:
            return SeasonReport(season=season, n_games=0, predictions=[])

        report = SeasonReport(season=season, n_games=n, predictions=predictions)

        # --- Win probability metrics ---
        y_true = np.array([int(p.home_won) for p in predictions])
        y_pred = np.array([p.predicted_win_prob for p in predictions])

        win_preds = (y_pred >= 0.5).astype(int)
        report.win_accuracy = float(np.mean(win_preds == y_true))
        report.win_brier = _brier_score(y_true, y_pred)
        report.win_log_loss = _log_loss(y_true, y_pred)

        # --- Spread metrics ---
        actual_spreads = np.array([p.actual_spread for p in predictions])
        pred_spreads = np.array([p.predicted_spread for p in predictions])

        report.spread_mae = float(np.mean(np.abs(pred_spreads - actual_spreads)))
        report.spread_rmse = float(
            np.sqrt(np.mean((pred_spreads - actual_spreads) ** 2)),
        )

        # Against-the-spread accuracy (only games with closing lines)
        ats_preds = [p for p in predictions if p.home_covered is not None]
        if ats_preds:
            ats_correct = sum(
                1
                for p in ats_preds
                if (p.spread_prob is not None and p.spread_prob >= 0.5) == p.home_covered
            )
            report.spread_ats_accuracy = ats_correct / len(ats_preds)

            # Mean model edge against the closing line (see SeasonReport.spread_clv).
            clv_values = [
                spread_convention.model_edge(p.predicted_spread, p.spread_close)
                for p in ats_preds
                if p.spread_close is not None
            ]
            if clv_values:
                report.spread_clv = float(np.mean(clv_values))

        # --- Total metrics ---
        actual_totals = np.array([p.actual_total for p in predictions])
        pred_totals = np.array([p.predicted_total for p in predictions])

        report.total_mae = float(np.mean(np.abs(pred_totals - actual_totals)))
        report.total_rmse = float(
            np.sqrt(np.mean((pred_totals - actual_totals) ** 2)),
        )

        ou_preds = [p for p in predictions if p.total_went_over is not None]
        if ou_preds:
            ou_correct = sum(
                1
                for p in ou_preds
                if (p.total_over_prob is not None and p.total_over_prob >= 0.5) == p.total_went_over
            )
            report.total_ou_accuracy = ou_correct / len(ou_preds)

            # Total CLV
            total_clv_values = [
                p.predicted_total - p.total_close  # type: ignore[operator]
                for p in ou_preds
                if p.total_close is not None
            ]
            if total_clv_values:
                report.total_clv = float(np.mean(total_clv_values))

        # --- ROI at Kelly fractions ---
        report.roi_quarter_kelly = self._kelly_roi(ats_preds, fraction=0.25)
        report.roi_half_kelly = self._kelly_roi(ats_preds, fraction=0.5)
        report.roi_full_kelly = self._kelly_roi(ats_preds, fraction=1.0)

        # --- Calibration ---
        report.calibration_bins = self._calibration_bins(y_true, y_pred)

        return report

    def _kelly_roi(
        self,
        predictions: list[GamePrediction],
        fraction: float = 0.5,
        min_edge: float = 0.02,
    ) -> float:
        """Simulate Kelly-criterion betting on spread bets at -110.

        Args:
            predictions: Games with closing lines.
            fraction: Kelly fraction (0.25 = quarter-Kelly).
            min_edge: Minimum edge to place a bet.

        Returns:
            ROI as a fraction (e.g., 0.05 = 5% return).
        """
        if not predictions:
            return 0.0

        bankroll = 1000.0
        initial = bankroll
        # At -110, you risk $110 to win $100. Breakeven prob = 110/210 ≈ 52.38%
        breakeven_prob = 110.0 / 210.0

        for p in predictions:
            if p.spread_prob is None:
                continue

            # Determine bet side: home or away spread
            home_edge = p.spread_prob - breakeven_prob
            away_edge = (1 - p.spread_prob) - breakeven_prob

            if home_edge > min_edge:
                edge = home_edge
                won = p.home_covered
            elif away_edge > min_edge:
                edge = away_edge
                won = not p.home_covered if p.home_covered is not None else None
            else:
                continue  # No edge

            if won is None:
                continue

            # Standard Kelly: f* = (p*b - q) / b where b = decimal_odds - 1
            # At -110: bet $110 to win $100, so decimal odds = 1.909, b = 0.909
            decimal_odds = 100.0 / 110.0 + 1.0  # 1.909
            b = decimal_odds - 1.0
            # edge = p - (1/decimal_odds) ≈ p - implied_prob
            # Recover p from edge + implied_prob, then apply Kelly
            implied_prob = 1.0 / decimal_odds
            win_prob = implied_prob + edge
            lose_prob = 1.0 - win_prob
            kelly_size = (win_prob * b - lose_prob) / b if b > 0 else 0.0
            kelly_size = max(kelly_size, 0.0)
            bet_size = bankroll * kelly_size * fraction

            # Cap at 10% of bankroll for safety
            bet_size = min(bet_size, bankroll * 0.10)
            bet_size = max(bet_size, 0.0)

            if won:
                bankroll += bet_size * (decimal_odds - 1.0)
            else:
                bankroll -= bet_size

        return (bankroll - initial) / initial

    @staticmethod
    def _calibration_bins(
        y_true: np.ndarray,
        y_pred: np.ndarray,
        n_bins: int = 10,
    ) -> list[tuple[float, float, int]]:
        """Compute calibration bins: (predicted_mean, observed_freq, count).

        For a perfectly calibrated model, predicted_mean ≈ observed_freq
        in each bin.
        """
        bins: list[tuple[float, float, int]] = []
        edges = np.linspace(0.0, 1.0, n_bins + 1)

        for i in range(n_bins):
            lo, hi = edges[i], edges[i + 1]
            mask = (y_pred >= lo) & (y_pred < hi) if i < n_bins - 1 else (y_pred >= lo)
            count = int(mask.sum())
            if count == 0:
                bins.append((float((lo + hi) / 2), 0.0, 0))
            else:
                pred_mean = float(y_pred[mask].mean())
                obs_freq = float(y_true[mask].mean())
                bins.append((pred_mean, obs_freq, count))

        return bins


def _safe_float(val: Any) -> float | None:
    """Convert to float, returning None for missing/null values."""
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None
