"""Fetch SEC EDGAR event-driven filings: 8-K + Schedule 13D.

Two complementary alpha sources on top of the existing FilingFetcher:

8-K — current-report filings disclose material events between the
quarterly cycle. The standardized "Item" codes let us classify events
(executive change, M&A, earnings release, auditor change) without text
parsing. Item-frequency drift is itself a signal.

Schedule 13D — filed by an investor crossing 5% beneficial ownership
WITH INTENT to influence the company (passive crossings file 13G
instead). Activist arrival is one of the higher-quality cross-sectional
event signals in the literature (Brav et al. 2008).

Usage:
    fetcher = SECEventsFetcher()
    eight_ks = await fetcher.fetch_8k_events("AAPL", limit=10)
    activists = await fetcher.fetch_13d_filings("AAPL", limit=10)
    sig_8k = SECEventsFetcher.compute_8k_signals(eight_ks)
    sig_13d = SECEventsFetcher.compute_13d_signals(activists)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import httpx

from sibyl.domains.equities.data.filing_fetcher import EDGAR_BASE, FilingFetcher

logger = logging.getLogger(__name__)

NAN = float("nan")


# Most market-moving 8-K item codes. Reference: SEC Form 8-K instructions.
# We bucket the long tail rather than tracking every code so signal
# vocabulary stays manageable.
_HIGH_IMPACT_ITEMS: dict[str, str] = {
    "1.01": "material_agreement",
    "1.02": "agreement_termination",
    "2.01": "acquisition_disposition",
    "2.02": "earnings_release",
    "2.05": "exit_costs",
    "2.06": "impairment",
    "3.01": "delisting_notice",
    "4.01": "auditor_change",
    "4.02": "restatement",  # non-reliance — strongest negative signal
    "5.02": "officer_departure",
}


class SECEventsFetcher:
    def __init__(self, fetcher: FilingFetcher | None = None) -> None:
        self._fetcher = fetcher or FilingFetcher()

    async def close(self) -> None:
        await self._fetcher.close()

    async def fetch_8k_events(
        self,
        ticker: str,
        *,
        limit: int = 25,
    ) -> list[dict]:
        """Fetch recent 8-K filings WITH item codes parsed.

        The "items" field is in the EDGAR submissions JSON parallel to
        forms/dates/accessions but FilingFetcher doesn't expose it, so
        we re-fetch the submissions doc here. Cheap because get_cik()
        and the underlying client are shared with FilingFetcher.
        """
        ticker = ticker.upper()
        cik = await self._fetcher.get_cik(ticker)
        if not cik:
            return []

        try:
            url = f"{EDGAR_BASE}/submissions/CIK{cik}.json"
            resp = await self._fetcher._client.get(url)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("EDGAR 8-K fetch failed for %s: %s", ticker, exc)
            return []

        recent = data.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        accessions = recent.get("accessionNumber", [])
        items = recent.get("items", [])

        out: list[dict] = []
        for i, form in enumerate(forms):
            if form != "8-K":
                continue
            if len(out) >= limit:
                break
            raw_items = items[i] if i < len(items) else ""
            item_codes = _parse_items(raw_items)
            categories = sorted(
                {_HIGH_IMPACT_ITEMS[c] for c in item_codes if c in _HIGH_IMPACT_ITEMS}
            )
            out.append(
                {
                    "ticker": ticker,
                    "filing_date": dates[i] if i < len(dates) else "",
                    "accession_number": accessions[i] if i < len(accessions) else "",
                    "raw_items": raw_items,
                    "item_codes": item_codes,
                    "categories": categories,
                    "is_high_impact": bool(categories),
                }
            )
        return out

    async def fetch_13d_filings(
        self,
        ticker: str,
        *,
        limit: int = 10,
    ) -> list[dict]:
        """Fetch Schedule 13D + 13D/A (amendment) filings.

        Schedule 13D = active investor at ≥5%. 13D/A = amendment (often
        when the investor's stake or intent changes). 13G is the passive
        analog and we deliberately skip it — activist intent is the
        signal worth surfacing.
        """
        ticker = ticker.upper()
        cik = await self._fetcher.get_cik(ticker)
        if not cik:
            return []

        try:
            url = f"{EDGAR_BASE}/submissions/CIK{cik}.json"
            resp = await self._fetcher._client.get(url)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("EDGAR 13D fetch failed for %s: %s", ticker, exc)
            return []

        recent = data.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        accessions = recent.get("accessionNumber", [])

        out: list[dict] = []
        for i, form in enumerate(forms):
            if form not in ("SC 13D", "SC 13D/A"):
                continue
            if len(out) >= limit:
                break
            out.append(
                {
                    "ticker": ticker,
                    "filing_date": dates[i] if i < len(dates) else "",
                    "form_type": form,
                    "is_amendment": form.endswith("/A"),
                    "accession_number": accessions[i] if i < len(accessions) else "",
                }
            )
        return out

    @staticmethod
    def compute_8k_signals(
        events: list[dict],
        *,
        lookback_days: int = 90,
    ) -> dict[str, float]:
        """Compute 6 8-K event-frequency features.

        Features:
            sec_8k_count_90d: Total 8-K count in lookback.
            sec_8k_high_impact_count: Count flagged as high-impact item.
            sec_8k_earnings_releases: 8-Ks with item 2.02 (earnings).
            sec_8k_officer_departures: 8-Ks with item 5.02.
            sec_8k_restatement_flag: 1 if any item 4.02 in lookback else 0.
            sec_8k_avg_items_per_filing: Mean number of item codes.
        """
        keys = [
            "sec_8k_count_90d",
            "sec_8k_high_impact_count",
            "sec_8k_earnings_releases",
            "sec_8k_officer_departures",
            "sec_8k_restatement_flag",
            "sec_8k_avg_items_per_filing",
        ]
        out: dict[str, float] = dict.fromkeys(keys, NAN)
        if not events:
            return out

        cutoff = (datetime.now(UTC) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
        recent = [e for e in events if e.get("filing_date", "") >= cutoff]

        out["sec_8k_count_90d"] = float(len(recent))
        if not recent:
            return out

        out["sec_8k_high_impact_count"] = float(sum(1 for e in recent if e["is_high_impact"]))
        out["sec_8k_earnings_releases"] = float(
            sum(1 for e in recent if "earnings_release" in e["categories"])
        )
        out["sec_8k_officer_departures"] = float(
            sum(1 for e in recent if "officer_departure" in e["categories"])
        )
        out["sec_8k_restatement_flag"] = float(
            any("restatement" in e["categories"] for e in recent)
        )
        item_counts = [len(e["item_codes"]) for e in recent]
        out["sec_8k_avg_items_per_filing"] = (
            sum(item_counts) / len(item_counts) if item_counts else NAN
        )
        return out

    @staticmethod
    def compute_13d_signals(
        filings: list[dict],
        *,
        lookback_days: int = 365,
    ) -> dict[str, float]:
        """Compute 4 Schedule 13D activist features.

        Features:
            sec_13d_active_filers: Count of distinct 13D filings.
            sec_13d_recent_amendment_count: 13D/A count in lookback.
            sec_13d_recent_arrival_flag: 1 if a NEW (non-amendment) 13D
                landed in last 30 days.
            sec_13d_days_since_last: Days since most-recent 13D.
        """
        keys = [
            "sec_13d_active_filers",
            "sec_13d_recent_amendment_count",
            "sec_13d_recent_arrival_flag",
            "sec_13d_days_since_last",
        ]
        out: dict[str, float] = dict.fromkeys(keys, NAN)
        if not filings:
            return out

        today = datetime.now(UTC).date()
        cutoff_year = today - timedelta(days=lookback_days)
        cutoff_30d = today - timedelta(days=30)

        recent: list[dict] = []
        for f in filings:
            d = _parse_iso_date(f.get("filing_date", ""))
            if d and d >= cutoff_year:
                recent.append({**f, "_date": d})

        out["sec_13d_active_filers"] = float(len(recent))
        if not recent:
            return out

        out["sec_13d_recent_amendment_count"] = float(
            sum(1 for f in recent if f["is_amendment"])
        )
        out["sec_13d_recent_arrival_flag"] = float(
            any(not f["is_amendment"] and f["_date"] >= cutoff_30d for f in recent)
        )
        most_recent = max(f["_date"] for f in recent)
        out["sec_13d_days_since_last"] = float((today - most_recent).days)
        return out


def _parse_items(raw: object) -> list[str]:
    """EDGAR 'items' is a comma-separated string like '5.02,8.01'.
    Returns sorted unique list of item codes."""
    if not raw:
        return []
    if isinstance(raw, list):
        candidates = raw
    else:
        candidates = str(raw).split(",")
    out: set[str] = set()
    for c in candidates:
        s = str(c).strip()
        if s:
            out.add(s)
    return sorted(out)


def _parse_iso_date(s: str):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None
