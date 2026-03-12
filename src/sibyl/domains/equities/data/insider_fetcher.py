"""Fetch insider transaction data from SEC EDGAR.

Parses Form 4 filings (insider ownership changes) from the EDGAR
full-text search API. No API key required.

Usage:
    fetcher = InsiderFetcher()
    txns = await fetcher.fetch_insider_txns("AAPL", days=90)
    signals = InsiderFetcher.compute_insider_signals(txns)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import httpx

logger = logging.getLogger(__name__)

EDGAR_SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"
EDGAR_FULL_TEXT_URL = "https://efts.sec.gov/LATEST/search-index"
EDGAR_SUBMISSIONS_URL = "https://data.sec.gov/submissions"
COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"


class InsiderFetcher:
    """Fetch insider transactions from SEC EDGAR Form 4 data."""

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
        self._cik_cache: dict[str, str] = {}

    async def close(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()

    async def _get_cik(self, ticker: str) -> str:
        """Look up CIK for a ticker."""
        ticker = ticker.upper()
        if ticker in self._cik_cache:
            return self._cik_cache[ticker]

        try:
            resp = await self._client.get(COMPANY_TICKERS_URL)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("SEC company_tickers fetch failed: %s", exc)
            return ""

        for entry in data.values():
            if entry.get("ticker", "").upper() == ticker:
                cik = str(entry["cik_str"]).zfill(10)
                self._cik_cache[ticker] = cik
                return cik

        logger.warning("CIK not found for ticker %s", ticker)
        return ""

    async def fetch_insider_txns(
        self,
        ticker: str,
        days: int = 90,
    ) -> list[dict]:
        """Fetch insider transactions from recent Form 4 filings.

        Uses the EDGAR submissions endpoint to find Form 4 filings,
        then extracts transaction details.

        Args:
            ticker: Stock ticker symbol.
            days: Look back this many days.

        Returns:
            List of dicts with keys: date, insider_name, title,
            transaction_type (buy/sell), shares, price, value,
            shares_owned_after.
        """
        cik = await self._get_cik(ticker)
        if not cik:
            return []

        cutoff = datetime.now(UTC) - timedelta(days=days)

        try:
            url = f"{EDGAR_SUBMISSIONS_URL}/CIK{cik}.json"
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

        # Collect Form 4 accession numbers within our date window.
        form4_accessions = []
        for i, form in enumerate(forms):
            if form != "4":
                continue
            if i >= len(dates):
                continue
            try:
                filing_date = datetime.strptime(dates[i], "%Y-%m-%d").replace(tzinfo=UTC)
            except ValueError:
                continue
            if filing_date < cutoff:
                continue
            form4_accessions.append((dates[i], accessions[i]))

        # Fetch each Form 4 XML for transaction details.
        transactions: list[dict] = []
        for filing_date_str, accession in form4_accessions:
            txns = await self._parse_form4(cik, accession, filing_date_str)
            transactions.extend(txns)

        logger.info(
            "Fetched %d insider transactions for %s (last %d days)",
            len(transactions),
            ticker,
            days,
        )
        return transactions

    async def _parse_form4(
        self,
        cik: str,
        accession: str,
        filing_date: str,
    ) -> list[dict]:
        """Parse a Form 4 filing for transaction details.

        This fetches the filing index to find the XML document, then
        extracts transaction data from it.
        """
        accession_clean = accession.replace("-", "")
        cik_num = cik.lstrip("0") or "0"
        index_url = (
            f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{accession_clean}/index.json"
        )

        try:
            resp = await self._client.get(index_url)
            resp.raise_for_status()
            index_data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException):
            return []

        # Find the XML document in the filing.
        xml_url = ""
        for item in index_data.get("directory", {}).get("item", []):
            name = item.get("name", "")
            if name.endswith(".xml") and "primary_doc" not in name.lower():
                xml_url = (
                    f"https://www.sec.gov/Archives/edgar/data/{cik_num}/{accession_clean}/{name}"
                )
                break

        if not xml_url:
            return []

        try:
            resp = await self._client.get(xml_url)
            resp.raise_for_status()
            xml_text = resp.text
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException):
            return []

        return self._extract_transactions_from_xml(xml_text, filing_date)

    @staticmethod
    def _extract_transactions_from_xml(xml_text: str, filing_date: str) -> list[dict]:
        """Extract transactions from Form 4 XML using basic parsing.

        Avoids heavy XML library dependency — Form 4 XML is simple enough
        for regex extraction.
        """
        import re

        transactions = []

        # Extract reporting owner name.
        name_match = re.search(
            r"<rptOwnerName>(.*?)</rptOwnerName>",
            xml_text,
            re.DOTALL,
        )
        insider_name = name_match.group(1).strip() if name_match else "Unknown"

        # Extract title.
        title_match = re.search(
            r"<officerTitle>(.*?)</officerTitle>",
            xml_text,
            re.DOTALL,
        )
        title = title_match.group(1).strip() if title_match else ""

        # Check if director.
        is_director = bool(re.search(r"<isDirector>1</isDirector>", xml_text))
        if not title and is_director:
            title = "Director"

        # Find all non-derivative transactions.
        tx_blocks = re.findall(
            r"<nonDerivativeTransaction>(.*?)</nonDerivativeTransaction>",
            xml_text,
            re.DOTALL,
        )

        for block in tx_blocks:
            # Transaction code: P=purchase, S=sale
            code_match = re.search(
                r"<transactionCode>(.*?)</transactionCode>",
                block,
            )
            code = code_match.group(1).strip() if code_match else ""
            if code == "P":
                txn_type = "buy"
            elif code == "S":
                txn_type = "sell"
            else:
                continue  # Skip non-purchase/sale (gifts, exercises, etc.)

            shares_match = re.search(
                r"<transactionShares>.*?<value>(.*?)</value>.*?</transactionShares>",
                block,
                re.DOTALL,
            )
            price_match = re.search(
                r"<transactionPricePerShare>.*?<value>(.*?)</value>.*?</transactionPricePerShare>",
                block,
                re.DOTALL,
            )
            owned_match = re.search(
                r"<sharesOwnedFollowingTransaction>.*?<value>(.*?)</value>.*?</sharesOwnedFollowingTransaction>",
                block,
                re.DOTALL,
            )

            try:
                shares = float(shares_match.group(1)) if shares_match else 0.0
                price = float(price_match.group(1)) if price_match else 0.0
                owned_after = float(owned_match.group(1)) if owned_match else 0.0
            except (ValueError, AttributeError):
                continue

            transactions.append(
                {
                    "date": filing_date,
                    "insider_name": insider_name,
                    "title": title,
                    "transaction_type": txn_type,
                    "shares": shares,
                    "price": price,
                    "value": shares * price,
                    "shares_owned_after": owned_after,
                }
            )

        return transactions

    @staticmethod
    def compute_insider_signals(txns: list[dict]) -> dict:
        """Compute aggregate insider trading signals.

        Args:
            txns: List of transaction dicts from fetch_insider_txns().

        Returns:
            Dict with keys:
                net_insider_buys_90d: Net buy - sell count.
                insider_buy_ratio: Buys / (buys + sells), 0.5 if no txns.
                officer_buy_count: Number of officer purchases.
                director_buy_count: Number of director purchases.
                cluster_buy_flag: True if 3+ insiders bought within 14 days.
        """
        if not txns:
            return {
                "net_insider_buys_90d": 0,
                "insider_buy_ratio": 0.5,
                "officer_buy_count": 0,
                "director_buy_count": 0,
                "cluster_buy_flag": False,
            }

        buys = [t for t in txns if t.get("transaction_type") == "buy"]
        sells = [t for t in txns if t.get("transaction_type") == "sell"]

        officer_buys = sum(1 for t in buys if t.get("title", "").lower() not in ("director", ""))
        director_buys = sum(1 for t in buys if "director" in t.get("title", "").lower())

        # Cluster buy detection: 3+ unique insiders buying within 14 days.
        cluster_buy = False
        if len(buys) >= 3:
            from datetime import datetime as dt

            buy_dates = []
            for b in buys:
                try:
                    buy_dates.append(
                        (
                            dt.strptime(b["date"], "%Y-%m-%d"),
                            b.get("insider_name", ""),
                        )
                    )
                except (ValueError, KeyError):
                    continue

            buy_dates.sort(key=lambda x: x[0])
            for i in range(len(buy_dates) - 2):
                window_end = buy_dates[i][0] + timedelta(days=14)
                names_in_window = {buy_dates[i][1]}
                for j in range(i + 1, len(buy_dates)):
                    if buy_dates[j][0] <= window_end:
                        names_in_window.add(buy_dates[j][1])
                    else:
                        break
                if len(names_in_window) >= 3:
                    cluster_buy = True
                    break

        total = len(buys) + len(sells)
        return {
            "net_insider_buys_90d": len(buys) - len(sells),
            "insider_buy_ratio": len(buys) / total if total > 0 else 0.5,
            "officer_buy_count": officer_buys,
            "director_buy_count": director_buys,
            "cluster_buy_flag": cluster_buy,
        }
