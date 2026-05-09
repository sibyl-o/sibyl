"""Fetch SEC filings content via EDGAR REST API.

No API key required — SEC EDGAR is a public service. The only
requirement is a proper User-Agent header identifying the requester.

Usage:
    fetcher = FilingFetcher()
    cik = await fetcher.get_cik("AAPL")
    filings = await fetcher.fetch_recent_filings("AAPL", form_type="10-K")
    text = await fetcher.fetch_filing_text(filing_url)
"""

from __future__ import annotations

import asyncio
import logging
import re

import httpx

logger = logging.getLogger(__name__)

EDGAR_BASE = "https://data.sec.gov"
EDGAR_SEARCH = "https://efts.sec.gov/LATEST/search-index"
COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

# Module-level CIK cache shared across all FilingFetcher instances.
# SEC EDGAR has a 10 req/sec hard limit and the daily equities ingest
# instantiates new FilingFetchers per ticker (~460 of them). Without a
# shared cache, each instance re-fetched company_tickers.json from
# scratch — caused 227 HTTP 429s per ingest run pre-fix.
_GLOBAL_CIK_CACHE: dict[str, str] = {}
_CIK_CACHE_LOCK = asyncio.Lock()
# In-flight company_tickers.json fetch — coalesce concurrent calls into one.
_CIK_PRIMING_FUTURE: asyncio.Future[None] | None = None
_CIK_PRIMED: bool = False

# Sections of interest in 10-K/10-Q filings.
_SECTION_PATTERNS = {
    "1": r"(?:Item\s+1\.?\s*[-—]?\s*Business)",
    "1A": r"(?:Item\s+1A\.?\s*[-—]?\s*Risk\s+Factors)",
    "7": r"(?:Item\s+7\.?\s*[-—]?\s*Management.s\s+Discussion)",
    "7A": r"(?:Item\s+7A\.?\s*[-—]?\s*Quantitative)",
    "8": r"(?:Item\s+8\.?\s*[-—]?\s*Financial\s+Statements)",
}


class FilingFetcher:
    """Fetch SEC filings from EDGAR."""

    def __init__(
        self,
        user_agent: str = "Sibyl/1.0 research@example.com",
        *,
        timeout: float = 30.0,
    ) -> None:
        self._user_agent = user_agent
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={"User-Agent": user_agent},
        )

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def _prime_cik_cache(self) -> None:
        """Fetch company_tickers.json once into the module-level cache.

        Concurrent callers coalesce into one fetch via the
        ``_CIK_PRIMING_FUTURE`` so we still hit SEC exactly once even
        when many FilingFetchers race at startup.
        """
        global _CIK_PRIMING_FUTURE, _CIK_PRIMED
        if _CIK_PRIMED:
            return

        async with _CIK_CACHE_LOCK:
            if _CIK_PRIMED:
                return
            if _CIK_PRIMING_FUTURE is None:
                _CIK_PRIMING_FUTURE = asyncio.get_event_loop().create_future()
            future = _CIK_PRIMING_FUTURE

        if not future.done():
            try:
                resp = await self._client.get(COMPANY_TICKERS_URL)
                resp.raise_for_status()
                data = resp.json()
                for entry in data.values():
                    sym = str(entry.get("ticker", "")).upper()
                    if sym:
                        _GLOBAL_CIK_CACHE[sym] = str(entry["cik_str"]).zfill(10)
                _CIK_PRIMED = True
                if not future.done():
                    future.set_result(None)
                logger.info(
                    "SEC CIK cache primed (%d tickers)", len(_GLOBAL_CIK_CACHE)
                )
            except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning("SEC company_tickers fetch failed: %s", exc)
                if not future.done():
                    future.set_result(None)
        else:
            await future

    async def get_cik(self, ticker: str) -> str:
        """Look up the CIK number for a ticker via SEC company_tickers.json.

        Uses the module-level shared cache primed on first call. After
        priming, subsequent lookups are O(1) dict access — no network.

        Args:
            ticker: Stock ticker symbol (e.g. "AAPL").

        Returns:
            Zero-padded 10-digit CIK string, or "" if not found.
        """
        ticker = ticker.upper()
        if ticker in _GLOBAL_CIK_CACHE:
            return _GLOBAL_CIK_CACHE[ticker]

        await self._prime_cik_cache()
        if ticker in _GLOBAL_CIK_CACHE:
            return _GLOBAL_CIK_CACHE[ticker]

        logger.warning("CIK not found for ticker %s", ticker)
        return ""

    async def fetch_recent_filings(
        self,
        ticker: str,
        form_type: str = "10-K",
        limit: int = 5,
    ) -> list[dict]:
        """Fetch recent filings metadata from EDGAR.

        Args:
            ticker: Stock ticker symbol.
            form_type: Filing type (e.g. "10-K", "10-Q", "8-K").
            limit: Max number of filings to return.

        Returns:
            List of dicts with keys: accession_number, filing_date,
            form_type, primary_document_url.
        """
        cik = await self.get_cik(ticker)
        if not cik:
            return []

        try:
            url = f"{EDGAR_BASE}/submissions/CIK{cik}.json"
            resp = await self._client.get(url)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("EDGAR submissions fetch failed for %s: %s", ticker, exc)
            return []

        recent = data.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        accessions = recent.get("accessionNumber", [])
        primary_docs = recent.get("primaryDocument", [])

        filings: list[dict[str, str]] = []
        for i, form in enumerate(forms):
            if form != form_type:
                continue
            if len(filings) >= limit:
                break

            accession = accessions[i].replace("-", "")
            doc_name = primary_docs[i] if i < len(primary_docs) else ""
            doc_url = (
                f"https://www.sec.gov/Archives/edgar/data/{cik.lstrip('0')}/{accession}/{doc_name}"
            )

            filings.append(
                {
                    "accession_number": accessions[i],
                    "filing_date": dates[i] if i < len(dates) else "",
                    "form_type": form,
                    "primary_document_url": doc_url,
                }
            )

        logger.info(
            "Fetched %d %s filings for %s (CIK %s)",
            len(filings),
            form_type,
            ticker,
            cik,
        )
        return filings

    async def fetch_filing_text(
        self,
        filing_url: str,
        sections: list[str] | None = None,
    ) -> str:
        """Download a filing and extract text content.

        Args:
            filing_url: Full URL to the filing document.
            sections: Optional list of section numbers to extract
                      (e.g. ["1", "1A", "7"]). If None, returns full text.

        Returns:
            Plain text content of the filing (HTML tags stripped).
        """
        try:
            resp = await self._client.get(filing_url)
            resp.raise_for_status()
            html = resp.text
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Filing download failed for %s: %s", filing_url, exc)
            return ""

        # Strip HTML tags for basic text extraction.
        text = re.sub(r"<[^>]+>", " ", html)
        # Collapse whitespace.
        text = re.sub(r"\s+", " ", text).strip()

        if sections is None:
            return text

        # Extract requested sections.
        extracted_parts = []
        for section in sections:
            pattern = _SECTION_PATTERNS.get(section)
            if pattern is None:
                continue
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                start_idx = match.start()
                # Find the next Item heading or end of document.
                next_item = re.search(
                    r"Item\s+\d+[A-Z]?\.?\s*[-—]",
                    text[start_idx + len(match.group()) :],
                    re.IGNORECASE,
                )
                if next_item:
                    end_idx = start_idx + len(match.group()) + next_item.start()
                else:
                    end_idx = min(start_idx + 50_000, len(text))
                extracted_parts.append(text[start_idx:end_idx].strip())

        return "\n\n".join(extracted_parts) if extracted_parts else text
