"""EXPERIMENTAL — NOT WIRED (2026-06-04).

This module is built but not connected to any scanner/executor/CLI/systemd
path. The shipped PEAD logic lives in ``domains/equities/earnings_drift.py``
(the CAR/SUE calculator). Do NOT assume this is validated beyond its own unit
test; reconcile with ``earnings_drift.py`` before wiring it in.

PEAD + Options Strategy — earnings-driven alpha with IV crush.

Combines two well-documented effects:
1. **Pre-earnings IV crush**: Implied volatility inflates before earnings
   announcements.  Selling straddles/strangles 2-5 days before earnings
   captures the IV crush when realized vol is less than implied.
2. **Post-earnings drift (PEAD)**: Stocks with large earnings surprises
   (SUE > 1.5) continue to drift in the surprise direction for 60+ days
   (Bernard & Thomas 1989).

Strategy flow:
    Pre-Earnings (2-5 days before):
        if IV percentile > 80th AND SUE history suggests direction:
            SELL short-dated straddle → capture IV crush
    Post-Earnings (0-60 days after):
        if SUE > 1.5 (strong beat):
            BUY stock / calls → ride positive drift
        if SUE < -1.5 (strong miss):
            SHORT stock / buy puts → ride negative drift

This strategy generates alpha orthogonal to the equity ranker because
it trades event-driven momentum, not cross-sectional value.

Usage:
    strategy = PEADOptionsStrategy(config=PEADConfig())
    signals = await strategy.generate_signals(context)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class PEADConfig:
    """Configuration for PEAD + Options strategy."""

    # Pre-earnings IV crush
    pre_earnings_window_days: int = 5  # Enter N days before earnings
    iv_percentile_threshold: float = 0.80  # Min IV percentile to sell premium
    min_iv_realized_spread: float = 0.05  # Min IV - RV spread

    # Post-earnings drift
    sue_threshold: float = 1.5  # Min |SUE| to enter drift trade
    drift_hold_days: int = 60  # Hold drift position N days
    drift_entry_delay_days: int = 1  # Enter 1 day after announcement

    # Sizing
    base_kelly: float = 0.10
    max_kelly: float = 0.20
    max_positions: int = 5

    # Risk
    stop_loss_pct: float = 0.08  # 8% stop loss
    profit_take_pct: float = 0.15  # 15% profit take


@dataclass
class PEADSignal:
    """A PEAD strategy signal."""

    ticker: str
    signal_type: str  # "iv_crush" | "drift_long" | "drift_short"
    sue_score: float | None  # SUE at earnings
    iv_percentile: float | None  # Current IV percentile
    edge_estimate: float  # Estimated edge in decimal
    kelly_fraction: float  # Recommended position size
    earnings_date: date | None  # Upcoming/recent earnings date
    days_to_earnings: int | None  # Negative = days after earnings
    confidence: float  # 0-1 signal confidence


@dataclass
class PEADState:
    """Current positions and state for the PEAD strategy."""

    positions: list[dict[str, Any]] = field(default_factory=list)
    total_pnl_pct: float = 0.0
    signals_generated: int = 0
    trades_taken: int = 0


class PEADOptionsStrategy:
    """Event-driven earnings strategy combining IV crush with PEAD.

    This is a standalone strategy that runs alongside the equity ranker,
    generating signals for a separate options/equity overlay portfolio.
    """

    def __init__(self, config: PEADConfig | None = None) -> None:
        self.config = config or PEADConfig()
        self._state = PEADState()

    def scan_universe(
        self,
        tickers: list[str],
        earnings_calendar: dict[str, date],
        iv_data: dict[str, dict[str, float]],
        sue_data: dict[str, float],
        today: date | None = None,
    ) -> list[PEADSignal]:
        """Scan universe for PEAD and IV crush opportunities.

        Args:
            tickers: List of tickers to scan.
            earnings_calendar: Ticker -> next earnings date.
            iv_data: Ticker -> {iv_percentile, iv_realized_spread, iv_atm}.
            sue_data: Ticker -> most recent SUE score.
            today: Current date (default: today).

        Returns:
            List of actionable PEADSignals.
        """
        today = today or date.today()
        signals: list[PEADSignal] = []

        for ticker in tickers:
            earnings_dt = earnings_calendar.get(ticker)
            if earnings_dt is None:
                continue

            days_to_earn = (earnings_dt - today).days
            iv_info = iv_data.get(ticker, {})
            sue = sue_data.get(ticker)

            # Pre-earnings IV crush opportunity
            if 0 < days_to_earn <= self.config.pre_earnings_window_days:
                iv_pct = iv_info.get("iv_percentile", 0.0)
                iv_rv_spread = iv_info.get("iv_realized_spread", 0.0)

                if (
                    iv_pct >= self.config.iv_percentile_threshold
                    and iv_rv_spread >= self.config.min_iv_realized_spread
                ):
                    # Estimate edge from IV crush: higher IV percentile = more crush
                    edge = min(iv_rv_spread * 0.5, 0.15)  # Cap at 15%
                    confidence = min(iv_pct, 0.95)

                    signals.append(
                        PEADSignal(
                            ticker=ticker,
                            signal_type="iv_crush",
                            sue_score=sue,
                            iv_percentile=iv_pct,
                            edge_estimate=round(edge, 4),
                            kelly_fraction=round(
                                min(self.config.base_kelly * confidence, self.config.max_kelly),
                                4,
                            ),
                            earnings_date=earnings_dt,
                            days_to_earnings=days_to_earn,
                            confidence=round(confidence, 4),
                        )
                    )

            # Post-earnings drift opportunity
            if (
                -self.config.drift_hold_days <= days_to_earn <= -self.config.drift_entry_delay_days
                and sue is not None
            ):
                abs_sue = abs(sue)
                if abs_sue >= self.config.sue_threshold:
                    # Drift direction matches surprise direction
                    drift_dir = "drift_long" if sue > 0 else "drift_short"

                    # Edge scales with SUE magnitude, decays with time since earnings
                    days_since = abs(days_to_earn)
                    time_decay = max(0.0, 1.0 - days_since / self.config.drift_hold_days)
                    edge = min(abs_sue * 0.02 * time_decay, 0.12)
                    confidence = min(0.5 + abs_sue * 0.1, 0.90) * time_decay

                    signals.append(
                        PEADSignal(
                            ticker=ticker,
                            signal_type=drift_dir,
                            sue_score=sue,
                            iv_percentile=iv_info.get("iv_percentile"),
                            edge_estimate=round(edge, 4),
                            kelly_fraction=round(
                                min(self.config.base_kelly * confidence, self.config.max_kelly),
                                4,
                            ),
                            earnings_date=earnings_dt,
                            days_to_earnings=days_to_earn,
                            confidence=round(confidence, 4),
                        )
                    )

        # Sort by edge, take top max_positions
        signals.sort(key=lambda s: s.edge_estimate, reverse=True)
        signals = signals[: self.config.max_positions]

        self._state.signals_generated += len(signals)
        logger.info(
            "PEAD scan: %d signals from %d tickers (iv_crush=%d, drift_long=%d, drift_short=%d)",
            len(signals),
            len(tickers),
            sum(1 for s in signals if s.signal_type == "iv_crush"),
            sum(1 for s in signals if s.signal_type == "drift_long"),
            sum(1 for s in signals if s.signal_type == "drift_short"),
        )

        return signals

    def should_exit(
        self,
        position: dict[str, Any],
        current_pnl_pct: float,
    ) -> tuple[bool, str]:
        """Check exit conditions for a PEAD position.

        Args:
            position: Position dict with entry info.
            current_pnl_pct: Current unrealized P&L as percentage.

        Returns:
            (should_exit, reason)
        """
        if current_pnl_pct >= self.config.profit_take_pct:
            return True, "profit_take"
        if current_pnl_pct <= -self.config.stop_loss_pct:
            return True, "stop_loss"

        # Time-based exit for drift trades
        signal_type = position.get("signal_type", "")
        if "drift" in signal_type:
            days_held = position.get("days_held", 0)
            if days_held >= self.config.drift_hold_days:
                return True, "time_expiry"

        return False, ""
