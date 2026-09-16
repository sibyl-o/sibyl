"""Threshold monotonicity arbitrage scanner for weather markets.

Kalshi weather markets offer multiple thresholds per city/date:
    P(high>30)=60c, P(high>35)=50c, P(high>40)=35c, etc.

Monotonicity constraint: P(temp > X) >= P(temp > X+5) for all X.
If market prices violate this, it's a risk-free mispricing.

Usage:
    scanner = ThresholdArbScanner()
    arbs = scanner.scan(scan_results)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sibyl.domains.weather.market_scanner import WeatherScanResult

logger = logging.getLogger(__name__)


@dataclass
class ThresholdArbOpportunity:
    """A detected monotonicity violation between two contracts."""

    city: str
    target_date: str
    contract_type: str

    # The mispriced pair
    low_threshold: int | float  # Lower threshold (should be more expensive)
    high_threshold: int | float  # Higher threshold (should be cheaper)
    low_threshold_price: int  # Market price for lower threshold (cents)
    high_threshold_price: int  # Market price for higher threshold (cents)

    # Arb details
    edge_cents: int  # Price violation in cents
    low_ticker: str = ""
    high_ticker: str = ""


class ThresholdArbScanner:
    """Scan weather markets for monotonicity violations.

    For daily_high contracts: P(temp > X) must decrease as X increases.
    For daily_low contracts: P(temp < X) must increase as X increases.

    A violation means the market is mispriced — buy the underpriced side,
    sell the overpriced side.
    """

    def __init__(self, *, min_edge_cents: int = 2) -> None:
        """Args:
        min_edge_cents: Minimum violation size to report (filters noise).
        """
        self._min_edge = min_edge_cents

    def scan(
        self,
        results: list[WeatherScanResult],
    ) -> list[ThresholdArbOpportunity]:
        """Scan a list of weather markets for monotonicity violations.

        Groups results by (city, target_date, contract_type) and checks
        each group for threshold ordering violations.

        Args:
            results: WeatherScanResult objects from market scanner.

        Returns:
            List of ThresholdArbOpportunity for each violation found.
        """
        # Group by (city, date, type)
        groups: dict[tuple[str, str, str], list[WeatherScanResult]] = {}
        for r in results:
            if r.yes_bid is None or r.yes_ask is None:
                continue
            from sibyl.domains.weather.contract_geometry import get_target, requires_verified_target

            if requires_verified_target(r.ticker):
                target = get_target(r.ticker)
                # Adjacent interval masses have no monotonic ordering. Only
                # nested tails with the SAME comparator can be compared here.
                if target is None or target.strike_type == "between":
                    continue
                lo, hi = target.cutpoints
                threshold = lo if target.strike_type == "greater" else hi
                assert threshold is not None
                ctype = "daily_high" if target.strike_type == "greater" else "daily_low"
                key = (r.city, r.target_date, f"{r.contract_type}:{target.strike_type}")
                groups.setdefault(key, []).append(
                    replace(r, threshold=threshold, contract_type=ctype)
                )
            else:
                key = (r.city, r.target_date, r.contract_type)
                groups.setdefault(key, []).append(r)

        opportunities: list[ThresholdArbOpportunity] = []

        for (city, date, ctype), group in groups.items():
            if len(group) < 2:
                continue

            ctype = group[0].contract_type
            # Sort by threshold ascending
            sorted_group = sorted(group, key=lambda x: x.threshold)

            if ctype in ("daily_high",):
                # P(high > X) should decrease as X increases
                # Use midpoint of bid/ask as "price"
                for i in range(len(sorted_group) - 1):
                    lower = sorted_group[i]
                    higher = sorted_group[i + 1]

                    p_lower = self._midprice(lower)
                    p_higher = self._midprice(higher)

                    if p_lower is None or p_higher is None:
                        continue

                    # Violation: higher threshold priced higher than lower
                    if p_higher > p_lower:
                        edge = p_higher - p_lower
                        if edge >= self._min_edge:
                            opportunities.append(
                                ThresholdArbOpportunity(
                                    city=city,
                                    target_date=date,
                                    contract_type=ctype,
                                    low_threshold=lower.threshold,
                                    high_threshold=higher.threshold,
                                    low_threshold_price=p_lower,
                                    high_threshold_price=p_higher,
                                    edge_cents=edge,
                                    low_ticker=lower.ticker,
                                    high_ticker=higher.ticker,
                                )
                            )

            elif ctype in ("daily_low",):
                # P(low < X) should increase as X increases
                for i in range(len(sorted_group) - 1):
                    lower = sorted_group[i]
                    higher = sorted_group[i + 1]

                    p_lower = self._midprice(lower)
                    p_higher = self._midprice(higher)

                    if p_lower is None or p_higher is None:
                        continue

                    # Violation: lower threshold priced higher
                    if p_lower > p_higher:
                        edge = p_lower - p_higher
                        if edge >= self._min_edge:
                            opportunities.append(
                                ThresholdArbOpportunity(
                                    city=city,
                                    target_date=date,
                                    contract_type=ctype,
                                    low_threshold=lower.threshold,
                                    high_threshold=higher.threshold,
                                    low_threshold_price=p_lower,
                                    high_threshold_price=p_higher,
                                    edge_cents=edge,
                                    low_ticker=lower.ticker,
                                    high_ticker=higher.ticker,
                                )
                            )

            elif ctype in ("snowfall", "precipitation", "wind_speed"):
                # P(precip > X) should decrease as X increases
                for i in range(len(sorted_group) - 1):
                    lower = sorted_group[i]
                    higher = sorted_group[i + 1]

                    p_lower = self._midprice(lower)
                    p_higher = self._midprice(higher)

                    if p_lower is None or p_higher is None:
                        continue

                    if p_higher > p_lower:
                        edge = p_higher - p_lower
                        if edge >= self._min_edge:
                            opportunities.append(
                                ThresholdArbOpportunity(
                                    city=city,
                                    target_date=date,
                                    contract_type=ctype,
                                    low_threshold=lower.threshold,
                                    high_threshold=higher.threshold,
                                    low_threshold_price=p_lower,
                                    high_threshold_price=p_higher,
                                    edge_cents=edge,
                                    low_ticker=lower.ticker,
                                    high_ticker=higher.ticker,
                                )
                            )

        if opportunities:
            logger.info(
                "Found %d threshold monotonicity violations across %d groups",
                len(opportunities),
                len(groups),
            )
        return opportunities

    @staticmethod
    def _midprice(result: WeatherScanResult) -> int | None:
        """Midpoint of bid/ask in cents."""
        if result.yes_bid is not None and result.yes_ask is not None:
            return (result.yes_bid + result.yes_ask) // 2
        return result.yes_bid or result.yes_ask
