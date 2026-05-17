"""Fetch cash flow statement data from FMP API.

Cash flow quality >> earnings quality for equity selection.  FCF
conversion, operating CF margin, capex intensity, and working capital
changes are the highest-signal fundamental features for value investing.

Endpoint: GET /cash-flow-statement?symbol={ticker}&period=annual&limit=5

Why `period=annual` (durable answer — fix `8ab57970`, audit item Phase B
#12, closed 2026-05-17): FMP's `/stable/` route gates `period=quarter` to
the Premium tier on cashflow + ratios + key-metrics endpoints. The
2026-05-10 v9 retrain regressed (IR -30%, hit -21pp, 370 features pruned
to 0) because every quarterly fundamentals call returned 403 → silently
filled NaN → Boruta pruned the entire fundamentals block. Switching to
annual restored coverage; the fmpfix retrain (`equities_v9_20260510_fmpfix`)
came back at rank_ic 0.207 / IR 1.44 / hit 98.65% — the canonical numbers
that v9 should hit. Annual is the durable answer: free-tier-stable, AND
year-over-year is the correct cadence for value-investing factors (an
extra month of quarterly noise doesn't move 252d-horizon ranks).

Usage:
    fetcher = CashFlowFetcher()
    stmts = await fetcher.fetch("AAPL")
    signals = CashFlowFetcher.compute_signals(stmts)
"""

from __future__ import annotations

import logging
import math
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"

NAN = float("nan")


class CashFlowFetcher:
    """Fetch cash flow statements from FMP."""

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
        await self._client.aclose()

    async def fetch(self, ticker: str, limit: int = 5) -> list[dict]:
        """Fetch annual cash flow statements.

        Returns list of normalized dicts, most recent first.
        """
        if not self._api_key:
            logger.warning("FMP_API_KEY not set; skipping cash flow fetch")
            return []

        ticker = ticker.upper()
        try:
            resp = await self._client.get(
                "/cash-flow-statement",
                params={
                    "symbol": ticker,
                    "period": "annual",
                    "limit": str(limit),
                    "apikey": self._api_key,
                },
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("FMP cash flow fetch failed for %s: %s", ticker, exc)
            return []

        if not isinstance(data, list):
            return []

        results = []
        for entry in data:
            # FMP /stable/ uses both camelCase field names
            results.append(
                {
                    "date": entry.get("date", ""),
                    "operating_cash_flow": _safe_float(
                        entry.get(
                            "operatingCashFlow", entry.get("netCashProvidedByOperatingActivities")
                        )
                    ),
                    "capital_expenditure": _safe_float(
                        entry.get(
                            "capitalExpenditure",
                            entry.get("investmentsInPropertyPlantAndEquipment"),
                        )
                    ),
                    "free_cash_flow": _safe_float(entry.get("freeCashFlow")),
                    "net_income": _safe_float(entry.get("netIncome")),
                    "depreciation": _safe_float(entry.get("depreciationAndAmortization")),
                    "stock_compensation": _safe_float(entry.get("stockBasedCompensation")),
                    "change_working_capital": _safe_float(entry.get("changeInWorkingCapital")),
                    "dividends_paid": _safe_float(
                        entry.get("commonDividendsPaid", entry.get("netDividendsPaid"))
                    ),
                    "share_repurchase": _safe_float(entry.get("commonStockRepurchased")),
                    "debt_repayment": _safe_float(
                        entry.get("netDebtIssuance", entry.get("debtRepayment"))
                    ),
                }
            )

        logger.info("Fetched %d cash flow records for %s", len(results), ticker)
        return results

    @staticmethod
    def compute_signals(
        statements: list[dict],
        revenue: float | None = None,
    ) -> dict[str, float]:
        """Compute feature-ready cash flow signals.

        Features (8):
            fcf_conversion:      FCF / Net Income — how much earnings
                convert to real cash.  >1.0 = high quality.
            operating_cf_margin:  Operating CF / Revenue — cash generation
                efficiency.  Requires revenue from income statement.
            capex_intensity:      |CapEx| / Operating CF — how much cash
                goes to maintenance/growth.
            working_capital_drag: WC change / OCF — negative = cash
                release (good).
            sbc_to_fcf:           Stock comp / FCF — dilution intensity.
            shareholder_yield:    (Dividends + Buybacks) / Operating CF.
            fcf_growth_1y:        YoY FCF growth rate.
            capex_trend:          Change in capex intensity YoY — rising
                capex can signal investment phase.

        Args:
            statements: Cash flow records from :meth:`fetch`.
            revenue: Optional annual revenue from income statement for
                margin computation.
        """
        defaults = {
            "fcf_conversion": NAN,
            "operating_cf_margin": NAN,
            "capex_intensity": NAN,
            "working_capital_drag": NAN,
            "sbc_to_fcf": NAN,
            "shareholder_yield": NAN,
            "fcf_growth_1y": NAN,
            "capex_trend": NAN,
        }

        if not statements:
            return defaults

        latest = statements[0]
        out = dict(defaults)

        ocf = latest.get("operating_cash_flow", NAN)
        ni = latest.get("net_income", NAN)
        fcf = latest.get("free_cash_flow", NAN)
        capex = latest.get("capital_expenditure", NAN)
        wc = latest.get("change_working_capital", NAN)
        sbc = latest.get("stock_compensation", NAN)
        divs = latest.get("dividends_paid", NAN)
        buybacks = latest.get("share_repurchase", NAN)

        # FCF conversion: FCF / Net Income
        if _valid(ni) and ni != 0 and _valid(fcf):
            out["fcf_conversion"] = fcf / abs(ni)

        # Operating CF margin: OCF / Revenue (revenue from income stmt)
        rev = _safe_float(revenue) if revenue is not None else NAN
        if _valid(rev) and rev != 0 and _valid(ocf):
            out["operating_cf_margin"] = ocf / rev

        # Capex intensity: |CapEx| / OCF
        if _valid(ocf) and ocf != 0 and _valid(capex):
            out["capex_intensity"] = abs(capex) / abs(ocf)

        # Working capital drag: WC change / OCF
        if _valid(ocf) and ocf != 0 and _valid(wc):
            out["working_capital_drag"] = wc / abs(ocf)

        # SBC to FCF ratio
        if _valid(fcf) and fcf != 0 and _valid(sbc):
            out["sbc_to_fcf"] = sbc / abs(fcf)

        # Shareholder yield: (dividends + buybacks) / OCF
        if _valid(ocf) and ocf != 0:
            total_return = 0.0
            if _valid(divs):
                total_return += abs(divs)
            if _valid(buybacks):
                total_return += abs(buybacks)
            out["shareholder_yield"] = total_return / abs(ocf)

        # YoY FCF growth
        if len(statements) >= 2 and _valid(fcf):
            prev_fcf = statements[1].get("free_cash_flow", NAN)
            if _valid(prev_fcf) and prev_fcf != 0:
                out["fcf_growth_1y"] = (fcf - prev_fcf) / abs(prev_fcf)

        # Capex trend: change in capex intensity YoY
        if len(statements) >= 2:
            prev_ocf = statements[1].get("operating_cash_flow", NAN)
            prev_capex = statements[1].get("capital_expenditure", NAN)
            if _valid(ocf) and ocf != 0 and _valid(capex):
                curr_intensity = abs(capex) / abs(ocf)
                if _valid(prev_ocf) and prev_ocf != 0 and _valid(prev_capex):
                    prev_intensity = abs(prev_capex) / abs(prev_ocf)
                    out["capex_trend"] = curr_intensity - prev_intensity

        return out


def _safe_float(val) -> float:
    """Convert to float, returning NaN on failure."""
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN


def _valid(val: float) -> bool:
    """Check if value is a valid, non-NaN float."""
    return not math.isnan(val)
