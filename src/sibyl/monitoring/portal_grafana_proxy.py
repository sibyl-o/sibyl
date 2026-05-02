"""Reverse proxy for Grafana behind the FastAPI ops portal (Phase F).

The Bloomberg-density ops portal at ``sibyl.oldham.io`` embeds Grafana
panels via ``<iframe src="/grafana/d-solo/…">``. Rather than ship a
second Cloudflare Tunnel for ``grafana.oldham.io``, we mount a small
``httpx``-backed reverse proxy under ``/grafana`` so the same tunnel +
Cloudflare Access policy protects both.

Why a sub-path proxy?
---------------------
* One Cloudflare tunnel, one Access application — fewer moving parts.
* Same-origin iframes — no third-party-cookie footguns.
* Works with Grafana's ``serve_from_sub_path = true`` (set in
  ``deploy/docker-compose.observability.yml``).

Usage
-----
The sibling agent owns ``ops_dashboard.py``; this module deliberately
exposes a callable so they can wire it in with a single line:

.. code-block:: python

    from sibyl.monitoring.portal_grafana_proxy import GrafanaProxyRouter

    app.include_router(GrafanaProxyRouter(), prefix="/grafana")

The router speaks every method Grafana cares about (GET/POST/PUT/
PATCH/DELETE/OPTIONS/HEAD) and streams responses through. WebSocket
upgrade is handled separately because FastAPI's ``WebSocket`` lives on
a different transport — see :func:`_proxy_websocket` below.

Design notes
------------
* We strip hop-by-hop headers (per RFC 7230 §6.1) on both directions.
* ``Authorization`` and ``Cookie`` are passed through unchanged so the
  operator's browser session against Grafana works.
* On upstream connection failure we return ``502 Bad Gateway`` (instead
  of the default 500) so Cloudflare/uptime probes can distinguish a
  tunnel mis-route from a Grafana crash.
* Trailing-slash handling: a request to ``/grafana`` redirects to
  ``/grafana/`` (handled by FastAPI's normal routing); a request to
  ``/grafana/`` proxies to ``http://localhost:3000/`` (the empty path
  is preserved as ``""``).

Note on annotations: this module deliberately AVOIDS
``from __future__ import annotations`` because FastAPI introspects
endpoint signatures at registration time. Stringised annotations
break that introspection — FastAPI then treats ``Request`` as a
query-parameter alias and every request returns 422.
"""

import logging
import os
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import APIRouter, Request, WebSocket
from fastapi.responses import StreamingResponse

from sibyl.monitoring.auth import Role

logger = logging.getLogger(__name__)

# Hop-by-hop headers (RFC 7230 §6.1) — must NOT be forwarded.
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

# Default upstream — overridable via env for dev / docker-compose.
DEFAULT_GRAFANA_URL = os.environ.get(
    "SIBYL_GRAFANA_INTERNAL_URL",
    "http://127.0.0.1:3000",
).rstrip("/")


def _filter_request_headers(raw: dict) -> dict:
    """Drop hop-by-hop and host headers before forwarding upstream.

    ``Host`` is dropped because httpx will set it correctly for the
    upstream URL; keeping the original value would leak the public
    hostname into Grafana, which then mis-renders deep-link URLs.
    """
    out: dict = {}
    for key, value in raw.items():
        lower = key.lower()
        if lower in _HOP_BY_HOP or lower == "host":
            continue
        out[key] = value
    return out


def _filter_response_headers(raw: list) -> list:
    """Drop hop-by-hop headers and Content-Length from upstream.

    Content-Length is removed because we re-stream the body and
    Starlette will set Content-Length / Transfer-Encoding itself; a
    stale value confuses some clients (notably Safari).
    """
    out: list = []
    for raw_key, raw_value in raw:
        lower = raw_key.decode("latin-1").lower()
        if lower in _HOP_BY_HOP or lower == "content-length":
            continue
        out.append((raw_key, raw_value))
    return out


async def _err_body(body: bytes) -> AsyncIterator[bytes]:
    """Tiny async iterator wrapping a single bytes payload — for error responses."""
    yield body


def GrafanaProxyRouter(  # noqa: N802 - factory returning APIRouter, capitalised by convention
    upstream_url: str | None = None,
    *,
    timeout_s: float = 30.0,
) -> APIRouter:
    """Build an :class:`fastapi.APIRouter` that proxies ``/{path}`` to Grafana.

    Parameters
    ----------
    upstream_url:
        Base URL of the Grafana instance — defaults to
        ``SIBYL_GRAFANA_INTERNAL_URL`` env var, then
        ``http://127.0.0.1:3000``.
    timeout_s:
        httpx timeout for upstream requests. Grafana's slowest endpoint
        is panel rendering; 30 s gives generous headroom.

    Returns
    -------
    fastapi.APIRouter
        Router with a single catch-all route. Mount it at ``/grafana``::

            app.include_router(GrafanaProxyRouter(), prefix="/grafana")

    Operator note
    -------------
    The sibling agent owns ``ops_dashboard.py``; the wiring above is
    deliberately the ONLY edit they need to make. Until that wiring
    lands, this module is dormant — importing it has no side effects.
    """
    base = (upstream_url or DEFAULT_GRAFANA_URL).rstrip("/")
    router = APIRouter()

    # One AsyncClient per router — reused across requests for connection
    # pooling. The lifespan is tied to the FastAPI app (it holds the
    # router); httpx cleans up sockets on GC.
    client = httpx.AsyncClient(
        base_url=base,
        timeout=timeout_s,
        follow_redirects=False,  # let the browser see Grafana's redirects
    )
    # Expose for tests + ad-hoc shutdown hooks.
    router.state_client = client  # type: ignore[attr-defined]

    async def _proxy(request: Request, path: str) -> StreamingResponse:
        """Forward ``request`` to ``base + /grafana/path`` and stream the response."""
        # Grafana runs with serve_from_sub_path=true + root_url=.../grafana/,
        # so it expects the /grafana/ prefix INSIDE its own URL routing too.
        # FastAPI's APIRouter prefix=/grafana strips that off before this
        # handler fires; we re-add it so Grafana's router matches and stops
        # issuing 301 redirects-to-itself (infinite loop seen 2026-04-25).
        upstream_path = f"/grafana/{path}" if path else "/grafana/"
        url = httpx.URL(upstream_path, params=dict(request.query_params))

        # Forward body as a stream — supports large dashboard JSON
        # uploads without buffering.
        body_stream = request.stream()

        headers = _filter_request_headers(dict(request.headers))

        try:
            req = client.build_request(
                method=request.method,
                url=url,
                headers=headers,
                content=body_stream,
            )
            upstream = await client.send(req, stream=True)
        except httpx.ConnectError as exc:
            logger.warning("grafana_proxy upstream connect failed: %s", exc)
            return StreamingResponse(
                _err_body(b'{"detail":"grafana upstream unreachable"}'),
                status_code=502,
                media_type="application/json",
            )
        except httpx.HTTPError as exc:  # timeout, protocol error, etc.
            logger.warning("grafana_proxy upstream http error: %s", exc)
            return StreamingResponse(
                _err_body(b'{"detail":"grafana upstream error"}'),
                status_code=502,
                media_type="application/json",
            )

        async def _iter_upstream() -> AsyncIterator[bytes]:
            try:
                # MockTransport (used in tests) populates ``_content``
                # eagerly, after which ``aiter_raw`` raises
                # ``StreamConsumed``. Detect that case and yield the
                # buffered body directly. Production ``httpcore`` always
                # leaves the stream un-consumed, so this branch is dead
                # in real use.
                if upstream.is_stream_consumed:
                    yield upstream.content
                    return
                async for chunk in upstream.aiter_raw():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(
            _iter_upstream(),
            status_code=upstream.status_code,
            headers={
                k.decode("latin-1"): v.decode("latin-1")
                for k, v in _filter_response_headers(upstream.headers.raw)
            },
        )

    # ------------------------------------------------------------------
    # Catch-all route. ``{path:path}`` matches everything including
    # slashes; the empty path matches the bare ``/grafana/`` root.
    # ------------------------------------------------------------------
    @router.api_route(
        "/{path:path}",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
        include_in_schema=False,
    )
    async def proxy_endpoint(
        request: Request,
        path: str,
    ) -> Any:  # StreamingResponse | Response (401)
        # Auth: cookie-based gate (audit 2026-05-02 W2 CRITICAL C2).
        # Iframes can't set custom headers, so Bearer doesn't work; but
        # the browser DOES carry the sibyl-api-key cookie that
        # settings.html mirrors from localStorage (the same pattern
        # WS proxy_websocket uses below). This adds a FastAPI-layer
        # auth so we're not relying solely on Cloudflare Access at the
        # edge — defense in depth. Headers and query params remain
        # accepted for cli/curl callers.
        from sibyl.monitoring.auth import Role, auth_enabled, resolve_role

        if auth_enabled():
            api_key = (
                request.headers.get("x-api-key")
                or request.query_params.get("api_key")
                or request.cookies.get("sibyl-api-key")
                or ""
            )
            role = resolve_role(api_key)
            if role is None or role < Role.ANALYST:
                from starlette.responses import Response

                # 401 with empty body so the browser shows Grafana's
                # native error rather than a JSON dump in the iframe.
                return Response(status_code=401)
        return await _proxy(request, path)

    # ------------------------------------------------------------------
    # WebSocket — Grafana Live (panel auto-refresh, alerting feed).
    # Hand-checked X-API-Key — Bearer middleware doesn't run on WS.
    # ------------------------------------------------------------------
    @router.websocket("/{path:path}")
    async def proxy_websocket(websocket: WebSocket, path: str) -> None:
        from sibyl.monitoring.auth import auth_enabled, resolve_role

        if auth_enabled():
            # Headers and query_params work for fetch() but the browser
            # iframe can't set custom headers on WebSocket handshakes.
            # Cookie travels automatically — settings.html mirrors the
            # localStorage api-key into a cookie of the same name so
            # Grafana Live (panel auto-refresh) actually authenticates.
            api_key = (
                websocket.headers.get("x-api-key")
                or websocket.query_params.get("api_key")
                or websocket.cookies.get("sibyl-api-key")
                or ""
            )
            role = resolve_role(api_key)
            if role is None or role < Role.ANALYST:
                await websocket.close(code=4401)
                return
        await _proxy_websocket(websocket, path, base)

    return router


async def _proxy_websocket(websocket: Any, path: str, base: str) -> None:
    """Bidirectional WebSocket bridge to Grafana.

    Implementation note: we use the ``websockets`` library rather than
    httpx (which doesn't ship a WS client). This is an optional dep —
    if it isn't installed we close the upstream WS with a 1011 ("server
    error") so the operator gets a clear error in the browser console.
    """
    try:
        import asyncio

        import websockets
    except ImportError:
        logger.warning("grafana_proxy websocket: websockets package unavailable")
        await websocket.close(code=1011)
        return

    # ws://host:port/path — convert from the http:// upstream base.
    scheme = "wss" if base.startswith("https") else "ws"
    host = base.split("://", 1)[1]
    upstream_url = f"{scheme}://{host}/{path}"

    # Forward Cookie + Authorization so Grafana session is preserved.
    headers_to_forward = []
    for key in ("cookie", "authorization"):
        v = websocket.headers.get(key)
        if v:
            headers_to_forward.append((key, v))

    await websocket.accept()
    try:
        async with websockets.connect(
            upstream_url,
            additional_headers=headers_to_forward,
            open_timeout=10,
        ) as upstream:

            async def client_to_upstream() -> None:
                try:
                    while True:
                        msg = await websocket.receive_text()
                        await upstream.send(msg)
                except Exception:  # noqa: BLE001 - tear down on any error
                    pass

            async def upstream_to_client() -> None:
                try:
                    async for msg in upstream:
                        if isinstance(msg, bytes):
                            await websocket.send_bytes(msg)
                        else:
                            await websocket.send_text(msg)
                except Exception:  # noqa: BLE001
                    pass

            await asyncio.gather(client_to_upstream(), upstream_to_client())
    except Exception as exc:  # noqa: BLE001
        logger.warning("grafana_proxy websocket upstream error: %s", exc)
    finally:
        try:
            await websocket.close()
        except Exception:  # noqa: BLE001 - already closed
            pass


__all__ = ["DEFAULT_GRAFANA_URL", "GrafanaProxyRouter"]
