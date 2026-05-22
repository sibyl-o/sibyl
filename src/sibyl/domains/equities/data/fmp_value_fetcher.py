"""Fetch value investing data from FMP endpoints not in the base pipeline.

Consolidates: DCF, enterprise values, dividends, as-reported financials,
TTM ratios/metrics, owner earnings, and ratings snapshot into one fetcher
with a single signal computation method.

Usage:
    fetcher = FMPValueFetcher()
    data = await fetcher.fetch("AAPL")
    signals = FMPValueFetcher.compute_signals(data)
"""

from __future__ import annotations

import logging
import math
import os

import httpx

logger = logging.getLogger(__name__)

FMP_BASE = "https://financialmodelingprep.com/stable"
NAN = float("nan")


class FMPValueFetcher:
    """Fetch value investing fundamentals from FMP."""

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

    async def close(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, **params) -> list | dict:
        """Rate-limited FMP GET."""
        import asyncio

        if not self._api_key:
            return []
        params["apikey"] = self._api_key
        try:
            resp = await self._client.get(path, params=params)
            resp.raise_for_status()
            await asyncio.sleep(self._delay)
            return resp.json()  # type: ignore[no-any-return]
        except Exception as exc:
            logger.debug("FMP %s failed: %s", path, exc)
            await asyncio.sleep(self._delay)
            return []

    async def fetch_historical_annual(self, ticker: str, limit: int = 10) -> list[dict]:
        """Fetch up to ``limit`` annual periods of ratios + key-metrics.

        Returns a list of dicts, one per fiscal year, sorted oldest →
        newest. Each dict has shape::

            {"date": "2025-09-27", "fmp_roe_ttm": ..., "fmp_fcf_yield_ttm": ..., ...}

        The TTM-suffixed column names match _FMP_VALUE_KEYS in
        extractor.py:443 so the trainer's PIT walker consumes
        historical annuals identically to a fresh snapshot. The values
        are technically annual-period not TTM, but for PIT-correct
        training that's the right shape — historical fiscal-year-end
        closes are exactly the dates a multi-year model needs.

        Motivated by the 2026-05-21 retrain where #326's correct wire-up
        still showed 100% NaN because the existing fmp_value parquet
        only had 40 days of forward-looking snapshots; the PIT walker
        correctly refused to leak those into training dates from 2020-25.
        """
        ticker = ticker.upper()
        ratios = await self._get("/ratios", symbol=ticker, period="annual", limit=str(limit))
        metrics = await self._get("/key-metrics", symbol=ticker, period="annual", limit=str(limit))

        by_date: dict[str, dict] = {}
        if isinstance(ratios, list):
            for r in ratios:
                d = r.get("date", "")
                if not d:
                    continue
                row = by_date.setdefault(d, {"date": d})
                row["fmp_gross_margin_ttm"] = _sf(r.get("grossProfitMargin"))
                row["fmp_net_margin_ttm"] = _sf(r.get("netProfitMargin"))

        if isinstance(metrics, list):
            for k in metrics:
                d = k.get("date", "")
                if not d:
                    continue
                row = by_date.setdefault(d, {"date": d})
                # key-metrics holds the post-#304 ROE/ROA/FCF-yield fields
                # (the migration that started this whole chain).
                row["fmp_roe_ttm"] = _sf(k.get("returnOnEquity"))
                row["fmp_roa_ttm"] = _sf(k.get("returnOnAssets"))
                row["fmp_fcf_yield_ttm"] = _sf(k.get("freeCashFlowYield"))
                row["fmp_ev_to_ebitda_ttm"] = _sf(k.get("evToEBITDA"))
                row["fmp_net_debt_to_ebitda_ttm"] = _sf(k.get("netDebtToEBITDA"))

        return sorted(by_date.values(), key=lambda r: r["date"])

    async def fetch(self, ticker: str) -> dict:
        """Fetch all value data for a ticker (6 API calls).

        Returns dict with keys: dcf, enterprise_values, dividends,
        ratios_ttm, owner_earnings, ratings.
        """
        ticker = ticker.upper()

        dcf = await self._get("/discounted-cash-flow", symbol=ticker)
        ev = await self._get("/enterprise-values", symbol=ticker, period="annual", limit="5")
        divs = await self._get("/dividends", symbol=ticker)
        ratios = await self._get("/ratios-ttm", symbol=ticker)
        metrics = await self._get("/key-metrics-ttm", symbol=ticker)
        owner = await self._get("/owner-earnings", symbol=ticker, period="annual", limit="3")
        ratings = await self._get("/ratings-snapshot", symbol=ticker)

        return {
            "dcf": dcf[0]
            if isinstance(dcf, list) and dcf
            else dcf
            if isinstance(dcf, dict)
            else {},
            "enterprise_values": ev if isinstance(ev, list) else [],
            "dividends": divs if isinstance(divs, list) else [],
            "ratios_ttm": ratios[0] if isinstance(ratios, list) and ratios else {},
            "metrics_ttm": metrics[0] if isinstance(metrics, list) and metrics else {},
            "owner_earnings": owner if isinstance(owner, list) else [],
            "ratings": ratings[0] if isinstance(ratings, list) and ratings else {},
        }

    @staticmethod
    def compute_signals(data: dict) -> dict[str, float]:
        """Compute ~25 value investing features.

        Features from DCF (3):
            fmp_dcf_value, fmp_dcf_upside, fmp_dcf_margin_of_safety
        Features from Enterprise Value (3):
            fmp_ev_current, fmp_ev_change_1y, fmp_ev_to_mcap
        Features from Dividends (4):
            fmp_div_yield, fmp_div_growth_3y, fmp_div_payout_consistency, fmp_div_years
        Features from TTM Ratios (5):
            fmp_gross_margin_ttm, fmp_net_margin_ttm, fmp_roe_ttm, fmp_roa_ttm, fmp_fcf_yield_ttm
        Features from Owner Earnings (2):
            fmp_owner_earnings, fmp_maintenance_capex_ratio
        Features from Ratings (6):
            fmp_overall_score, fmp_dcf_score, fmp_roe_score, fmp_roa_score,
            fmp_de_score, fmp_pe_score
        """
        out: dict[str, float] = {}

        # --- DCF ---
        dcf = data.get("dcf", {})
        if dcf:
            dcf_val = _sf(dcf.get("dcf"))
            price = _sf(dcf.get("Stock Price", dcf.get("stockPrice")))
            out["fmp_dcf_value"] = dcf_val
            if _v(dcf_val) and _v(price) and price > 0:
                out["fmp_dcf_upside"] = (dcf_val - price) / price
                out["fmp_dcf_margin_of_safety"] = (
                    max(0.0, (dcf_val - price) / dcf_val) if dcf_val > 0 else NAN
                )
            else:
                out["fmp_dcf_upside"] = NAN
                out["fmp_dcf_margin_of_safety"] = NAN
        else:
            out.update(
                {"fmp_dcf_value": NAN, "fmp_dcf_upside": NAN, "fmp_dcf_margin_of_safety": NAN}
            )

        # --- Enterprise Value ---
        evs = data.get("enterprise_values", [])
        if evs:
            latest_ev = _sf(evs[0].get("enterpriseValue"))
            latest_mcap = _sf(evs[0].get("marketCapitalization"))
            out["fmp_ev_current"] = latest_ev
            out["fmp_ev_to_mcap"] = (
                latest_ev / latest_mcap
                if _v(latest_ev) and _v(latest_mcap) and latest_mcap > 0
                else NAN
            )
            if len(evs) >= 2:
                prev_ev = _sf(evs[1].get("enterpriseValue"))
                out["fmp_ev_change_1y"] = (
                    (latest_ev - prev_ev) / abs(prev_ev)
                    if _v(latest_ev) and _v(prev_ev) and prev_ev != 0
                    else NAN
                )
            else:
                out["fmp_ev_change_1y"] = NAN
        else:
            out.update({"fmp_ev_current": NAN, "fmp_ev_to_mcap": NAN, "fmp_ev_change_1y": NAN})

        # --- Dividends ---
        divs = data.get("dividends", [])
        if divs:
            latest_yield = _sf(divs[0].get("yield"))
            out["fmp_div_yield"] = latest_yield

            # Dividend growth: avg annual growth over 3 years
            annual_divs: dict[str, float] = {}
            for d in divs:
                year = d.get("date", "")[:4]
                amt = _sf(d.get("adjDividend", d.get("dividend")))
                if year and _v(amt):
                    annual_divs[year] = annual_divs.get(year, 0.0) + amt

            years_sorted = sorted(annual_divs.keys(), reverse=True)
            out["fmp_div_years"] = float(len(years_sorted))

            if len(years_sorted) >= 4:
                recent = annual_divs[years_sorted[0]]
                old = annual_divs[years_sorted[3]]
                out["fmp_div_growth_3y"] = (recent - old) / abs(old) if old != 0 else NAN
            else:
                out["fmp_div_growth_3y"] = NAN

            # Consistency: fraction of years with non-zero dividends (last 10yr)
            if len(years_sorted) >= 2:
                check_years = years_sorted[:10]
                nonzero = sum(1 for y in check_years if annual_divs[y] > 0)
                out["fmp_div_payout_consistency"] = nonzero / len(check_years)
            else:
                out["fmp_div_payout_consistency"] = NAN
        else:
            out.update(
                {
                    "fmp_div_yield": NAN,
                    "fmp_div_growth_3y": NAN,
                    "fmp_div_payout_consistency": NAN,
                    "fmp_div_years": NAN,
                }
            )

        # --- TTM Ratios + Metrics ---
        # 2026-05-21 gmk-deploy discovery: FMP relocated three value
        # ratios from /stable/ratios-ttm to /stable/key-metrics-ttm. The
        # old endpoint still returns the others (margins, etc.) but the
        # affected three (ROE, ROA, FCF yield) return None there. Read
        # ratios from ratios_ttm first, fall back to metrics_ttm when
        # the primary field is missing.
        #
        # Pre-fix impact: fmp_roe_ttm + fmp_roa_ttm were silently NaN,
        # and fmp_fcf_yield_ttm was reading the per-share dollar amount
        # via the secondary fallback (300x scale error vs the true
        # yield). All equities models trained since the FMP migration
        # have been using these wrong/missing values; v7+/v8c will need
        # retraining after this lands.
        ratios = data.get("ratios_ttm", {})
        metrics = data.get("metrics_ttm", {})
        out["fmp_gross_margin_ttm"] = _sf(ratios.get("grossProfitMarginTTM"))
        out["fmp_net_margin_ttm"] = _sf(ratios.get("netProfitMarginTTM"))
        out["fmp_roe_ttm"] = _sf(
            ratios.get("returnOnEquityTTM") or metrics.get("returnOnEquityTTM")
        )
        out["fmp_roa_ttm"] = _sf(
            ratios.get("returnOnAssetsTTM") or metrics.get("returnOnAssetsTTM")
        )
        # FCF yield: prefer metrics_ttm (post-migration home).
        # /ratios-ttm's `freeCashFlowPerShareTTM` is a *per-share dollar*
        # value — NOT a yield. Never fall back to it.
        out["fmp_fcf_yield_ttm"] = _sf(
            metrics.get("freeCashFlowYieldTTM") or ratios.get("freeCashFlowYieldTTM")
        )

        # --- TTM Metrics ---
        out["fmp_ev_to_ebitda_ttm"] = _sf(metrics.get("evToEBITDATTM"))
        out["fmp_net_debt_to_ebitda_ttm"] = _sf(metrics.get("netDebtToEBITDATTM"))

        # --- Owner Earnings ---
        owners = data.get("owner_earnings", [])
        if owners:
            oe = _sf(owners[0].get("ownersEarnings"))
            maint = _sf(owners[0].get("maintenanceCapex"))
            avg_ppe = _sf(owners[0].get("averagePPE"))
            out["fmp_owner_earnings"] = oe
            out["fmp_maintenance_capex_ratio"] = (
                abs(maint) / avg_ppe if _v(maint) and _v(avg_ppe) and avg_ppe > 0 else NAN
            )
        else:
            out.update({"fmp_owner_earnings": NAN, "fmp_maintenance_capex_ratio": NAN})

        # --- Ratings Snapshot ---
        ratings = data.get("ratings", {})
        out["fmp_overall_score"] = _sf(ratings.get("overallScore"))
        out["fmp_dcf_score"] = _sf(ratings.get("discountedCashFlowScore"))
        out["fmp_roe_score"] = _sf(ratings.get("returnOnEquityScore"))
        out["fmp_roa_score"] = _sf(ratings.get("returnOnAssetsScore"))
        out["fmp_de_score"] = _sf(ratings.get("debtToEquityScore"))
        out["fmp_pe_score"] = _sf(ratings.get("priceToEarningsScore"))

        return out


def _sf(val) -> float:
    """Safe float conversion."""
    if val is None:
        return NAN
    try:
        f = float(val)
        return f if not math.isnan(f) else NAN
    except (ValueError, TypeError):
        return NAN


def _v(val: float) -> bool:
    """Check non-NaN."""
    return not math.isnan(val)
