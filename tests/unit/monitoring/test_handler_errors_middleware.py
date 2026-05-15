"""Unit tests for HandlerErrorCountMiddleware (audit R-P2-4).

Verifies the ASGI middleware bumps the per-section counter on uncaught
exceptions and is a transparent passthrough on success.
"""

from __future__ import annotations

from typing import Any

import pytest

from sibyl.monitoring.handler_error_counter import HandlerErrorCounter
from sibyl.monitoring.middleware.handler_errors import HandlerErrorCountMiddleware


def _make_scope(path: str = "/api/portal/halts/active") -> dict[str, Any]:
    """Minimal ASGI HTTP scope sufficient for middleware testing."""
    return {
        "type": "http",
        "path": path,
        "method": "GET",
        "headers": [],
    }


async def _noop_receive() -> dict[str, Any]:  # pragma: no cover - never invoked
    return {"type": "http.disconnect"}


async def _noop_send(_message: dict[str, Any]) -> None:  # pragma: no cover
    return None


class TestHandlerErrorCountMiddleware:
    """The middleware is the uncaught-exception path. The
    caught-and-swallowed path is covered separately by the
    ``_safe_error`` instrumentation tests."""

    @pytest.mark.asyncio
    async def test_passthrough_on_success(self) -> None:
        counter = HandlerErrorCounter()

        async def app(_scope, _receive, _send):
            return None  # success — no exception

        mw = HandlerErrorCountMiddleware(app, counter=counter)
        await mw(_make_scope(), _noop_receive, _noop_send)
        # No bump on the happy path.
        assert counter.errors_in_window("live") == 0

    @pytest.mark.asyncio
    async def test_bump_on_uncaught_exception(self) -> None:
        counter = HandlerErrorCounter()

        async def app(_scope, _receive, _send):
            raise RuntimeError("boom")

        mw = HandlerErrorCountMiddleware(app, counter=counter)
        # Middleware must re-raise so downstream error handling still
        # produces a 5xx response.
        with pytest.raises(RuntimeError, match="boom"):
            await mw(_make_scope("/api/portal/risk/series"), _noop_receive, _noop_send)
        assert counter.errors_in_window("risk") == 1
        # Other sections untouched.
        assert counter.errors_in_window("live") == 0

    @pytest.mark.asyncio
    async def test_section_resolved_from_path(self) -> None:
        counter = HandlerErrorCounter()

        async def app(_scope, _receive, _send):
            raise ValueError("test")

        mw = HandlerErrorCountMiddleware(app, counter=counter)
        # festina prefix — bump should land in "festina" bucket.
        with pytest.raises(ValueError):
            await mw(_make_scope("/api/festina/details"), _noop_receive, _noop_send)
        assert counter.errors_in_window("festina") == 1

    @pytest.mark.asyncio
    async def test_non_http_scope_is_passthrough(self) -> None:
        """Lifespan / websocket scopes must not trigger counter bumps,
        even if the inner app raises during startup."""
        counter = HandlerErrorCounter()

        async def app(_scope, _receive, _send):
            raise RuntimeError("lifespan error")

        mw = HandlerErrorCountMiddleware(app, counter=counter)
        scope = {"type": "lifespan"}
        # The exception still propagates (we don't suppress non-http
        # errors), but the counter is not bumped because we have no
        # section context for non-http scopes.
        with pytest.raises(RuntimeError):
            await mw(scope, _noop_receive, _noop_send)
        # Counter is empty across all sections.
        rows = counter.snapshot()
        assert all(r["errors_1h"] == 0 for r in rows)

    @pytest.mark.asyncio
    async def test_unknown_path_bumps_unknown_bucket(self) -> None:
        """A path that doesn't match any prefix lands in the 'unknown'
        bucket so the bump is visible (not silently dropped)."""
        counter = HandlerErrorCounter()

        async def app(_scope, _receive, _send):
            raise RuntimeError("boom")

        mw = HandlerErrorCountMiddleware(app, counter=counter)
        with pytest.raises(RuntimeError):
            await mw(_make_scope("/some/non-portal/path"), _noop_receive, _noop_send)
        assert counter.errors_in_window("unknown") == 1
