"""Tests for the crypto data rate limiter module."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock

import pytest

from sibyl.domains.crypto.data.rate_limiter import (
    RateLimiter,
    SyncRateLimiter,
    _BACKOFF_MULTIPLIER,
    _DEFAULT_RETRY_AFTER,
    _INITIAL_BACKOFF,
    _MAX_BACKOFF,
)


# ── Helpers ──────────────────────────────────────────────────────────


def _make_response(status_code: int = 200, headers: dict | None = None) -> MagicMock:
    """Create a mock httpx.Response."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.url = "https://example.com/test"
    return resp


# ── RateLimiter (async) ─────────────────────────────────────────────


class TestRateLimiter:
    """Tests for the async RateLimiter."""

    @pytest.mark.asyncio
    async def test_acquire_enforces_min_interval(self) -> None:
        """Consecutive acquires should be spaced by min_interval."""
        limiter = RateLimiter(requests_per_second=100, burst=5)
        # First acquire is immediate
        await limiter.acquire()
        t0 = time.monotonic()
        await limiter.acquire()
        elapsed = time.monotonic() - t0
        # At 100 rps, min_interval = 0.01s
        assert elapsed >= 0.005  # Allow some tolerance

    @pytest.mark.asyncio
    async def test_acquire_respects_burst_semaphore(self) -> None:
        """Burst parameter limits concurrency via semaphore."""
        limiter = RateLimiter(requests_per_second=1000, burst=2)
        # Should not deadlock — just verifying semaphore is used
        await limiter.acquire()
        await limiter.acquire()

    @pytest.mark.asyncio
    async def test_handle_response_200_returns_false(self) -> None:
        """Non-429 responses should return False (no retry needed)."""
        limiter = RateLimiter()
        resp = _make_response(200)
        result = await limiter.handle_response(resp)
        assert result is False

    @pytest.mark.asyncio
    async def test_handle_response_429_returns_true(self) -> None:
        """429 responses should return True (retry needed)."""
        limiter = RateLimiter()
        resp = _make_response(429)
        # Patch asyncio.sleep to avoid actual waiting
        original_sleep = asyncio.sleep

        sleep_called_with: list[float] = []

        async def mock_sleep(seconds: float) -> None:
            sleep_called_with.append(seconds)

        asyncio.sleep = mock_sleep  # type: ignore[assignment]
        try:
            result = await limiter.handle_response(resp)
            assert result is True
            assert len(sleep_called_with) == 1
            assert sleep_called_with[0] == _INITIAL_BACKOFF
        finally:
            asyncio.sleep = original_sleep

    @pytest.mark.asyncio
    async def test_handle_response_429_uses_retry_after_header(self) -> None:
        """429 with Retry-After header should use that value."""
        limiter = RateLimiter()
        resp = _make_response(429, headers={"retry-after": "7"})

        sleep_called_with: list[float] = []

        async def mock_sleep(seconds: float) -> None:
            sleep_called_with.append(seconds)

        original_sleep = asyncio.sleep
        asyncio.sleep = mock_sleep  # type: ignore[assignment]
        try:
            await limiter.handle_response(resp)
            assert sleep_called_with[0] == 7.0
        finally:
            asyncio.sleep = original_sleep

    @pytest.mark.asyncio
    async def test_handle_response_429_invalid_retry_after(self) -> None:
        """429 with unparseable Retry-After should use default."""
        limiter = RateLimiter()
        resp = _make_response(429, headers={"retry-after": "not-a-number"})

        sleep_called_with: list[float] = []

        async def mock_sleep(seconds: float) -> None:
            sleep_called_with.append(seconds)

        original_sleep = asyncio.sleep
        asyncio.sleep = mock_sleep  # type: ignore[assignment]
        try:
            await limiter.handle_response(resp)
            assert sleep_called_with[0] == _DEFAULT_RETRY_AFTER
        finally:
            asyncio.sleep = original_sleep

    @pytest.mark.asyncio
    async def test_exponential_backoff_escalation(self) -> None:
        """Consecutive 429s should escalate backoff exponentially."""
        limiter = RateLimiter()

        sleep_times: list[float] = []

        async def mock_sleep(seconds: float) -> None:
            sleep_times.append(seconds)

        original_sleep = asyncio.sleep
        asyncio.sleep = mock_sleep  # type: ignore[assignment]
        try:
            # No Retry-After header — uses internal backoff
            resp = _make_response(429)
            await limiter.handle_response(resp)
            await limiter.handle_response(resp)
            await limiter.handle_response(resp)

            assert sleep_times[0] == _INITIAL_BACKOFF
            assert sleep_times[1] == _INITIAL_BACKOFF * _BACKOFF_MULTIPLIER
            assert sleep_times[2] == _INITIAL_BACKOFF * _BACKOFF_MULTIPLIER**2
        finally:
            asyncio.sleep = original_sleep

    @pytest.mark.asyncio
    async def test_backoff_capped_at_max(self) -> None:
        """Backoff should never exceed _MAX_BACKOFF."""
        limiter = RateLimiter()

        sleep_times: list[float] = []

        async def mock_sleep(seconds: float) -> None:
            sleep_times.append(seconds)

        original_sleep = asyncio.sleep
        asyncio.sleep = mock_sleep  # type: ignore[assignment]
        try:
            resp = _make_response(429)
            # Drive backoff way past max
            for _ in range(20):
                await limiter.handle_response(resp)

            assert all(t <= _MAX_BACKOFF for t in sleep_times)
            # Last few should be exactly at max
            assert sleep_times[-1] == _MAX_BACKOFF
        finally:
            asyncio.sleep = original_sleep

    @pytest.mark.asyncio
    async def test_backoff_resets_on_success(self) -> None:
        """A successful response should reset backoff to initial."""
        limiter = RateLimiter()

        sleep_times: list[float] = []

        async def mock_sleep(seconds: float) -> None:
            sleep_times.append(seconds)

        original_sleep = asyncio.sleep
        asyncio.sleep = mock_sleep  # type: ignore[assignment]
        try:
            resp_429 = _make_response(429)
            resp_200 = _make_response(200)

            # Escalate backoff
            await limiter.handle_response(resp_429)
            await limiter.handle_response(resp_429)
            assert sleep_times[-1] == _INITIAL_BACKOFF * _BACKOFF_MULTIPLIER

            # Success resets
            await limiter.handle_response(resp_200)

            # Next 429 should start from initial again
            sleep_times.clear()
            await limiter.handle_response(resp_429)
            assert sleep_times[0] == _INITIAL_BACKOFF
        finally:
            asyncio.sleep = original_sleep

    @pytest.mark.asyncio
    async def test_non_429_error_codes_not_treated_as_rate_limit(self) -> None:
        """Status codes like 500, 403 should not trigger backoff."""
        limiter = RateLimiter()
        for code in [400, 403, 404, 500, 502, 503]:
            resp = _make_response(code)
            result = await limiter.handle_response(resp)
            assert result is False

    @pytest.mark.asyncio
    async def test_default_parameters(self) -> None:
        """Default RateLimiter should have sane defaults."""
        limiter = RateLimiter()
        assert limiter._min_interval == pytest.approx(0.1)  # 10 rps
        assert limiter._semaphore._value == 5

    @pytest.mark.asyncio
    async def test_custom_parameters(self) -> None:
        """Custom rps and burst should be respected."""
        limiter = RateLimiter(requests_per_second=5, burst=3)
        assert limiter._min_interval == pytest.approx(0.2)
        assert limiter._semaphore._value == 3

    @pytest.mark.asyncio
    async def test_parse_retry_after_empty(self) -> None:
        """Missing Retry-After header should return 0."""
        resp = _make_response(429, headers={})
        assert RateLimiter._parse_retry_after(resp) == 0.0

    @pytest.mark.asyncio
    async def test_parse_retry_after_numeric(self) -> None:
        """Numeric Retry-After should be parsed as float."""
        resp = _make_response(429, headers={"retry-after": "3.5"})
        assert RateLimiter._parse_retry_after(resp) == 3.5


# ── SyncRateLimiter ─────────────────────────────────────────────────


class TestSyncRateLimiter:
    """Tests for the synchronous SyncRateLimiter."""

    def test_acquire_enforces_min_interval(self) -> None:
        """Consecutive acquires should be spaced by min_interval."""
        limiter = SyncRateLimiter(requests_per_second=100)
        limiter.acquire()
        t0 = time.monotonic()
        limiter.acquire()
        elapsed = time.monotonic() - t0
        assert elapsed >= 0.005

    def test_handle_response_200_returns_false(self) -> None:
        """Non-429 responses return False."""
        limiter = SyncRateLimiter()
        resp = _make_response(200)
        result = limiter.handle_response(resp)
        assert result is False

    def test_handle_response_429_returns_true(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """429 responses return True after sleeping."""
        limiter = SyncRateLimiter()
        resp = _make_response(429)

        sleep_called: list[float] = []
        monkeypatch.setattr(time, "sleep", lambda s: sleep_called.append(s))

        result = limiter.handle_response(resp)
        assert result is True
        assert len(sleep_called) == 1
        assert sleep_called[0] == _INITIAL_BACKOFF

    def test_handle_response_429_uses_retry_after(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """429 with Retry-After header uses that value."""
        limiter = SyncRateLimiter()
        resp = _make_response(429, headers={"retry-after": "10"})

        sleep_called: list[float] = []
        monkeypatch.setattr(time, "sleep", lambda s: sleep_called.append(s))

        limiter.handle_response(resp)
        assert sleep_called[0] == 10.0

    def test_exponential_backoff(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Consecutive 429s escalate backoff."""
        limiter = SyncRateLimiter()
        resp = _make_response(429)

        sleep_times: list[float] = []
        monkeypatch.setattr(time, "sleep", lambda s: sleep_times.append(s))

        limiter.handle_response(resp)
        limiter.handle_response(resp)
        limiter.handle_response(resp)

        assert sleep_times[0] == _INITIAL_BACKOFF
        assert sleep_times[1] == _INITIAL_BACKOFF * _BACKOFF_MULTIPLIER
        assert sleep_times[2] == _INITIAL_BACKOFF * _BACKOFF_MULTIPLIER**2

    def test_backoff_capped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Backoff never exceeds max."""
        limiter = SyncRateLimiter()
        resp = _make_response(429)

        sleep_times: list[float] = []
        monkeypatch.setattr(time, "sleep", lambda s: sleep_times.append(s))

        for _ in range(20):
            limiter.handle_response(resp)

        assert all(t <= _MAX_BACKOFF for t in sleep_times)
        assert sleep_times[-1] == _MAX_BACKOFF

    def test_backoff_resets_on_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Success resets backoff."""
        limiter = SyncRateLimiter()

        sleep_times: list[float] = []
        monkeypatch.setattr(time, "sleep", lambda s: sleep_times.append(s))

        resp_429 = _make_response(429)
        resp_200 = _make_response(200)

        limiter.handle_response(resp_429)
        limiter.handle_response(resp_429)
        limiter.handle_response(resp_200)  # reset

        sleep_times.clear()
        limiter.handle_response(resp_429)
        assert sleep_times[0] == _INITIAL_BACKOFF

    def test_default_parameters(self) -> None:
        """Default SyncRateLimiter has sane defaults."""
        limiter = SyncRateLimiter()
        assert limiter._min_interval == pytest.approx(0.1)

    def test_custom_rps(self) -> None:
        """Custom rps is respected."""
        limiter = SyncRateLimiter(requests_per_second=5)
        assert limiter._min_interval == pytest.approx(0.2)
