"""ASGI middleware that bumps the per-section handler-error counter on
uncaught exceptions (audit R-P2-4).

This catches the **5xx-class** failures: a route handler raises and the
exception propagates past the FastAPI router. The complementary path —
exceptions that the handler caught internally via ``_safe_error()`` and
converted to a 200-with-empty-payload — is instrumented separately
inside :func:`sibyl.monitoring.portal_routes._safe_error` so both
flavours land in the same singleton counter.

Mounted on the FastAPI app from ``ops_dashboard._bg_app_factory`` BEFORE
the route handlers run (Starlette's ``add_middleware`` wraps in reverse
order, so registration order = innermost-to-outermost).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from sibyl.monitoring.handler_error_counter import (
    HandlerErrorCounter,
    get_counter,
    resolve_section,
)

logger = logging.getLogger(__name__)

# ASGI typing aliases — the third-party `asgiref` types are a pain to
# import as a single source of truth, so we mirror the shapes inline.
Scope = dict[str, Any]
Message = dict[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]


class HandlerErrorCountMiddleware:
    """ASGI middleware that increments the handler-error counter when a
    route raises uncaught.

    Pure passthrough on success — adds zero latency to the happy path.
    """

    def __init__(self, app: ASGIApp, *, counter: HandlerErrorCounter | None = None) -> None:
        self._app = app
        # Allow caller to inject a per-instance counter (used by tests);
        # production wiring uses the module-level singleton.
        self._counter = counter or get_counter()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self._app(scope, receive, send)
            return

        try:
            await self._app(scope, receive, send)
        except Exception:
            # Bump first, then re-raise — counter increment must not
            # depend on whether downstream error-handling middleware
            # eventually returns a response.
            section = resolve_section(scope.get("path", ""))
            self._counter.bump(section)
            logger.warning(
                "handler error bumped section=%s path=%s method=%s",
                section,
                scope.get("path"),
                scope.get("method"),
            )
            raise
