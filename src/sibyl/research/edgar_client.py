"""Rate-limited HTTP client for SEC EDGAR.

EDGAR fair-use policy caps traffic at 10 req/sec and requires a
``User-Agent`` that identifies the requester with a contact email.
The client enforces both: a token-bucket limiter and the required
UA format ``Sibyl Research <email>``.

Configure the contact email via ``SEC_SCOUT_UA_EMAIL`` (default
``research@sibyl.local``).

Endpoints this wraps:

- ``https://data.sec.gov/submissions/CIK##########.json`` — company
  filings metadata
- ``https://www.sec.gov/Archives/edgar/data/<cik>/<accession>/...`` —
  raw filing documents
- ``https://www.sec.gov/cgi-bin/browse-edgar`` — filing browse
- ``https://www.sec.gov/Archives/edgar/full-index/`` — daily index

Only GET requests are issued. Responses are returned uninterpreted;
parsing lives in :mod:`sibyl.research.filing_parser`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

EDGAR_BASE_URL = "https://www.sec.gov"
EDGAR_DATA_URL = "https://data.sec.gov"
COMPANY_TICKERS_URL = f"{EDGAR_BASE_URL}/files/company_tickers.json"
SUBMISSIONS_URL = f"{EDGAR_DATA_URL}/submissions"
ARCHIVES_URL = f"{EDGAR_BASE_URL}/Archives/edgar"
DAILY_INDEX_URL = f"{EDGAR_BASE_URL}/Archives/edgar/daily-index"

DEFAULT_EMAIL = "research@sibyl.local"


def build_user_agent(email: str | None = None) -> str:
    """Build the EDGAR-compliant User-Agent string.

    EDGAR requires traffic to identify itself with a contact email.
    Sibyl uses the literal prefix ``Sibyl Research`` followed by the
    configured operator email.
    """
    if email is None:
        email = os.environ.get("SEC_SCOUT_UA_EMAIL", DEFAULT_EMAIL).strip()
    if not email:
        email = DEFAULT_EMAIL
    return f"Sibyl Research {email}"


# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------


class TokenBucketRateLimiter:
    """Async token-bucket limiter.

    Refills ``rate`` tokens per second up to a cap of ``burst``
    tokens.  ``acquire()`` sleeps until a token is available.

    A token-bucket (rather than a simple last-request stamp) allows
    controlled bursts — useful when EDGAR returns a 429 and we want
    to retry without immediately starving the bucket.
    """

    def __init__(self, rate: float = 10.0, burst: int | None = None) -> None:
        if rate <= 0:
            raise ValueError("rate must be positive")
        self._rate = float(rate)
        self._capacity = float(burst if burst is not None else rate)
        self._tokens = self._capacity
        self._last = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, tokens: float = 1.0) -> None:
        """Block until ``tokens`` are available, then consume them."""
        if tokens <= 0:
            return
        async with self._lock:
            while True:
                now = time.monotonic()
                elapsed = now - self._last
                self._last = now
                self._tokens = min(self._capacity, self._tokens + elapsed * self._rate)
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                deficit = tokens - self._tokens
                wait = deficit / self._rate
                await asyncio.sleep(wait)

    @property
    def tokens(self) -> float:
        """Current (possibly stale) token count — for tests."""
        return self._tokens


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------


@dataclass
class EdgarResponse:
    """Minimal view of an ``httpx.Response``.

    We normalize to a dataclass so tests can stub the client without
    materializing a full ``httpx.Response``.
    """

    url: str
    status_code: int
    text: str
    content: bytes
    headers: dict[str, str]

    def json(self) -> Any:
        import json as _json

        return _json.loads(self.text)


class EdgarClient:
    """Rate-limited async HTTP client for SEC EDGAR.

    The client exposes high-level helpers (``get_submissions``,
    ``get_filing_document``, ``get_company_tickers``) layered on a
    rate-limited ``get()`` primitive.
    """

    def __init__(
        self,
        *,
        user_agent_email: str | None = None,
        rate_per_second: float = 10.0,
        timeout: float = 30.0,
        transport: Any | None = None,
        max_retries: int = 3,
    ) -> None:
        self._user_agent = build_user_agent(user_agent_email)
        self._limiter = TokenBucketRateLimiter(rate=rate_per_second)
        self._timeout = timeout
        self._max_retries = max_retries
        self._client = httpx.AsyncClient(
            timeout=timeout,
            headers={
                "User-Agent": self._user_agent,
                "Accept-Encoding": "gzip, deflate",
                "Host": "www.sec.gov",
            },
            transport=transport,
        )

    # -- lifecycle ----------------------------------------------------------

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> EdgarClient:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    @property
    def user_agent(self) -> str:
        return self._user_agent

    @property
    def limiter(self) -> TokenBucketRateLimiter:
        return self._limiter

    # -- core fetch ---------------------------------------------------------

    async def get(self, url: str, *, params: dict[str, Any] | None = None) -> EdgarResponse:
        """Rate-limited GET with 429 backoff and bounded retries."""
        # Set Host header appropriately
        headers: dict[str, str] = {}
        if url.startswith(EDGAR_DATA_URL):
            headers["Host"] = "data.sec.gov"
        elif url.startswith(EDGAR_BASE_URL):
            headers["Host"] = "www.sec.gov"

        attempt = 0
        while True:
            await self._limiter.acquire()
            try:
                resp = await self._client.get(url, params=params, headers=headers)
            except (httpx.ConnectError, httpx.TimeoutException, httpx.RemoteProtocolError) as exc:
                if attempt >= self._max_retries:
                    logger.warning("EDGAR GET failed (%s), no retries left", exc)
                    raise
                attempt += 1
                await asyncio.sleep(min(2**attempt, 10))
                continue

            if resp.status_code == 429 and attempt < self._max_retries:
                attempt += 1
                retry_after = float(resp.headers.get("Retry-After", "1"))
                logger.warning(
                    "EDGAR 429 backoff: attempt=%d retry_after=%ss", attempt, retry_after
                )
                await asyncio.sleep(max(retry_after, 1.0))
                continue

            return EdgarResponse(
                url=str(resp.url),
                status_code=resp.status_code,
                text=resp.text,
                content=resp.content,
                headers=dict(resp.headers),
            )

    # -- helpers ------------------------------------------------------------

    async def get_company_tickers(self) -> dict[str, str]:
        """Return ticker → zero-padded CIK mapping."""
        resp = await self.get(COMPANY_TICKERS_URL)
        if resp.status_code != 200:
            logger.warning("company_tickers.json returned %d", resp.status_code)
            return {}
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            return {}
        mapping: dict[str, str] = {}
        for entry in data.values():
            ticker = str(entry.get("ticker", "")).upper()
            cik = str(entry.get("cik_str", "")).zfill(10)
            if ticker and cik:
                mapping[ticker] = cik
        return mapping

    async def get_submissions(self, cik: str) -> dict[str, Any]:
        """Fetch the submissions JSON document for a CIK."""
        cik_padded = str(cik).lstrip("0").zfill(10)
        url = f"{SUBMISSIONS_URL}/CIK{cik_padded}.json"
        resp = await self.get(url)
        if resp.status_code != 200:
            logger.warning("submissions for CIK %s returned %d", cik_padded, resp.status_code)
            return {}
        try:
            body: dict[str, Any] = resp.json()
            return body
        except Exception:  # noqa: BLE001
            return {}

    async def get_filing_document(
        self,
        cik: str,
        accession: str,
        filename: str,
    ) -> EdgarResponse:
        """Fetch a single file from a filing by accession + filename.

        ``accession`` may be either the dashed form ``0001234567-24-000001``
        or the compact form ``000123456724000001``. The filing URL always
        uses the compact form.
        """
        cik_int = int(str(cik).lstrip("0") or "0")
        accession_compact = accession.replace("-", "")
        url = f"{ARCHIVES_URL}/data/{cik_int}/{accession_compact}/{filename}"
        return await self.get(url)

    async def get_daily_index(self, year: int, quarter: int, day: str) -> EdgarResponse:
        """Fetch a daily index file (``company.YYYYMMDD.idx``)."""
        url = f"{DAILY_INDEX_URL}/{year}/QTR{quarter}/company.{day}.idx"
        return await self.get(url)


__all__ = [
    "EdgarClient",
    "EdgarResponse",
    "TokenBucketRateLimiter",
    "build_user_agent",
    "DEFAULT_EMAIL",
    "EDGAR_BASE_URL",
    "EDGAR_DATA_URL",
    "COMPANY_TICKERS_URL",
    "SUBMISSIONS_URL",
    "ARCHIVES_URL",
]
