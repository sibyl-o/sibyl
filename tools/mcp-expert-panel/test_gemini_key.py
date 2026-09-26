"""The Gemini API key never travels in a URL, so no HTTP log or error text can carry it (#2361).

`_gemini_respond` sent the key as `params={"key": …}`. httpx logs every request URL at
INFO, so a caller that configures INFO logging (a script importing the server) printed
`…:generateContent?key=<the key>` on every Gemini call. The key now goes in the
`x-goog-api-key` header, and the server holds httpx/httpcore at WARNING from import.

Network-free: the requests go through httpx.MockTransport.
"""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
import server

# Deliberately NOT shaped like a Google key (AIza + 35 chars), so no secret scanner flags it.
KEY = "fake-gemini-key-for-test-2361"


def _install(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient

    def factory(**kw):
        kw.pop("transport", None)
        return real(transport=transport, **kw)

    monkeypatch.setattr(server.httpx, "AsyncClient", factory)


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "fine"}]}}]})


@pytest.fixture(autouse=True)
def _key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", KEY)


def _respond() -> str:
    return asyncio.run(server._gemini_respond("sys", "hi", model="gemini-test", effort=""))


def test_the_key_travels_in_the_header_never_in_the_url(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok(request)

    _install(monkeypatch, handler)
    assert _respond() == "fine"
    (request,) = seen
    assert KEY not in str(request.url)
    assert "key" not in request.url.params
    assert request.headers["x-goog-api-key"] == KEY


def test_no_log_record_carries_the_key_even_with_httpx_forced_to_info(monkeypatch, caplog):
    """The worst case for the URL: a caller turns httpx itself up to INFO, so its
    `HTTP Request: POST <url>` line is emitted. The URL holds no key, so no record does."""
    _install(monkeypatch, _ok)
    with caplog.at_level(logging.INFO, logger="httpx"), caplog.at_level(logging.INFO):
        assert _respond() == "fine"
    assert any("HTTP Request" in r.getMessage() for r in caplog.records), (
        "precondition: httpx logged the request line, so this test can see a leak"
    )
    assert not [r for r in caplog.records if KEY in r.getMessage()]


def test_an_error_that_quotes_the_url_carries_no_key(monkeypatch):
    """httpx errors can embed the request URL (an HTTPStatusError's text does). With the
    key in the header, the error text the leg returns cannot carry it."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    _install(monkeypatch, handler)
    out = _respond()
    assert out.startswith("[ERROR] Gemini")
    assert "generateContent" in out  # precondition: the URL IS quoted in the error
    assert KEY not in out


def test_the_server_holds_httpx_and_httpcore_at_warning():
    """The belt: an importing process that configures INFO logging does not get httpx's
    per-request INFO lines at all (the #2354 pattern)."""
    for name in ("httpx", "httpcore"):
        assert logging.getLogger(name).level == logging.WARNING, name
