"""Tests for FMPExtendedFetcher — sector-PE memoization.

`/sectors-pe-ratio` is a market-wide endpoint (no symbol), so it must be
fetched once per run, not once per ticker (it was hit 439× on the prod
universe before the hoist).
"""

from __future__ import annotations

import pytest

from sibyl.domains.equities.data.fmp_extended_fetcher import FMPExtendedFetcher


@pytest.mark.asyncio
async def test_sector_pe_fetched_once_across_tickers():
    fetcher = FMPExtendedFetcher(api_key="x")
    calls: list[str] = []

    async def fake_get(path: str, **params):
        calls.append(path)
        if path == "/sectors-pe-ratio":
            return [{"sector": "Technology", "pe": 30.0}]
        return []

    fetcher._get = fake_get  # type: ignore[method-assign]
    try:
        for t in ("AAPL", "MSFT", "NVDA"):
            await fetcher.fetch(t)
    finally:
        await fetcher.close()

    # Hit exactly once despite three fetch() calls.
    assert calls.count("/sectors-pe-ratio") == 1
    # The per-ticker endpoints still fire per ticker.
    assert calls.count("/insider-trading") == 3


@pytest.mark.asyncio
async def test_sector_pe_retries_until_first_success():
    """A transient empty result on the first ticker must not poison the run."""
    fetcher = FMPExtendedFetcher(api_key="x")
    calls: list[str] = []
    state = {"n": 0}

    async def fake_get(path: str, **params):
        calls.append(path)
        if path == "/sectors-pe-ratio":
            state["n"] += 1
            return [] if state["n"] == 1 else [{"sector": "Tech", "pe": 30.0}]
        return []

    fetcher._get = fake_get  # type: ignore[method-assign]
    try:
        for t in ("AAPL", "MSFT", "NVDA"):
            await fetcher.fetch(t)
    finally:
        await fetcher.close()

    # First call returned [] (not cached) → retried on the 2nd ticker, then
    # cached → 2 total, not 3.
    assert calls.count("/sectors-pe-ratio") == 2
