"""Earnings call transcript fetcher (Finnhub primary, FMP fallback).

Pulls recent earnings call transcripts for the equities watchlist so the
overnight LLM batch job can extract guidance/tone shifts. Mirrors the
``EquityFinnhubNewsFetcher`` httpx pattern: lazy ``AsyncClient``,
graceful empty-list on auth/network failure, simple data shape.

Two providers, picked at runtime by which env var is set first:

- ``FINNHUB_API_KEY`` → ``GET /stock/transcripts?symbol=...`` for the
  list of available transcripts, then ``GET /stock/transcripts?id=...``
  for the body. Free tier exposes only metadata; paid tier returns
  the full transcript text. We tolerate either.
- ``FMP_API_KEY`` → ``GET /v3/earning_call_transcript/{ticker}?year=&quarter=``
  fetched per recent calendar quarter. Returns the full transcript on
  the Premium tier. Older Premium plans return ``[]``; we treat that
  as "no transcript" (not an error).

If neither key is set, ``fetch_recent`` returns an empty list and logs
once. The CLI in ``scripts/earnings_transcript_features.py`` is the
sole intended caller.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

logger = logging.getLogger(__name__)

FINNHUB_BASE = "https://finnhub.io/api/v1"
# FMP migrated /api/v3 to /stable in 2025-08; legacy v3 endpoints now
# return 403 ("Legacy Endpoint discontinued"). Stable equivalent uses
# query-string symbol/year/quarter rather than path segments.
FMP_BASE = "https://financialmodelingprep.com/stable"


@dataclass
class Transcript:
    """A single earnings-call transcript record.

    ``text`` may be empty if the underlying provider exposes only
    metadata at our subscription tier; downstream feature extraction
    should treat empty text as a no-op.
    """

    ticker: str
    date: str  # ISO ``YYYY-MM-DD`` of the call
    quarter: int  # 1-4
    year: int
    title: str = ""
    text: str = ""
    source: str = ""  # "finnhub" | "fmp"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "date": self.date,
            "quarter": self.quarter,
            "year": self.year,
            "title": self.title,
            "text": self.text,
            "source": self.source,
        }


def _parse_iso_date(raw: Any) -> str:
    """Best-effort ISO date string from heterogeneous API payloads."""
    if not raw:
        return ""
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(int(raw), tz=UTC).strftime("%Y-%m-%d")
        except (OSError, ValueError):
            return ""
    s = str(raw).strip()
    # Finnhub uses ``"2026-04-22 13:30:00"``; FMP uses ``"2026-04-22"``.
    if " " in s:
        s = s.split(" ", 1)[0]
    if "T" in s:
        s = s.split("T", 1)[0]
    return s


def _quarter_for_date(d: str) -> tuple[int, int]:
    """Return ``(year, quarter)`` for an ISO ``YYYY-MM-DD`` string.

    Falls back to today's quarter when the date is missing/malformed.
    """
    try:
        dt = datetime.strptime(d, "%Y-%m-%d")
    except (TypeError, ValueError):
        dt = datetime.now(UTC)
    return dt.year, ((dt.month - 1) // 3) + 1


@dataclass
class EarningsTranscriptFetcher:
    """Fetch recent earnings-call transcripts from Finnhub or FMP.

    Parameters
    ----------
    finnhub_api_key:
        Override; otherwise ``$FINNHUB_API_KEY``.
    fmp_api_key:
        Override; otherwise ``$FMP_API_KEY``. Used as a fallback when
        Finnhub is unset / returns nothing.
    timeout:
        Per-request httpx timeout (seconds).
    """

    finnhub_api_key: str = ""
    fmp_api_key: str = ""
    timeout: float = 30.0
    _client: httpx.AsyncClient | None = field(default=None, init=False, repr=False)
    # Per-instance flag: once FMP returns 402 once, skip all further FMP
    # calls in this run. Stops a 460-ticker run from logging 460 paid-tier
    # warnings when the operator is on a free plan.
    _fmp_tier_locked: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.finnhub_api_key:
            self.finnhub_api_key = os.environ.get("FINNHUB_API_KEY", "")
        if not self.fmp_api_key:
            self.fmp_api_key = os.environ.get("FMP_API_KEY", "")

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def has_credentials(self) -> bool:
        return bool(self.finnhub_api_key or self.fmp_api_key)

    # -- Provider implementations ------------------------------------------

    async def _finnhub_list(self, ticker: str) -> list[dict[str, Any]]:
        """Return raw Finnhub transcript metadata records for a ticker."""
        if not self.finnhub_api_key:
            return []
        client = await self._get_client()
        try:
            resp = await client.get(
                f"{FINNHUB_BASE}/stock/transcripts",
                params={"symbol": ticker.upper(), "token": self.finnhub_api_key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Finnhub transcript list failed for %s: %s", ticker, exc)
            return []
        # Finnhub returns ``{"transcripts": [...], "symbol": "..."}`` on
        # paid tiers, else a bare list. Be tolerant.
        if isinstance(data, dict):
            return list(data.get("transcripts", []) or [])
        if isinstance(data, list):
            return list(data)
        return []

    async def _finnhub_body(self, transcript_id: str) -> str:
        """Fetch full transcript body by id; empty string if unavailable."""
        if not self.finnhub_api_key or not transcript_id:
            return ""
        client = await self._get_client()
        try:
            resp = await client.get(
                f"{FINNHUB_BASE}/stock/transcripts",
                params={"id": transcript_id, "token": self.finnhub_api_key},
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPStatusError, httpx.ConnectError, httpx.TimeoutException) as exc:
            logger.warning("Finnhub transcript body failed for %s: %s", transcript_id, exc)
            return ""
        if not isinstance(data, dict):
            return ""
        # Body shape: ``{"transcript": [{"name": ..., "speech": ["..."]}, ...]}``
        parts: list[str] = []
        for chunk in data.get("transcript", []) or []:
            if not isinstance(chunk, dict):
                continue
            speeches = chunk.get("speech")
            if isinstance(speeches, list):
                parts.extend(str(s) for s in speeches if s)
            elif isinstance(speeches, str):
                parts.append(speeches)
        return "\n".join(parts).strip()

    async def _fmp_recent(self, ticker: str, since_days: int) -> list[dict[str, Any]]:
        """FMP fallback: probe recent quarters via per-quarter endpoint."""
        if not self.fmp_api_key:
            return []
        client = await self._get_client()
        # Probe the current and prior calendar quarter — earnings calls
        # land within ~6 weeks of quarter-end, so this is sufficient to
        # cover ``since_days`` up to ~120 days.
        today = datetime.now(UTC)
        probes: list[tuple[int, int]] = []
        cur_year, cur_q = today.year, ((today.month - 1) // 3) + 1
        for back in range(0, max(1, (since_days // 90) + 2)):
            q = cur_q - back
            y = cur_year
            while q <= 0:
                q += 4
                y -= 1
            probes.append((y, q))

        if self._fmp_tier_locked:
            return []

        out: list[dict[str, Any]] = []
        seen_dates: set[str] = set()
        for y, q in probes:
            try:
                resp = await client.get(
                    f"{FMP_BASE}/earning-call-transcript",
                    params={
                        "symbol": ticker.upper(),
                        "year": y,
                        "quarter": q,
                        "apikey": self.fmp_api_key,
                    },
                )
                resp.raise_for_status()
                data = resp.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 402:
                    # Lock the WHOLE fetcher, not just this ticker's loop —
                    # otherwise every ticker in a 460-ticker run logs once.
                    self._fmp_tier_locked = True
                    logger.warning(
                        "FMP /stable/earning-call-transcript returned 402 — "
                        "endpoint requires a paid plan. Skipping all remaining "
                        "tickers this run."
                    )
                    return []
                logger.warning("FMP transcript fetch failed for %s %dQ%d: %s", ticker, y, q, exc)
                continue
            except (httpx.ConnectError, httpx.TimeoutException) as exc:
                logger.warning("FMP transcript fetch failed for %s %dQ%d: %s", ticker, y, q, exc)
                continue
            if not isinstance(data, list):
                continue
            for entry in data:
                if not isinstance(entry, dict):
                    continue
                d = _parse_iso_date(entry.get("date"))
                if d in seen_dates:
                    continue
                seen_dates.add(d)
                out.append({**entry, "_year": y, "_quarter": q, "_date": d})
        return out

    # -- Public API --------------------------------------------------------

    async def fetch_recent(
        self,
        ticker: str,
        since_days: int = 14,
    ) -> list[Transcript]:
        """Return transcripts for ``ticker`` whose call date is within
        ``since_days`` of today (UTC).

        The list is ordered newest-first. An empty list means either no
        transcripts exist in the window, or the configured provider
        couldn't reach them — callers should treat both cases as "no
        feature update today".
        """
        if not self.has_credentials:
            logger.info(
                "EarningsTranscriptFetcher: no FINNHUB_API_KEY/FMP_API_KEY set; skipping %s",
                ticker,
            )
            return []

        ticker = ticker.upper()
        cutoff = datetime.now(UTC).date() - timedelta(days=since_days)

        out: list[Transcript] = []

        # Try Finnhub first.
        for meta in await self._finnhub_list(ticker):
            if not isinstance(meta, dict):
                continue
            date_str = _parse_iso_date(meta.get("time") or meta.get("date"))
            try:
                call_date = datetime.strptime(date_str, "%Y-%m-%d").date()
            except (TypeError, ValueError):
                continue
            if call_date < cutoff:
                continue
            tid = str(meta.get("id", "")).strip()
            body = await self._finnhub_body(tid) if tid else ""
            year, quarter = _quarter_for_date(date_str)
            out.append(
                Transcript(
                    ticker=ticker,
                    date=date_str,
                    quarter=int(meta.get("quarter") or quarter),
                    year=int(meta.get("year") or year),
                    title=str(meta.get("title", "")),
                    text=body,
                    source="finnhub",
                )
            )

        # FMP fallback when Finnhub came back empty (e.g. free tier
        # blocks transcript metadata for non-mega-cap tickers).
        if not out:
            for entry in await self._fmp_recent(ticker, since_days):
                date_str = entry.get("_date") or _parse_iso_date(entry.get("date"))
                try:
                    call_date = datetime.strptime(date_str, "%Y-%m-%d").date()
                except (TypeError, ValueError):
                    continue
                if call_date < cutoff:
                    continue
                year, quarter = _quarter_for_date(date_str)
                out.append(
                    Transcript(
                        ticker=ticker,
                        date=date_str,
                        quarter=int(entry.get("_quarter") or quarter),
                        year=int(entry.get("_year") or year),
                        title=f"{ticker} {entry.get('_year')}Q{entry.get('_quarter')}",
                        text=str(entry.get("content", "") or "").strip(),
                        source="fmp",
                    )
                )

        out.sort(key=lambda t: t.date, reverse=True)
        return out
