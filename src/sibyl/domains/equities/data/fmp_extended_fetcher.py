"""Fetch remaining FMP Starter-tier endpoints not in base pipeline.

Consolidates: historical market cap, as-reported financials,
stock peers, sector PE ratios, insider trading, financial statement growth.
"""

from __future__ import annotations

import logging
import math
import os
from typing import Any

import httpx

logger = logging.getLogger(__name__)
FMP_BASE = "https://financialmodelingprep.com/stable"
NAN = float("nan")


class FMPExtendedFetcher:
    """Fetch extended FMP data for value investing features."""

    def __init__(
        self,
        api_key: str = "",
        base_url: str = FMP_BASE,
        *,
        timeout: float = 30.0,
        delay: float = 0.20,
    ) -> None:
        self._api_key = api_key or os.environ.get("FMP_API_KEY", "")
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout)
        self._delay = delay
        # `/sectors-pe-ratio` is market-wide (no symbol) — identical for every
        # ticker — so it's fetched once per fetcher lifetime, not per ticker.
        self._sector_pe_cache: list | dict | None = None

    async def close(self) -> None:
        await self._client.aclose()

    async def _get_sector_pe(self) -> list | dict:
        """Return the market-wide sector-PE table, fetched once and memoized.

        Before this, ``fetch()`` called ``/sectors-pe-ratio`` per ticker — on
        the ~439-ticker prod universe that hit one shared, ticker-independent
        endpoint 439× per run (a fifth of FMP-extended's load, redundant). We
        cache the first *successful* (truthy) result so a transient failure on
        an early ticker doesn't poison sector PE for the whole run.
        """
        if self._sector_pe_cache:
            return self._sector_pe_cache
        result = await self._get("/sectors-pe-ratio")
        if result:
            self._sector_pe_cache = result
        return result

    async def _get(self, path: str, **params) -> list | dict:
        import asyncio

        if not self._api_key:
            return []
        params["apikey"] = self._api_key
        try:
            resp = await self._client.get(path, params=params)
            resp.raise_for_status()
            await asyncio.sleep(self._delay)
            body: list[Any] | dict[Any, Any] = resp.json()
            return body
        except Exception as exc:
            logger.debug("FMP %s failed: %s", path, exc)
            await asyncio.sleep(self._delay)
            return []

    async def fetch(self, ticker: str) -> dict:
        """Fetch all extended data for a ticker (4 per-ticker calls + 1 shared,
        memoized sector-PE call amortized across the whole run)."""
        ticker = ticker.upper()

        hist_mcap = await self._get("/historical-market-capitalization", symbol=ticker, limit="252")
        as_reported_income = await self._get(
            "/income-statement-as-reported", symbol=ticker, period="annual", limit="3"
        )
        as_reported_cf = await self._get(
            "/cash-flow-statement-as-reported", symbol=ticker, period="annual", limit="3"
        )
        sector_pe = await self._get_sector_pe()
        insider_trades = await self._get("/insider-trading", symbol=ticker, limit="50")

        return {
            "hist_mcap": hist_mcap if isinstance(hist_mcap, list) else [],
            "as_reported_income": as_reported_income
            if isinstance(as_reported_income, list)
            else [],
            "as_reported_cf": as_reported_cf if isinstance(as_reported_cf, list) else [],
            "sector_pe": sector_pe if isinstance(sector_pe, list) else [],
            "insider_trades": insider_trades if isinstance(insider_trades, list) else [],
        }

    @staticmethod
    def compute_signals(data: dict, ticker_sector: str = "") -> dict[str, float]:
        """Compute ~15 features from extended FMP data."""
        out: dict[str, float] = {}

        # --- Historical market cap ---
        mcap = data.get("hist_mcap", [])
        if mcap and len(mcap) >= 2:
            latest_mcap = _sf(mcap[0].get("marketCap"))
            out["fmp_market_cap"] = latest_mcap

            # Market cap momentum (1yr change)
            if len(mcap) >= 252:
                old_mcap = _sf(mcap[251].get("marketCap"))
                if _v(latest_mcap) and _v(old_mcap) and old_mcap > 0:
                    out["fmp_mcap_momentum_1y"] = (latest_mcap - old_mcap) / old_mcap
                else:
                    out["fmp_mcap_momentum_1y"] = NAN
            else:
                out["fmp_mcap_momentum_1y"] = NAN
        else:
            out["fmp_market_cap"] = NAN
            out["fmp_mcap_momentum_1y"] = NAN

        # --- As-reported income statement (raw GAAP) ---
        as_income = data.get("as_reported_income", [])
        if as_income:
            latest = as_income[0]
            raw_data = latest.get("data", latest)
            if isinstance(raw_data, dict):
                # Accrual quality: difference between GAAP and adjusted earnings
                net_income = _sf(raw_data.get("netincomeloss", raw_data.get("netIncome")))
                operating_cf = _sf(
                    raw_data.get("operatingcashflow", raw_data.get("netCashFromOperating"))
                )
                if _v(net_income) and _v(operating_cf) and abs(net_income) > 0:
                    # Accrual ratio: (NI - OCF) / |NI| — lower = higher quality
                    out["fmp_accrual_ratio"] = (net_income - operating_cf) / abs(net_income)
                else:
                    out["fmp_accrual_ratio"] = NAN

                # Revenue recognition quality
                revenue = _sf(
                    raw_data.get(
                        "revenues",
                        raw_data.get(
                            "revenuefromcontractwithcustomerexcludingassessedtax",
                            raw_data.get("revenue"),
                        ),
                    )
                )
                receivables = _sf(
                    raw_data.get("accountsreceivablenetcurrent", raw_data.get("receivables"))
                )
                if _v(revenue) and _v(receivables) and revenue > 0:
                    out["fmp_receivables_to_revenue"] = receivables / revenue
                else:
                    out["fmp_receivables_to_revenue"] = NAN
            else:
                out["fmp_accrual_ratio"] = NAN
                out["fmp_receivables_to_revenue"] = NAN
        else:
            out["fmp_accrual_ratio"] = NAN
            out["fmp_receivables_to_revenue"] = NAN

        # --- As-reported cash flow ---
        as_cf = data.get("as_reported_cf", [])
        if as_cf:
            latest = as_cf[0]
            raw_data = latest.get("data", latest)
            if isinstance(raw_data, dict):
                capex = _sf(
                    raw_data.get(
                        "capitalexpenditures",
                        raw_data.get("paymentstoacquirepropertyplantandequipment"),
                    )
                )
                deprec = _sf(
                    raw_data.get(
                        "depreciationamortizationandaccretion",
                        raw_data.get("depreciationAndAmortization"),
                    )
                )
                if _v(capex) and _v(deprec) and deprec > 0:
                    out["fmp_capex_to_depreciation"] = abs(capex) / deprec
                else:
                    out["fmp_capex_to_depreciation"] = NAN
            else:
                out["fmp_capex_to_depreciation"] = NAN
        else:
            out["fmp_capex_to_depreciation"] = NAN

        # --- Sector PE ratio ---
        sector_pe = data.get("sector_pe", [])
        if sector_pe and ticker_sector:
            for s in sector_pe:
                if s.get("sector", "").lower() == ticker_sector.lower():
                    out["fmp_sector_pe"] = _sf(s.get("pe"))
                    break
            else:
                out["fmp_sector_pe"] = NAN
        else:
            out["fmp_sector_pe"] = NAN

        # --- FMP insider trading ---
        insider = data.get("insider_trades", [])
        if insider:
            buys = sum(
                1 for r in insider if r.get("transactionType") in ("P", "Purchase", "P-Purchase")
            )
            sells = sum(1 for r in insider if r.get("transactionType") in ("S", "Sale", "S-Sale"))
            total = buys + sells
            out["fmp_insider_buy_ratio"] = buys / total if total > 0 else NAN
            out["fmp_insider_net_value"] = sum(
                _sf(r.get("securitiesTransacted", 0))
                * _sf(r.get("price", 0))
                * (1 if r.get("transactionType") in ("P", "Purchase", "P-Purchase") else -1)
                for r in insider
            )
            out["fmp_insider_count"] = float(total)
        else:
            out["fmp_insider_buy_ratio"] = NAN
            out["fmp_insider_net_value"] = NAN
            out["fmp_insider_count"] = NAN

        return out


def _sf(val) -> float:
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN


def _v(val: float) -> bool:
    return not math.isnan(val)
