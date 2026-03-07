"""Economics backtest — evaluate model accuracy on historical macro events.

Simulates historical FOMC decisions, CPI releases, payrolls, and GDP against
the rule-based + Bayesian model. Economics events happen 8-12x/year, so the
backtest focuses on calibration and Brier score rather than P&L.

Usage:
    backtester = EconomicsBacktester(model=model)
    result = backtester.run(events)

    # Or generate events from known history:
    events = EconomicsBacktester.generate_fed_events()
    result = backtester.run(events)
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sibyl.domains.base import ContractMetadata
from sibyl.domains.economics.parser import EconomicsContractParser

logger = logging.getLogger(__name__)


@dataclass
class EconomicsBacktestEvent:
    """A historical macro event for backtesting.

    Attributes:
        contract_id: Kalshi-style ticker (e.g., KXFEDDECISION-24MAR-H0).
        outcome: 1 if the contract settled YES, 0 if NO.
        event_date: Date of the event (for feature extraction as_of).
        market_mid_cents: Market mid at time of prediction (optional).
        description: Human-readable event description.
    """

    contract_id: str
    outcome: int  # 1 = YES settled, 0 = NO settled
    event_date: datetime
    market_mid_cents: int = 50  # Default 50/50 if no market data
    description: str = ""


@dataclass
class EconomicsBacktestTrade:
    """A single backtest trade."""

    contract_id: str
    description: str
    model_prob: float
    market_prob: float
    outcome: int
    edge_cents: float
    pnl_cents: float  # +99 if bought YES at 50¢ and settled YES, etc.
    indicator: str = ""


@dataclass
class EconomicsBacktestResult:
    """Aggregate results from an economics backtest run."""

    n_events: int = 0
    n_correct: int = 0
    accuracy: float = 0.0
    brier_score: float = 0.0
    log_loss: float = 0.0
    calibration_error: float = 0.0  # ECE (Expected Calibration Error)
    total_pnl_cents: int = 0
    trades: list[EconomicsBacktestTrade] = field(default_factory=list)
    by_indicator: dict[str, dict[str, Any]] = field(default_factory=dict)

    # Calibration bins: predicted_prob_bin → (n, mean_pred, mean_outcome)
    calibration_bins: dict[str, tuple[int, float, float]] = field(
        default_factory=dict,
    )


class EconomicsBacktester:
    """Backtest economics model against historical macro events.

    The backtester:
    1. Parses each event's contract_id through the economics parser
    2. Calls model.predict_full() with any provided macro context
    3. Computes Brier score, accuracy, calibration, and simulated P&L
    4. Groups results by indicator type (CPI, GDP, RATE_CUTS, etc.)
    """

    def __init__(
        self,
        model: Any,
        *,
        min_edge_cents: float = 3.0,
    ) -> None:
        self._model = model
        self._parser = EconomicsContractParser()
        self._min_edge = min_edge_cents

    def run(
        self,
        events: list[EconomicsBacktestEvent],
        *,
        macro_context: dict[str, Any] | None = None,
    ) -> EconomicsBacktestResult:
        """Run backtest over historical events.

        Args:
            events: List of historical macro events with known outcomes.
            macro_context: Optional shared FRED macro data dict passed to
                model.predict_full(). If None, model uses defaults/cache.

        Returns:
            EconomicsBacktestResult with aggregate and per-trade metrics.
        """
        result = EconomicsBacktestResult()
        context = macro_context or {}

        indicator_stats: dict[str, list[EconomicsBacktestTrade]] = {}

        for event in events:
            trade = self._evaluate_event(event, context)
            if trade is None:
                continue

            result.trades.append(trade)
            result.n_events += 1

            if (trade.model_prob >= 0.5) == (trade.outcome == 1):
                result.n_correct += 1

            result.total_pnl_cents += round(trade.pnl_cents)

            indicator_stats.setdefault(trade.indicator, []).append(trade)

        if result.n_events > 0:
            result.accuracy = result.n_correct / result.n_events
            result.brier_score = self._compute_brier(result.trades)
            result.log_loss = self._compute_log_loss(result.trades)
            result.calibration_bins = self._compute_calibration(result.trades)
            result.calibration_error = self._compute_ece(result.calibration_bins)

        # Per-indicator breakdown
        for ind, trades in indicator_stats.items():
            n = len(trades)
            correct = sum(
                1 for t in trades
                if (t.model_prob >= 0.5) == (t.outcome == 1)
            )
            brier = self._compute_brier(trades)
            pnl = sum(round(t.pnl_cents) for t in trades)
            result.by_indicator[ind] = {
                "n_events": n,
                "accuracy": correct / n if n > 0 else 0.0,
                "brier_score": brier,
                "pnl_cents": pnl,
            }

        logger.info(
            "Economics backtest: %d events, acc=%.3f, brier=%.4f, pnl=%d¢",
            result.n_events, result.accuracy, result.brier_score,
            result.total_pnl_cents,
        )
        return result

    def _evaluate_event(
        self,
        event: EconomicsBacktestEvent,
        context: dict[str, Any],
    ) -> EconomicsBacktestTrade | None:
        """Evaluate a single event against the model."""
        parsed = self._parser.parse(event.contract_id)
        if parsed is None:
            logger.debug("Cannot parse: %s", event.contract_id)
            return None

        try:
            prediction = self._model.predict_full(
                event.contract_id,
                parsed,
                as_of=event.event_date,
                **context,
            )
            model_prob = prediction.get("probability", 0.5)
        except Exception as e:
            logger.debug("Prediction failed for %s: %s", event.contract_id, e)
            model_prob = 0.5

        market_prob = event.market_mid_cents / 100.0
        model_cents = model_prob * 100.0
        edge_cents = model_cents - event.market_mid_cents

        # Simulate P&L: buy YES if model_prob > market, buy NO if model_prob < market
        if abs(edge_cents) >= self._min_edge:
            if edge_cents > 0:
                # Buy YES at market_mid
                if event.outcome == 1:
                    pnl = 100 - event.market_mid_cents  # Settled at 100
                else:
                    pnl = -event.market_mid_cents  # Lost buy cost
            else:
                # Buy NO at (100 - market_mid)
                if event.outcome == 0:
                    pnl = event.market_mid_cents  # NO settled at 100
                else:
                    pnl = -(100 - event.market_mid_cents)  # Lost buy cost
        else:
            pnl = 0.0  # No trade — edge below threshold

        indicator = parsed.extra.get("indicator", "UNKNOWN")

        return EconomicsBacktestTrade(
            contract_id=event.contract_id,
            description=event.description,
            model_prob=model_prob,
            market_prob=market_prob,
            outcome=event.outcome,
            edge_cents=edge_cents,
            pnl_cents=pnl,
            indicator=indicator,
        )

    @staticmethod
    def _compute_brier(trades: list[EconomicsBacktestTrade]) -> float:
        """Brier score: mean squared error of predicted prob vs outcome."""
        if not trades:
            return 0.0
        return sum(
            (t.model_prob - t.outcome) ** 2 for t in trades
        ) / len(trades)

    @staticmethod
    def _compute_log_loss(trades: list[EconomicsBacktestTrade]) -> float:
        """Log loss (cross-entropy) of predictions."""
        if not trades:
            return 0.0
        eps = 1e-7
        total = 0.0
        for t in trades:
            p = max(eps, min(1 - eps, t.model_prob))
            total += -(t.outcome * math.log(p) + (1 - t.outcome) * math.log(1 - p))
        return total / len(trades)

    @staticmethod
    def _compute_calibration(
        trades: list[EconomicsBacktestTrade],
    ) -> dict[str, tuple[int, float, float]]:
        """Compute calibration bins (10 bins from 0-100%)."""
        bins: dict[str, list[tuple[float, int]]] = {}
        for t in trades:
            bin_idx = min(int(t.model_prob * 10), 9)
            label = f"{bin_idx * 10}-{(bin_idx + 1) * 10}%"
            bins.setdefault(label, []).append((t.model_prob, t.outcome))

        result: dict[str, tuple[int, float, float]] = {}
        for label, items in bins.items():
            n = len(items)
            mean_pred = sum(p for p, _ in items) / n
            mean_outcome = sum(o for _, o in items) / n
            result[label] = (n, mean_pred, mean_outcome)
        return result

    @staticmethod
    def _compute_ece(
        bins: dict[str, tuple[int, float, float]],
    ) -> float:
        """Expected Calibration Error from calibration bins."""
        if not bins:
            return 0.0
        total_n = sum(n for n, _, _ in bins.values())
        if total_n == 0:
            return 0.0
        ece = sum(
            n * abs(mean_pred - mean_outcome)
            for n, mean_pred, mean_outcome in bins.values()
        ) / total_n
        return ece

    # ------------------------------------------------------------------
    # Historical event generators
    # ------------------------------------------------------------------

    @staticmethod
    def generate_fed_events() -> list[EconomicsBacktestEvent]:
        """Generate historical FOMC decision events (2022-2025).

        These are known outcomes — used to evaluate model calibration.
        """
        # Historical FOMC decisions: (date, action, bps_change, description)
        fomc_history = [
            ("2024-01-31", "hold", 0, "Jan 2024: hold at 5.25-5.50"),
            ("2024-03-20", "hold", 0, "Mar 2024: hold at 5.25-5.50"),
            ("2024-05-01", "hold", 0, "May 2024: hold at 5.25-5.50"),
            ("2024-06-12", "hold", 0, "Jun 2024: hold at 5.25-5.50"),
            ("2024-07-31", "hold", 0, "Jul 2024: hold at 5.25-5.50"),
            ("2024-09-18", "cut", 50, "Sep 2024: 50bp cut to 4.75-5.00"),
            ("2024-11-07", "cut", 25, "Nov 2024: 25bp cut to 4.50-4.75"),
            ("2024-12-18", "cut", 25, "Dec 2024: 25bp cut to 4.25-4.50"),
            ("2025-01-29", "hold", 0, "Jan 2025: hold at 4.25-4.50"),
            ("2025-03-19", "hold", 0, "Mar 2025: hold at 4.25-4.50"),
        ]

        events: list[EconomicsBacktestEvent] = []
        month_map = {
            1: "JAN", 2: "FEB", 3: "MAR", 4: "APR", 5: "MAY", 6: "JUN",
            7: "JUL", 8: "AUG", 9: "SEP", 10: "OCT", 11: "NOV", 12: "DEC",
        }

        for date_str, action, bps, desc in fomc_history:
            dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
            yy = dt.year % 100
            mon = month_map[dt.month]

            # Generate HOLD contract — settled YES when action == "hold"
            hold_ticker = f"KXFEDDECISION-{yy}{mon}-H0"
            events.append(EconomicsBacktestEvent(
                contract_id=hold_ticker,
                outcome=1 if action == "hold" else 0,
                event_date=dt,
                description=desc,
            ))

            # Generate CUT contracts if applicable
            if action == "cut":
                cut_n = bps // 25
                cut_ticker = f"KXFEDDECISION-{yy}{mon}-C{cut_n}"
                events.append(EconomicsBacktestEvent(
                    contract_id=cut_ticker,
                    outcome=1,
                    event_date=dt,
                    description=f"{desc} (cut {bps}bp)",
                ))

        return events
