"""Quality-of-win metrics for calibrated sports betting.

Distinguishes blowout wins from squeaker victories. A team that
consistently wins by large margins (high dominance_index, high
blowout_pct) is a fundamentally different proposition than one
that ekes out close wins (high close_win_pct, low consistency).

Cross-sport: caller adjusts blowout_margin and close_margin for
NFL (14/3), MLB (5/1), NHL (3/1), etc.

The composite quality_score weights three signals:
    quality = 0.4 * dominance + 0.3 * (1 - close_win_pct) + 0.3 * consistency

Reference: Stern 1991 "On the Probability of Winning a Football Game"
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class WinStrengthConfig:
    """Configuration for win-strength metrics."""

    blowout_margin: int = 14  # NFL scale; caller adjusts for sport
    close_margin: int = 3
    decay_rate: float = 0.95  # exponential decay for recency weighting
    lookback_games: int = 20
    dominance_threshold: float = 0.6  # blowout_pct above this = dominant


@dataclass
class WinStrengthSignal:
    """Result of win-strength computation."""

    quality_score: float  # 0-1, composite quality of wins
    close_win_pct: float  # fraction of wins decided by <= close_margin
    blowout_pct: float  # fraction of wins by >= blowout_margin
    dominance_index: float  # recency-weighted avg margin of victory
    consistency: float  # 1 - std(margins)/mean(margins), higher = more consistent
    win_pct: float  # basic win percentage
    avg_margin: float  # average margin, positive = net winning


class WinStrengthCalculator:
    """Quality-of-win calculator for cross-sport margin analysis.

    Computes composite quality-of-win metrics from a sequence of
    game margins. Positive margins are wins, negative are losses,
    zero is a tie (counted as neither win nor loss for percentage
    calculations, but included in margin stats).

    Usage::

        calc = WinStrengthCalculator()
        signal = calc.compute([14, 3, -7, 21, 1, 10])
        print(signal.quality_score)   # composite 0-1
        print(signal.blowout_pct)     # fraction of wins >= 14

        features = calc.extract_features([14, 3, -7, 21, 1, 10])
        # {"ws_quality_score": ..., "ws_close_win_pct": ..., ...}

    Args:
        config: Optional configuration. Defaults to NFL-scale margins.
    """

    def __init__(self, config: WinStrengthConfig | None = None) -> None:
        self._config = config or WinStrengthConfig()

    @property
    def config(self) -> WinStrengthConfig:
        """Return current configuration."""
        return self._config

    def compute(self, margins: list[float]) -> WinStrengthSignal:
        """Compute all win-strength metrics from game margins.

        Args:
            margins: List of game margins (positive = win, negative = loss).
                     Truncated to lookback_games most recent entries.

        Returns:
            WinStrengthSignal with all computed metrics.
        """
        trimmed = margins[-self._config.lookback_games :]

        if not trimmed:
            return WinStrengthSignal(
                quality_score=0.0,
                close_win_pct=0.0,
                blowout_pct=0.0,
                dominance_index=0.0,
                consistency=0.0,
                win_pct=0.0,
                avg_margin=0.0,
            )

        arr = np.array(trimmed, dtype=np.float64)
        wins = arr[arr > 0]
        n_total = len(arr)
        n_wins = len(wins)

        win_pct = float(n_wins / n_total)
        avg_margin = float(np.mean(arr))

        close_win_pct = self._compute_close_win_pct(trimmed)
        blowout_pct = self._compute_blowout_pct(trimmed)
        dominance_index = self._compute_dominance_index(trimmed)
        consistency = self._compute_consistency(trimmed)
        quality_score = self._compute_quality_score(trimmed)

        logger.debug(
            "win_strength_computed",
            n_games=n_total,
            n_wins=n_wins,
            quality_score=round(quality_score, 4),
            dominance_index=round(dominance_index, 4),
        )

        return WinStrengthSignal(
            quality_score=quality_score,
            close_win_pct=close_win_pct,
            blowout_pct=blowout_pct,
            dominance_index=dominance_index,
            consistency=consistency,
            win_pct=win_pct,
            avg_margin=avg_margin,
        )

    def extract_features(self, margins: list[float]) -> dict[str, float]:
        """Extract a flat feature dictionary from game margins.

        Feature names are prefixed with ``ws_`` for namespace clarity.

        Args:
            margins: List of game margins.

        Returns:
            Dict with keys: ws_quality_score, ws_close_win_pct,
            ws_blowout_pct, ws_dominance_index, ws_consistency,
            ws_win_pct, ws_avg_margin.
        """
        signal = self.compute(margins)
        return {
            "ws_quality_score": signal.quality_score,
            "ws_close_win_pct": signal.close_win_pct,
            "ws_blowout_pct": signal.blowout_pct,
            "ws_dominance_index": signal.dominance_index,
            "ws_consistency": signal.consistency,
            "ws_win_pct": signal.win_pct,
            "ws_avg_margin": signal.avg_margin,
        }

    # ------------------------------------------------------------------
    # Internal methods
    # ------------------------------------------------------------------

    def _compute_quality_score(self, margins: list[float]) -> float:
        """Composite quality score: weighted blend of three signals.

        quality = 0.4 * dominance + 0.3 * (1 - close_win_pct) + 0.3 * consistency

        The dominance component uses a normalized dominance_index
        (clamped to [0, 1] via sigmoid-like scaling against
        blowout_margin).
        """
        if not margins:
            return 0.0

        dominance_raw = self._compute_dominance_index(margins)
        # Normalize dominance to [0, 1] by dividing by blowout_margin
        # and clamping. A dominance_index equal to blowout_margin maps to 1.0.
        dominance_norm = min(dominance_raw / self._config.blowout_margin, 1.0)
        dominance_norm = max(dominance_norm, 0.0)

        close_pct = self._compute_close_win_pct(margins)
        consistency = self._compute_consistency(margins)

        return 0.4 * dominance_norm + 0.3 * (1.0 - close_pct) + 0.3 * consistency

    def _compute_close_win_pct(self, margins: list[float]) -> float:
        """Fraction of wins decided by <= close_margin points."""
        if not margins:
            return 0.0

        arr = np.array(margins, dtype=np.float64)
        wins = arr[arr > 0]
        if len(wins) == 0:
            return 0.0

        close_wins = wins[wins <= self._config.close_margin]
        return float(len(close_wins) / len(wins))

    def _compute_blowout_pct(self, margins: list[float]) -> float:
        """Fraction of wins by >= blowout_margin points."""
        if not margins:
            return 0.0

        arr = np.array(margins, dtype=np.float64)
        wins = arr[arr > 0]
        if len(wins) == 0:
            return 0.0

        blowouts = wins[wins >= self._config.blowout_margin]
        return float(len(blowouts) / len(wins))

    def _compute_dominance_index(self, margins: list[float]) -> float:
        """Recency-weighted average of positive margins.

        The most recent game gets weight 1.0; each older game is
        multiplied by decay_rate. Only positive margins (wins) are
        included. If there are no wins, returns 0.0.
        """
        if not margins:
            return 0.0

        arr = np.array(margins, dtype=np.float64)
        n = len(arr)

        # Build decay weights: most recent = 1.0, oldest = decay^(n-1)
        weights = np.array(
            [self._config.decay_rate ** (n - 1 - i) for i in range(n)],
            dtype=np.float64,
        )

        # Mask to only wins (positive margins)
        win_mask = arr > 0
        if not np.any(win_mask):
            return 0.0

        win_margins = arr[win_mask]
        win_weights = weights[win_mask]

        total_weight = np.sum(win_weights)
        if total_weight == 0.0:
            return 0.0

        return float(np.sum(win_margins * win_weights) / total_weight)

    def _compute_consistency(self, margins: list[float]) -> float:
        """Consistency of margin outcomes: 1 - CV(margins).

        CV = std(margins) / |mean(margins)|. Higher consistency
        means the team wins (or loses) by similar margins each game.
        Clamped to [0, 1].

        Edge cases:
        - Single game: consistency = 1.0 (no variance).
        - Mean margin ~0: consistency = 0.0 (ambiguous).
        """
        if not margins:
            return 0.0

        arr = np.array(margins, dtype=np.float64)

        if len(arr) == 1:
            return 1.0

        mean_val = float(np.mean(arr))
        std_val = float(np.std(arr, ddof=0))

        if abs(mean_val) < 1e-9:
            return 0.0

        cv = std_val / abs(mean_val)
        return float(max(0.0, min(1.0, 1.0 - cv)))
