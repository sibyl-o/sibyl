"""Portfolio-level risk analytics: VaR, stress testing, scenario analysis.

Computes daily risk metrics from position data and historical prices.
Designed to run as a daily batch job or on-demand via CLI/API.

All monetary values are in **cents** (1-99 = 1-99% implied probability
for prediction market positions).

Usage::

    analyzer = PortfolioRiskAnalyzer()
    report = analyzer.daily_report(positions, price_history)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class StressScenario:
    """A named stress scenario with per-domain shock magnitudes."""

    name: str
    description: str
    shocks: dict[str, float]  # domain → fractional loss (e.g., -0.30 = -30%)
    reference_date: str | None = None  # optional historical date


@dataclass
class ScenarioResult:
    """Result of applying a stress scenario to the portfolio."""

    name: str
    loss_cents: int
    loss_pct: float
    reference_date: str | None = None


@dataclass
class RiskReport:
    """Complete daily risk report."""

    date: str
    portfolio_value_cents: int
    var_95_cents: int  # 95% 1-day VaR (historical simulation)
    var_99_cents: int  # 99% 1-day VaR
    es_95_cents: int = 0  # 95% Expected Shortfall (CVaR)
    es_99_cents: int = 0  # 99% Expected Shortfall
    max_stress_loss_cents: int = 0  # Worst historical scenario
    worst_scenario: str = ""  # Name of worst scenario
    position_count: int = 0
    concentration_pct: float = 0.0  # Largest position as % of portfolio
    scenarios: list[ScenarioResult] = field(default_factory=list)
    domain_exposure: dict[str, int] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Built-in stress scenarios
# ---------------------------------------------------------------------------

BUILTIN_SCENARIOS: list[StressScenario] = [
    StressScenario(
        name="COVID Crash",
        description="March 2020 broad market selloff",
        shocks={
            "crypto": -0.50,
            "equities": -0.30,
            "nfl": -0.05,
            "mlb": -0.05,
            "nhl": -0.05,
            "economics": -0.10,
            "weather": -0.02,
            "_default": -0.30,
        },
        reference_date="2020-03-16",
    ),
    StressScenario(
        name="FTX Collapse",
        description="November 2022 crypto contagion",
        shocks={
            "crypto": -0.50,
            "equities": -0.05,
            "_default": -0.05,
        },
        reference_date="2022-11-08",
    ),
    StressScenario(
        name="Flash Crash",
        description="Sudden 10% drop within 1 hour",
        shocks={
            "_default": -0.10,
        },
    ),
    StressScenario(
        name="Regime Change",
        description="All positions move 2 standard deviations against us",
        shocks={
            # Applied as 2 * historical daily vol; we use a fixed proxy
            "_default": -0.15,
            "crypto": -0.25,
            "equities": -0.12,
        },
    ),
]


# ---------------------------------------------------------------------------
# PortfolioRiskAnalyzer
# ---------------------------------------------------------------------------


class PortfolioRiskAnalyzer:
    """Compute portfolio risk metrics from positions + historical data.

    Parameters
    ----------
    lookback_days:
        Number of historical days to use for VaR calculation.
    scenarios:
        Stress scenarios to apply. Defaults to ``BUILTIN_SCENARIOS``.
    """

    def __init__(
        self,
        lookback_days: int = 252,
        scenarios: list[StressScenario] | None = None,
    ) -> None:
        self.lookback_days = lookback_days
        self.scenarios = scenarios if scenarios is not None else list(BUILTIN_SCENARIOS)

    # -- VaR ----------------------------------------------------------------

    def compute_var(
        self,
        portfolio_value_cents: int,
        historical_returns: list[float],
    ) -> tuple[int, int]:
        """Historical VaR at 95% and 99% confidence.

        Parameters
        ----------
        portfolio_value_cents:
            Current total portfolio value in cents.
        historical_returns:
            Daily portfolio returns as fractions (e.g., -0.02 = -2%).

        Returns
        -------
        tuple of (var_95_cents, var_99_cents) — both as positive loss values.
        """
        if not historical_returns:
            return (0, 0)

        sorted_returns = sorted(historical_returns)
        n = len(sorted_returns)

        # Percentile indices (lower tail = losses).
        # floor(n * p) gives the correct index for historical simulation.
        idx_5 = max(0, int((n - 1) * 0.05))
        idx_1 = max(0, int((n - 1) * 0.01))

        var_95_pct = sorted_returns[idx_5]
        var_99_pct = sorted_returns[idx_1]

        # VaR is a positive loss figure
        var_95_cents = max(0, int(-var_95_pct * portfolio_value_cents))
        var_99_cents = max(0, int(-var_99_pct * portfolio_value_cents))

        return (var_95_cents, var_99_cents)

    def compute_es(
        self,
        portfolio_value_cents: int,
        historical_returns: list[float],
    ) -> tuple[int, int]:
        """Expected Shortfall (CVaR) at 95% and 99% confidence.

        ES = expected loss conditional on the loss exceeding VaR. Computed
        via historical simulation as the mean of returns in the worst
        ``confidence``% tail. Always >= the corresponding VaR.

        Returns ``(es_95_cents, es_99_cents)`` — both positive loss values.

        Wired 2026-05-02 to feed the ES-95 panel in the risk dashboard
        (previously rendered with no data because ``es_95`` wasn't a
        field on the API response).
        """
        if not historical_returns:
            return (0, 0)
        sorted_returns = sorted(historical_returns)
        n = len(sorted_returns)
        # Cut points: include the worst N-th percentile + below.
        # max(1, ...) so we always average over at least one observation.
        cut_5 = max(1, int(n * 0.05))
        cut_1 = max(1, int(n * 0.01))
        tail_5 = sorted_returns[:cut_5]
        tail_1 = sorted_returns[:cut_1]
        mean_5 = sum(tail_5) / len(tail_5)
        mean_1 = sum(tail_1) / len(tail_1)
        es_95_cents = max(0, int(-mean_5 * portfolio_value_cents))
        es_99_cents = max(0, int(-mean_1 * portfolio_value_cents))
        return (es_95_cents, es_99_cents)

    # -- Stress testing -----------------------------------------------------

    def stress_test(
        self,
        positions: list[dict[str, Any]],
        scenarios: list[StressScenario] | None = None,
    ) -> list[ScenarioResult]:
        """Reprice portfolio under stress scenarios.

        Parameters
        ----------
        positions:
            List of position dicts, each with at least:
            - ``value_cents``: current position value
            - ``domain``: domain name (crypto, equities, etc.)
        scenarios:
            Override scenarios; defaults to instance scenarios.

        Returns
        -------
        List of ScenarioResult, sorted worst-first.
        """
        use_scenarios = scenarios if scenarios is not None else self.scenarios
        results: list[ScenarioResult] = []

        total_value = sum(p.get("value_cents", 0) for p in positions)
        if total_value == 0:
            return results

        for scenario in use_scenarios:
            loss_cents = 0
            for pos in positions:
                domain = pos.get("domain", "unknown")
                value = pos.get("value_cents", 0)
                shock = scenario.shocks.get(domain, scenario.shocks.get("_default", 0.0))
                loss_cents += int(value * shock)

            # loss_cents is negative (a loss); we report as positive
            actual_loss = -loss_cents
            loss_pct = actual_loss / total_value if total_value > 0 else 0.0

            results.append(
                ScenarioResult(
                    name=scenario.name,
                    loss_cents=actual_loss,
                    loss_pct=round(loss_pct, 4),
                    reference_date=scenario.reference_date,
                )
            )

        # Sort worst-first
        results.sort(key=lambda r: r.loss_cents, reverse=True)
        return results

    # -- Concentration ------------------------------------------------------

    @staticmethod
    def concentration(positions: list[dict[str, Any]]) -> float:
        """Largest single position as percentage of total portfolio.

        Returns 0.0 if there are no positions.
        """
        if not positions:
            return 0.0
        total = sum(abs(p.get("value_cents", 0)) for p in positions)
        if total == 0:
            return 0.0
        largest = max(abs(p.get("value_cents", 0)) for p in positions)
        result: float = round(largest / total * 100, 2)
        return result

    # -- Domain exposure ----------------------------------------------------

    @staticmethod
    def domain_exposure(positions: list[dict[str, Any]]) -> dict[str, int]:
        """Net exposure in cents per domain."""
        exposure: dict[str, int] = {}
        for pos in positions:
            domain = pos.get("domain", "unknown")
            exposure[domain] = exposure.get(domain, 0) + pos.get("value_cents", 0)
        return exposure

    # -- Historical returns from equity series ------------------------------

    @staticmethod
    def equity_to_returns(equity_series: list[int | float]) -> list[float]:
        """Convert an equity curve (cents) to daily fractional returns."""
        returns: list[float] = []
        for i in range(1, len(equity_series)):
            prev = equity_series[i - 1]
            if prev > 0:
                returns.append((equity_series[i] - prev) / prev)
            else:
                returns.append(0.0)
        return returns

    @staticmethod
    def _dedupe_consecutive(series: list[int | float]) -> list[int | float]:
        """Collapse runs of identical consecutive equity snapshots.

        ``pnl_history`` is written every loop tick rather than on change, so
        equity repeats for long stretches. Left as-is, those repeats flood the
        return distribution with zeros (one repro had ~99% zero returns), which
        collapses the historical-simulation 5th/1st percentile to 0.0 and
        reports a spurious $0.00 VaR for a clearly-at-risk book. Collapsing
        runs recovers a meaningful per-change return distribution.
        """
        out: list[int | float] = []
        for v in series:
            if not out or v != out[-1]:
                out.append(v)
        return out

    # -- Full daily report --------------------------------------------------

    def daily_report(
        self,
        positions: list[dict[str, Any]],
        equity_series: list[int | float] | None = None,
        equity_series_by_strategy: list[list[int | float]] | None = None,
    ) -> RiskReport:
        """Generate a complete daily risk report.

        Parameters
        ----------
        positions:
            List of position dicts with ``value_cents`` and ``domain``.
        equity_series:
            Single historical equity curve (cents) for VaR. If None, VaR=0.
        equity_series_by_strategy:
            Preferred input when the book spans multiple strategies: one
            equity curve per strategy. Returns are computed PER strategy
            (after de-duping oversampled snapshots) and the return arrays are
            POOLED — never the equity curves. Concatenating equity across
            strategies of different scale injects fake ±80% boundary "days"
            that wreck the VaR percentile (2026-05-29 audit). Takes
            precedence over ``equity_series`` when provided.
        """
        total_value = sum(p.get("value_cents", 0) for p in positions)
        now = datetime.now(UTC)

        # Historical returns → VaR
        returns: list[float] = []
        if equity_series_by_strategy:
            for series in equity_series_by_strategy:
                deduped = self._dedupe_consecutive(series)
                if len(deduped) > 1:
                    r = self.equity_to_returns(deduped)
                    # Trim each strategy to its own lookback before pooling.
                    returns.extend(r[-self.lookback_days :])
        elif equity_series and len(equity_series) > 1:
            returns = self.equity_to_returns(equity_series)
            # Trim to lookback
            if len(returns) > self.lookback_days:
                returns = returns[-self.lookback_days :]

        var_95, var_99 = self.compute_var(total_value, returns)
        es_95, es_99 = self.compute_es(total_value, returns)

        # Stress test
        scenario_results = self.stress_test(positions)

        # Worst scenario
        worst = scenario_results[0] if scenario_results else None
        max_stress_loss = worst.loss_cents if worst else 0
        worst_name = worst.name if worst else "none"

        return RiskReport(
            date=now.strftime("%Y-%m-%d"),
            portfolio_value_cents=total_value,
            var_95_cents=var_95,
            var_99_cents=var_99,
            es_95_cents=es_95,
            es_99_cents=es_99,
            max_stress_loss_cents=max_stress_loss,
            worst_scenario=worst_name,
            position_count=len(positions),
            concentration_pct=self.concentration(positions),
            scenarios=scenario_results,
            domain_exposure=self.domain_exposure(positions),
        )

    # -- Serialization ------------------------------------------------------

    def report_to_dict(self, report: RiskReport) -> dict[str, Any]:
        """Convert a RiskReport to a JSON-serializable dict.

        USD-converted fields are emitted alongside cents so dashboards
        (Grafana stat panels via the Infinity datasource) can read USD
        directly. Audit 2026-05-02 J: VaR-95/ES-95 panels were querying
        ``var_95`` / ``es_95`` which never existed; now they use
        ``var_95_usd`` / ``es_95_usd``.
        """
        return {
            "date": report.date,
            "portfolio_value_cents": report.portfolio_value_cents,
            "var_95_cents": report.var_95_cents,
            "var_99_cents": report.var_99_cents,
            "var_95_usd": round(report.var_95_cents / 100.0, 2),
            "var_99_usd": round(report.var_99_cents / 100.0, 2),
            "es_95_cents": report.es_95_cents,
            "es_99_cents": report.es_99_cents,
            "es_95_usd": round(report.es_95_cents / 100.0, 2),
            "es_99_usd": round(report.es_99_cents / 100.0, 2),
            "max_stress_loss_cents": report.max_stress_loss_cents,
            "worst_scenario": report.worst_scenario,
            "position_count": report.position_count,
            "concentration_pct": report.concentration_pct,
            "scenarios": [
                {
                    "name": s.name,
                    "loss_cents": s.loss_cents,
                    "loss_pct": s.loss_pct,
                    "reference_date": s.reference_date,
                }
                for s in report.scenarios
            ],
            "domain_exposure": report.domain_exposure,
        }
