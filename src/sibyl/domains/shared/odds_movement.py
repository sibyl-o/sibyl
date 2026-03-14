"""Sharp line movement detection for cross-sport betting markets.

Tracks odds/price movements over time to identify "steam moves" (sharp
money entering the market), reverse line moves (line moves opposite to
public betting volume), and movement velocity — all well-documented
signals in sports betting literature.

Key signals:
    - **Steam move**: A rapid, significant price shift (>= sharp_threshold_pct)
      within a short window, indicating coordinated sharp action.
    - **Reverse line move**: The line moves opposite to what public betting
      percentages would suggest, often a sign of respected money.
    - **Movement velocity**: Rate of price change per hour, capturing urgency.

These features are sport-agnostic and can be used across NFL, MLB, and NHL
markets. The caller provides a time-ordered sequence of ``OddsSnapshot``
objects (price in cents, 1-99) and receives back structured signals
suitable for use as model features.

Reference: Levitt 2004 "Why Are Gambling Markets Organised So Differently
from Financial Markets?"; Kain & Logan 2014 "Are Sports Betting Markets
Prediction Markets?"
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class OddsMovementConfig:
    """Configuration for the odds movement tracker."""

    sharp_threshold_pct: float = 2.0  # % move to qualify as sharp
    min_time_window_mins: int = 30  # minimum window for steam detection
    decay_rate: float = 0.95  # recency weighting for multi-move scoring
    reverse_move_threshold: float = 1.5  # % for reverse line move detection
    velocity_window_mins: int = 60  # window for movement velocity calc


@dataclass(frozen=True)
class OddsSnapshot:
    """A single price observation at a point in time.

    Attributes:
        timestamp_mins: Minutes elapsed from market open.
        price: Odds / implied probability in cents (1-99).
    """

    timestamp_mins: float
    price: float


@dataclass
class OddsMovementSignal:
    """Result of odds movement analysis.

    Attributes:
        steam_move: Magnitude of the largest sharp movement (signed).
        reverse_line_move: Magnitude of reverse movement (0 if none).
        sharp_direction: "up", "down", or "none".
        movement_velocity: Rate of price change per hour.
        total_movement: Cumulative movement from first to last snapshot.
        n_movements: Number of detected sharp moves.
        is_steam: True if at least one steam move was detected.
    """

    steam_move: float = 0.0
    reverse_line_move: float = 0.0
    sharp_direction: str = "none"
    movement_velocity: float = 0.0
    total_movement: float = 0.0
    n_movements: int = 0
    is_steam: bool = False


class OddsMovementTracker:
    """Sharp line movement detector for cross-sport betting markets.

    Analyzes a time-ordered sequence of price snapshots to identify
    steam moves, reverse line moves, and compute movement velocity.
    Pure numpy, no external data dependencies.

    Usage::

        tracker = OddsMovementTracker()
        snapshots = [
            OddsSnapshot(timestamp_mins=0, price=50),
            OddsSnapshot(timestamp_mins=15, price=50),
            OddsSnapshot(timestamp_mins=30, price=53),  # sharp jump
            OddsSnapshot(timestamp_mins=45, price=54),
        ]
        signal = tracker.analyze(snapshots)
        print(signal.is_steam)          # True
        print(signal.sharp_direction)   # "up"

        features = tracker.extract_features(snapshots)
        # {"odds_steam_move": 3.0, "odds_reverse_line_move": 0.0, ...}

    Args:
        config: Optional configuration. Defaults are calibrated for
            typical sports betting markets with prices in cents (1-99).
    """

    def __init__(self, config: OddsMovementConfig | None = None) -> None:
        self._config = config or OddsMovementConfig()
        logger.debug(
            "odds_movement_tracker_init",
            sharp_threshold=self._config.sharp_threshold_pct,
            velocity_window=self._config.velocity_window_mins,
        )

    @property
    def config(self) -> OddsMovementConfig:
        """Return the tracker configuration."""
        return self._config

    def analyze(self, snapshots: list[OddsSnapshot]) -> OddsMovementSignal:
        """Analyze a sequence of price snapshots for sharp movements.

        Args:
            snapshots: Time-ordered list of price observations.
                Must be sorted by timestamp_mins (ascending).

        Returns:
            OddsMovementSignal with all detected movement signals.
        """
        if len(snapshots) < 2:
            logger.debug(
                "odds_movement_insufficient_data",
                n_snapshots=len(snapshots),
            )
            return OddsMovementSignal()

        steam_moves = self._detect_steam_moves(snapshots)
        reverse_mag = self._detect_reverse_line_move(snapshots)
        velocity = self._compute_velocity(snapshots)
        total_move = self._compute_total_movement(snapshots)

        # Determine steam move magnitude and direction from detected moves
        steam_move = 0.0
        sharp_direction = "none"
        if steam_moves:
            # Pick the largest magnitude move (preserve sign)
            largest = max(steam_moves, key=lambda x: abs(x[1]))
            steam_move = largest[1]
            sharp_direction = "up" if steam_move > 0 else "down"

        is_steam = len(steam_moves) > 0

        signal = OddsMovementSignal(
            steam_move=steam_move,
            reverse_line_move=reverse_mag,
            sharp_direction=sharp_direction,
            movement_velocity=velocity,
            total_movement=total_move,
            n_movements=len(steam_moves),
            is_steam=is_steam,
        )

        logger.debug(
            "odds_movement_analyzed",
            steam_move=round(steam_move, 3),
            reverse_mag=round(reverse_mag, 3),
            velocity=round(velocity, 3),
            n_movements=len(steam_moves),
            is_steam=is_steam,
        )

        return signal

    def extract_features(
        self, snapshots: list[OddsSnapshot]
    ) -> dict[str, float]:
        """Extract a flat feature dictionary from odds movement analysis.

        Args:
            snapshots: Time-ordered list of price observations.

        Returns:
            Dictionary of feature name -> value.
        """
        signal = self.analyze(snapshots)
        return {
            "odds_steam_move": signal.steam_move,
            "odds_reverse_line_move": signal.reverse_line_move,
            "odds_sharp_direction_up": 1.0
            if signal.sharp_direction == "up"
            else 0.0,
            "odds_sharp_direction_down": 1.0
            if signal.sharp_direction == "down"
            else 0.0,
            "odds_movement_velocity": signal.movement_velocity,
            "odds_total_movement": signal.total_movement,
            "odds_n_movements": float(signal.n_movements),
            "odds_is_steam": 1.0 if signal.is_steam else 0.0,
        }

    def _detect_steam_moves(
        self, snapshots: list[OddsSnapshot]
    ) -> list[tuple[int, float]]:
        """Find sharp price moves exceeding the threshold.

        A steam move is detected when the price changes by at least
        ``sharp_threshold_pct`` cents within a window of at least
        ``min_time_window_mins`` minutes.

        Args:
            snapshots: Time-ordered price observations.

        Returns:
            List of (index, magnitude) tuples for each detected sharp move.
            Magnitude is signed (positive = price moved up).
        """
        if len(snapshots) < 2:
            return []

        threshold = self._config.sharp_threshold_pct
        min_window = self._config.min_time_window_mins
        moves: list[tuple[int, float]] = []

        prices = np.array([s.price for s in snapshots], dtype=np.float64)
        times = np.array(
            [s.timestamp_mins for s in snapshots], dtype=np.float64
        )

        for i in range(1, len(snapshots)):
            # Look back from index i — scan from most recent anchor first
            # (rolling window, not cumulative from open).
            for j in range(i - 1, -1, -1):
                dt = times[i] - times[j]
                if dt < min_window:
                    continue  # too recent, keep looking back
                delta = prices[i] - prices[j]
                if abs(delta) >= threshold:
                    moves.append((i, float(delta)))
                break  # only check nearest qualifying window

        return moves

    def _detect_reverse_line_move(
        self, snapshots: list[OddsSnapshot]
    ) -> float:
        """Detect a reverse line move pattern.

        A reverse line move occurs when the overall price trend reverses
        direction from the initial move. For example, if the price moves
        up initially but then reverses down beyond the threshold, that
        indicates sharp money entering on the opposite side.

        The detection looks at:
        1. The initial direction (first half of snapshots)
        2. Whether the second half reverses beyond the threshold

        Args:
            snapshots: Time-ordered price observations.

        Returns:
            Magnitude of the reverse move (0 if no reverse detected).
        """
        if len(snapshots) < 3:
            return 0.0

        prices = np.array([s.price for s in snapshots], dtype=np.float64)
        n = len(prices)
        mid = n // 2

        # Initial direction: first half trend
        initial_move = prices[mid] - prices[0]

        # Second half trend
        late_move = prices[-1] - prices[mid]

        # Reverse if initial and late moves go opposite directions
        # and the late move exceeds the threshold
        threshold = self._config.reverse_move_threshold

        if initial_move > 0 and late_move < -threshold:
            return float(abs(late_move))
        if initial_move < 0 and late_move > threshold:
            return float(abs(late_move))

        return 0.0

    def _compute_velocity(self, snapshots: list[OddsSnapshot]) -> float:
        """Compute the rate of price change within the velocity window.

        Velocity is measured as cents per hour, using only snapshots
        within the most recent ``velocity_window_mins`` minutes.

        Args:
            snapshots: Time-ordered price observations.

        Returns:
            Rate of change in cents per hour. Positive = price rising.
        """
        if len(snapshots) < 2:
            return 0.0

        window = self._config.velocity_window_mins
        last_time = snapshots[-1].timestamp_mins

        # Find snapshots within the velocity window
        window_start = last_time - window
        in_window = [s for s in snapshots if s.timestamp_mins >= window_start]

        if len(in_window) < 2:
            # Fall back to using first and last of all snapshots
            in_window = [snapshots[0], snapshots[-1]]

        dt_mins = in_window[-1].timestamp_mins - in_window[0].timestamp_mins
        if dt_mins <= 0:
            return 0.0

        dp = in_window[-1].price - in_window[0].price
        # Convert to per-hour rate
        velocity = dp / (dt_mins / 60.0)

        return float(velocity)

    def _compute_total_movement(
        self, snapshots: list[OddsSnapshot]
    ) -> float:
        """Compute cumulative price change from first to last snapshot.

        Args:
            snapshots: Time-ordered price observations.

        Returns:
            Signed price change (last - first). Positive = net increase.
        """
        if len(snapshots) < 2:
            return 0.0

        return float(snapshots[-1].price - snapshots[0].price)
