"""Fetch analyst earnings estimates from FMP API.

Requires ``FMP_API_KEY`` env var (Premium tier).

Usage:
    fetcher = EstimatesFetcher()
    estimates = await fetcher.fetch_estimates("AAPL")
    signals = EstimatesFetcher.compute_estimates_signals(estimates)
"""

from __future__ import annotations

import logging
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"


class EstimatesFetcher:
    """Fetch analyst earnings estimates from FMP."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = FMP_BASE,
        *,
        timeout: float = 30.0,
    ) -> None:
        self._api_key = api_key or os.environ.get("FMP_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    def _require_key(self) -> str:
        if not self._api_key:
            raise ValueError(
                "FMP_API_KEY is required. Get a key at https://financialmodelingprep.com"
            )
        return self._api_key

    async def fetch_estimates(
        self,
        ticker: str,
        limit: int = 8,
    ) -> list[dict]:
        """Fetch analyst estimates from /analyst-estimates.

        Uses annual period (quarterly requires higher FMP tier).

        Args:
            ticker: Stock ticker symbol.
            limit: Number of periods to fetch.

        Returns:
            List of dicts with keys: date, estimated_eps_avg,
            estimated_revenue_avg, number_of_analysts,
            estimated_eps_low, estimated_eps_high,
            estimated_revenue_low, estimated_revenue_high.
            Most recent first.
        """
        key = self._require_key()
        ticker = ticker.upper()

        try:
            resp = await self._client.get(
                "/analyst-estimates",
                params={
                    "symbol": ticker,
                    "period": "annual",
                    "limit": str(limit),
                    "apikey": key,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP analyst estimates fetch failed for %s: %s", ticker, exc)
            return []

        if not isinstance(data, list):
            return []

        results = []
        for entry in data:
            # FMP /stable/ API uses short field names (epsAvg, epsHigh, etc.)
            # Older /api/v3/ used long names (estimatedEpsAvg, etc.)
            # Support both for compatibility.
            results.append(
                {
                    "date": entry.get("date", ""),
                    "estimated_eps_avg": entry.get("epsAvg", entry.get("estimatedEpsAvg")),
                    "estimated_revenue_avg": entry.get(
                        "revenueAvg", entry.get("estimatedRevenueAvg")
                    ),
                    "number_of_analysts": entry.get(
                        "numAnalystsEps", entry.get("numberAnalystEstimatedEps")
                    ),
                    "estimated_eps_low": entry.get("epsLow", entry.get("estimatedEpsLow")),
                    "estimated_eps_high": entry.get("epsHigh", entry.get("estimatedEpsHigh")),
                    "estimated_revenue_low": entry.get(
                        "revenueLow", entry.get("estimatedRevenueLow")
                    ),
                    "estimated_revenue_high": entry.get(
                        "revenueHigh", entry.get("estimatedRevenueHigh")
                    ),
                }
            )

        logger.info("Fetched %d analyst estimate records for %s", len(results), ticker)
        return results

    @staticmethod
    def compute_estimates_signals(estimates: list[dict]) -> dict:
        """Compute feature-ready estimates signals.

        Uses multi-period consensus analysis to approximate Mill Street
        revision breadth.  FMP provides consensus EPS for multiple forward
        periods (FY+1 .. FY+N).  Comparing adjacent periods reveals how
        the growth curve is shifting:

        * **revision_breadth**: fraction of adjacent-period pairs where
          growth expectations are rising.  Range [-1, +1].  Approximates
          (analysts_raising - analysts_lowering) / total_analysts.
        * **revision_magnitude**: RMS of per-period EPS growth rates,
          capturing the *intensity* of revisions.
        * **dispersion_change**: (latest dispersion - previous dispersion),
          negative = analysts converging (strong signal confirmation).

        Args:
            estimates: List of estimate dicts from fetch_estimates(),
                most recent period first.

        Returns:
            Dict with 8 signal keys (see code).
        """
        import math

        NAN = float("nan")
        defaults = {
            "eps_revision_pct": NAN,
            "revenue_revision_pct": NAN,
            "analyst_count": 0,
            "estimate_dispersion": NAN,
            "revision_breadth": 0,
            "revision_magnitude": NAN,
            "dispersion_change": NAN,
            "eps_revision_trend": NAN,
        }

        if not estimates:
            return defaults

        if len(estimates) < 2:
            defaults["analyst_count"] = estimates[0].get("number_of_analysts", 0) or 0
            return defaults

        latest = estimates[0]
        previous = estimates[1]

        # --- EPS revision (FY+1 vs FY+2 consensus change) ---
        eps_latest = latest.get("estimated_eps_avg")
        eps_prev = previous.get("estimated_eps_avg")

        eps_revision_pct = NAN
        if eps_latest is not None and eps_prev is not None:
            try:
                if eps_prev != 0:
                    eps_revision_pct = (eps_latest - eps_prev) / abs(eps_prev) * 100
            except (TypeError, ZeroDivisionError):
                pass

        # --- Revenue revision ---
        rev_latest = latest.get("estimated_revenue_avg")
        rev_prev = previous.get("estimated_revenue_avg")

        revenue_revision_pct = NAN
        if rev_latest is not None and rev_prev is not None:
            try:
                if rev_prev != 0:
                    revenue_revision_pct = (rev_latest - rev_prev) / abs(rev_prev) * 100
            except (TypeError, ZeroDivisionError):
                pass

        # --- Analyst count ---
        analyst_count = latest.get("number_of_analysts", 0) or 0

        # --- Estimate dispersion: (high - low) / abs(avg) ---
        def _dispersion(entry: dict) -> float:
            hi, lo, avg = (
                entry.get("estimated_eps_high"),
                entry.get("estimated_eps_low"),
                entry.get("estimated_eps_avg"),
            )
            if hi is not None and lo is not None and avg is not None:
                try:
                    if avg != 0:
                        return (hi - lo) / abs(avg)  # type: ignore[no-any-return]
                except (TypeError, ZeroDivisionError):
                    pass
            return NAN

        estimate_dispersion = _dispersion(latest)

        # --- Dispersion change (convergence signal) ---
        prev_dispersion = _dispersion(previous)
        dispersion_change = NAN
        if not math.isnan(estimate_dispersion) and not math.isnan(prev_dispersion):
            dispersion_change = estimate_dispersion - prev_dispersion

        # --- Multi-period revision breadth (Mill Street approximation) ---
        # Compare adjacent forward periods: if growth expectation between
        # FY+k and FY+k+1 is rising, that's a "raising" signal.
        # breadth = (periods_rising - periods_falling) / total_pairs
        n_up = 0
        n_down = 0
        growth_rates: list[float] = []

        for i in range(len(estimates) - 1):
            curr_eps = estimates[i].get("estimated_eps_avg")
            next_eps = estimates[i + 1].get("estimated_eps_avg")
            if curr_eps is None or next_eps is None:
                continue
            try:
                if next_eps != 0:
                    growth = (curr_eps - next_eps) / abs(next_eps)
                    growth_rates.append(growth)
                    # Threshold: >1% change counts as directional
                    if growth > 0.01:
                        n_up += 1
                    elif growth < -0.01:
                        n_down += 1
            except (TypeError, ZeroDivisionError):
                continue

        total_pairs = n_up + n_down
        if total_pairs > 0:
            revision_breadth = (n_up - n_down) / total_pairs
        else:
            revision_breadth = NAN

        # --- Revision magnitude: RMS of growth rates ---
        if growth_rates:
            revision_magnitude = (
                math.sqrt(sum(g * g for g in growth_rates) / len(growth_rates)) * 100
            )
        else:
            revision_magnitude = NAN

        # --- EPS revision trend: slope of growth rates across periods ---
        # Positive = acceleration (later periods revised up more)
        if len(growth_rates) >= 3:
            # Simple slope: compare first half avg to second half avg
            mid = len(growth_rates) // 2
            first_half = sum(growth_rates[:mid]) / mid
            second_half = sum(growth_rates[mid:]) / (len(growth_rates) - mid)
            eps_revision_trend = second_half - first_half
        elif len(growth_rates) == 2:
            eps_revision_trend = growth_rates[1] - growth_rates[0]
        else:
            eps_revision_trend = NAN

        return {
            "eps_revision_pct": eps_revision_pct,
            "revenue_revision_pct": revenue_revision_pct,
            "analyst_count": analyst_count,
            "estimate_dispersion": estimate_dispersion,
            "revision_breadth": revision_breadth,
            "revision_magnitude": revision_magnitude,
            "dispersion_change": dispersion_change,
            "eps_revision_trend": eps_revision_trend,
        }
