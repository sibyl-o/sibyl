"""Tests for the rate-limited SEC EDGAR client."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from sibyl.research.edgar_client import (
    COMPANY_TICKERS_URL,
    DEFAULT_EMAIL,
    EdgarClient,
    TokenBucketRateLimiter,
    build_user_agent,
)

# ---------------------------------------------------------------------------
# User-Agent
# ---------------------------------------------------------------------------


def test_build_user_agent_default(monkeypatch):
    monkeypatch.delenv("SEC_SCOUT_UA_EMAIL", raising=False)
    ua = build_user_agent()
    assert ua == f"Sibyl Research {DEFAULT_EMAIL}"


def test_build_user_agent_env_override(monkeypatch):
    monkeypatch.setenv("SEC_SCOUT_UA_EMAIL", "ops@example.com")
    ua = build_user_agent()
    assert ua == "Sibyl Research ops@example.com"


def test_build_user_agent_empty_falls_back(monkeypatch):
    monkeypatch.setenv("SEC_SCOUT_UA_EMAIL", "   ")
    ua = build_user_agent()
    assert ua == f"Sibyl Research {DEFAULT_EMAIL}"


def test_build_user_agent_explicit():
    assert build_user_agent("dro@example.org") == "Sibyl Research dro@example.org"


# ---------------------------------------------------------------------------
# Token-bucket limiter
# ---------------------------------------------------------------------------


def test_limiter_zero_rate_raises():
    with pytest.raises(ValueError):
        TokenBucketRateLimiter(rate=0.0)


def test_limiter_burst_immediate():
    async def go():
        lim = TokenBucketRateLimiter(rate=10.0, burst=5)
        start = time.monotonic()
        for _ in range(5):
            await lim.acquire()
        elapsed = time.monotonic() - start
        # 5 tokens should come from the initial burst with no waits.
        assert elapsed < 0.05

    asyncio.run(go())


def test_limiter_throttles_after_burst():
    async def go():
        lim = TokenBucketRateLimiter(rate=20.0, burst=2)
        start = time.monotonic()
        # First 2 immediate, next 2 should each wait ~0.05s.
        for _ in range(4):
            await lim.acquire()
        elapsed = time.monotonic() - start
        # >= ~0.1s for 2 extra tokens at 20/sec
        assert elapsed >= 0.08

    asyncio.run(go())


def test_limiter_refill():
    async def go():
        lim = TokenBucketRateLimiter(rate=100.0, burst=1)
        await lim.acquire()
        # Wait long enough for the bucket to refill.
        await asyncio.sleep(0.05)
        # Should not block; we're well past 1 token's worth of refill.
        start = time.monotonic()
        await lim.acquire()
        assert time.monotonic() - start < 0.02

    asyncio.run(go())


# ---------------------------------------------------------------------------
# EdgarClient — mock transport
# ---------------------------------------------------------------------------


def _transport(handler):
    return httpx.MockTransport(handler)


def test_edgar_client_sets_user_agent():
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["ua"] = request.headers.get("user-agent", "")
        return httpx.Response(200, json={"ok": True})

    async def go():
        async with EdgarClient(
            user_agent_email="qa@example.com", transport=_transport(handler)
        ) as client:
            resp = await client.get("https://www.sec.gov/anything.json")
            assert resp.status_code == 200

    asyncio.run(go())
    assert captured["ua"].startswith("Sibyl Research ")
    assert "qa@example.com" in captured["ua"]


def test_edgar_client_get_company_tickers():
    sample = {
        "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
        "1": {"cik_str": 789019, "ticker": "MSFT", "title": "Microsoft Corp."},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == httpx.URL(COMPANY_TICKERS_URL)
        return httpx.Response(200, json=sample)

    async def go():
        async with EdgarClient(transport=_transport(handler)) as client:
            m = await client.get_company_tickers()
            assert m["AAPL"] == "0000320193"
            assert m["MSFT"] == "0000789019"

    asyncio.run(go())


def test_edgar_client_get_submissions_pads_cik():
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(str(request.url))
        return httpx.Response(200, json={"filings": {"recent": {"form": ["8-K"]}}})

    async def go():
        async with EdgarClient(transport=_transport(handler)) as client:
            data = await client.get_submissions("320193")
            assert "filings" in data

    asyncio.run(go())
    assert "CIK0000320193.json" in captured[0]


def test_edgar_client_429_backoff():
    seen = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["count"] += 1
        if seen["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, text="rate limit")
        return httpx.Response(200, text="ok")

    async def go():
        async with EdgarClient(transport=_transport(handler)) as client:
            resp = await client.get("https://www.sec.gov/anything")
            assert resp.status_code == 200

    asyncio.run(go())
    assert seen["count"] == 2


def test_edgar_client_filing_document_path():
    captured: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(str(request.url))
        return httpx.Response(200, content=b"<html>ok</html>")

    async def go():
        async with EdgarClient(transport=_transport(handler)) as client:
            resp = await client.get_filing_document(
                cik="0000320193",
                accession="0000320193-24-000100",
                filename="aapl-20241230.htm",
            )
            assert resp.status_code == 200

    asyncio.run(go())
    assert "/Archives/edgar/data/320193/" in captured[0]
    # Accession must be compact (no dashes).
    assert "000032019324000100" in captured[0]
    assert "aapl-20241230.htm" in captured[0]
