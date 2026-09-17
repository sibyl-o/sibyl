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
from datetime import UTC, datetime, timedelta
from typing import Any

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
    source_url: str = ""
    target_contract: str = ""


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
    input_basis: str = "unverified_shared_or_default_inputs"
    pnl_basis: str = "simulated_midpoints_without_execution_costs"
    historical_input_proofs: list[dict[str, Any]] = field(default_factory=list)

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
        historical_context: Any | None = None,
    ) -> EconomicsBacktestResult:
        """Run backtest over historical events.

        Args:
            events: List of historical macro events with known outcomes.
            macro_context: Optional shared FRED macro data dict passed to
                model.predict_full(). If None, model uses defaults/cache.

        Returns:
            EconomicsBacktestResult with aggregate and per-trade metrics.
        """
        if historical_context is not None and macro_context is not None:
            raise ValueError("historical inputs cannot be mixed with a shared macro context")
        result = EconomicsBacktestResult()
        if historical_context is not None:
            from sibyl.domains.economics.historical_context import CPIHistoricalContext

            if not isinstance(historical_context, CPIHistoricalContext):
                raise ValueError("a source-validated CPI historical context is required")
            result.input_basis = "original_cpi_and_fred_point_vintages"
        context = macro_context or {}

        indicator_stats: dict[str, list[EconomicsBacktestTrade]] = {}

        for event in events:
            event_context = (
                historical_context.for_event(event) if historical_context is not None else context
            )
            trade = self._evaluate_event(event, event_context)
            if trade is None:
                if historical_context is not None:
                    raise ValueError("historical model refused a cohort event")
                continue

            if historical_context is not None:
                result.historical_input_proofs.append(event_context["historical_input_proof"])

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
            correct = sum(1 for t in trades if (t.model_prob >= 0.5) == (t.outcome == 1))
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
            result.n_events,
            result.accuracy,
            result.brier_score,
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
        if parsed is None or parsed.extra.get("target_error"):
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
            if (
                prediction.get("refusal_reason")
                or not isinstance(model_prob, (int, float))
                or not math.isfinite(model_prob)
                or not 0 <= model_prob <= 1
            ):
                return None
        except Exception as e:
            logger.debug("Prediction failed for %s: %s", event.contract_id, e)
            return None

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
            pnl = 0  # No trade — edge below threshold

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
        return sum((t.model_prob - t.outcome) ** 2 for t in trades) / len(trades)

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
        ece = (
            sum(n * abs(mean_pred - mean_outcome) for n, mean_pred, mean_outcome in bins.values())
            / total_n
        )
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
            1: "JAN",
            2: "FEB",
            3: "MAR",
            4: "APR",
            5: "MAY",
            6: "JUN",
            7: "JUL",
            8: "AUG",
            9: "SEP",
            10: "OCT",
            11: "NOV",
            12: "DEC",
        }

        for date_str, action, bps, desc in fomc_history:
            dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
            yy = dt.year % 100
            mon = month_map[dt.month]

            from sibyl.domains.economics.targets import (
                FED_CATEGORIES,
                FED_DELTA_TARGET,
                fed_decision_matches,
            )

            delta = -bps if action == "cut" else bps
            for category in FED_CATEGORIES:
                events.append(
                    EconomicsBacktestEvent(
                        contract_id=f"KXFEDDECISION-{yy}{mon}-{category}",
                        outcome=int(fed_decision_matches(category, delta)),
                        event_date=dt,
                        description=desc,
                        source_url="https://www.federalreserve.gov/newsevents/pressreleases/monetary"
                        + date_str.replace("-", "")
                        + "a.htm",
                        target_contract=FED_DELTA_TARGET,
                    )
                )

        return events

    @staticmethod
    def generate_cpi_events(releases=None, *, thresholds=None) -> list[EconomicsBacktestEvent]:
        """Generate strict monthly CPI outcomes only from original release evidence.

        No built-in annual/revised history is relabeled. The default 50-cent
        price is an explicit simulation placeholder, not a historical quote and
        never a function of the realized outcome. Original labels alone do not
        establish point-in-time macro features for an OOS performance claim.
        """
        from sibyl.domains.economics.data.official_releases import validate_cpi_release
        from sibyl.domains.economics.targets import CPI_MOM_TARGET, cpi_matches

        if thresholds is None:
            thresholds = [-0.1, 0.0, 0.1, 0.2, 0.3, 0.4, 0.5]
        months = (
            "JAN",
            "FEB",
            "MAR",
            "APR",
            "MAY",
            "JUN",
            "JUL",
            "AUG",
            "SEP",
            "OCT",
            "NOV",
            "DEC",
        )
        events = []
        for record in releases or []:
            release = validate_cpi_release(record)
            for threshold in thresholds:
                events.append(
                    EconomicsBacktestEvent(
                        contract_id=(
                            f"KXCPI-{release.year % 100:02d}"
                            f"{months[release.month - 1]}-T{threshold}"
                        ),
                        outcome=int(cpi_matches(threshold, release.value)),
                        event_date=release.published_at - timedelta(seconds=1),
                        description=(
                            f"Original monthly CPI {release.value:.1f}%, "
                            f"strictly above {threshold}%"
                        ),
                        source_url=release.source_url,
                        target_contract=CPI_MOM_TARGET,
                    )
                )
        return events

    @staticmethod
    def generate_gdp_events() -> list[EconomicsBacktestEvent]:
        """Generate historical GDP advance estimate events (2024-2025).

        Uses threshold contracts: KXGDP-YYQ{n}-T{X} settles YES if GDP >= X%.
        Actual GDP advance estimates sourced from BEA.
        """
        # (release_date, quarter, actual_pct, description)
        gdp_history = [
            ("2024-01-25", "Q4", 3.3, "2023 Q4 GDP advance: 3.3%"),
            ("2024-04-25", "Q1", 1.6, "2024 Q1 GDP advance: 1.6%"),
            ("2024-07-25", "Q2", 2.8, "2024 Q2 GDP advance: 2.8%"),
            ("2024-10-30", "Q3", 2.8, "2024 Q3 GDP advance: 2.8%"),
            ("2025-01-30", "Q4", 2.3, "2024 Q4 GDP advance: 2.3%"),
        ]

        thresholds = [1.0, 1.5, 2.0, 2.5, 3.0]
        quarter_num = {"Q1": 1, "Q2": 2, "Q3": 3, "Q4": 4}

        events: list[EconomicsBacktestEvent] = []
        for date_str, quarter, actual, desc in gdp_history:
            dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
            yy = dt.year % 100
            qn = quarter_num[quarter]

            for thresh in thresholds:
                ticker = f"KXGDP-{yy}Q{qn}-T{thresh}"
                outcome = 1 if actual >= thresh else 0
                if actual - thresh > 1.0:
                    mid = 85
                elif actual - thresh > 0:
                    mid = 60
                elif actual - thresh > -0.5:
                    mid = 35
                else:
                    mid = 15
                events.append(
                    EconomicsBacktestEvent(
                        contract_id=ticker,
                        outcome=outcome,
                        event_date=dt,
                        market_mid_cents=mid,
                        description=f"{desc} (>={thresh}%?)",
                    )
                )

        return events

    @staticmethod
    def generate_payrolls_events() -> list[EconomicsBacktestEvent]:
        """Generate historical Non-Farm Payrolls release events (2024-2025).

        Uses threshold contracts: KXPAYROLLS-YYMM-T{X} settles YES if NFP >= XK.
        Actual NFP values sourced from BLS (initial prints).
        """
        # (release_date, month, actual_k, description)
        payrolls_history = [
            ("2024-01-05", "JAN", 216, "Dec 2023 NFP: +216K"),
            ("2024-02-02", "FEB", 353, "Jan 2024 NFP: +353K"),
            ("2024-03-08", "MAR", 275, "Feb 2024 NFP: +275K"),
            ("2024-04-05", "APR", 303, "Mar 2024 NFP: +303K"),
            ("2024-05-03", "MAY", 175, "Apr 2024 NFP: +175K"),
            ("2024-06-07", "JUN", 272, "May 2024 NFP: +272K"),
            ("2024-07-05", "JUL", 206, "Jun 2024 NFP: +206K"),
            ("2024-08-02", "AUG", 114, "Jul 2024 NFP: +114K"),
            ("2024-09-06", "SEP", 142, "Aug 2024 NFP: +142K"),
            ("2024-10-04", "OCT", 254, "Sep 2024 NFP: +254K"),
            ("2024-11-01", "NOV", 12, "Oct 2024 NFP: +12K (hurricane)"),
            ("2024-12-06", "DEC", 227, "Nov 2024 NFP: +227K"),
            ("2025-01-10", "JAN", 256, "Dec 2024 NFP: +256K"),
            ("2025-02-07", "FEB", 143, "Jan 2025 NFP: +143K"),
        ]

        thresholds = [100, 150, 200, 250, 300]

        events: list[EconomicsBacktestEvent] = []
        for date_str, month, actual_k, desc in payrolls_history:
            dt = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=UTC)
            yy = dt.year % 100

            for thresh in thresholds:
                ticker = f"KXPAYROLLS-{yy}{month}-T{thresh}"
                outcome = 1 if actual_k >= thresh else 0
                if actual_k - thresh > 100:
                    mid = 80
                elif actual_k - thresh > 0:
                    mid = 60
                elif actual_k - thresh > -50:
                    mid = 35
                else:
                    mid = 15
                events.append(
                    EconomicsBacktestEvent(
                        contract_id=ticker,
                        outcome=outcome,
                        event_date=dt,
                        market_mid_cents=mid,
                        description=f"{desc} (>={thresh}K?)",
                    )
                )

        return events
