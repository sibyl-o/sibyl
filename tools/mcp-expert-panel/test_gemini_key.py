"""The Gemini API key never travels in a URL and never reaches an error string (#2361).

`_gemini_respond` sent the key as `params={"key": …}`, and `check_frontier_models` built
`f"{url}?key={key}"`. httpx logs every request line, URL included, at INFO, so a caller
configuring INFO logging (a script importing the server) printed
`…:generateContent?key=<the key>` on every Gemini call. Both now send the key in the
`x-goog-api-key` header, and every error string `_gemini_respond` returns passes through
`_redact`. Holding httpx/httpcore at WARNING from import is a best-effort belt on top.

Network-free: server requests go through httpx.MockTransport; the model listing's
`urllib.request.urlopen` is stood in for.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import subprocess
import sys
import urllib.request

import check_frontier_models as cfm
import httpx
import pytest
import server

# Deliberately NOT shaped like a Google key (AIza + 35 chars), so no secret scanner flags it.
KEY = "fake-gemini-key-for-test-2361"
HERE = pathlib.Path(__file__).resolve().parent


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


def test_the_key_travels_exactly_once_and_only_in_its_header(monkeypatch):
    """Counted across the URL, every header value and the body: exactly one occurrence, and
    it is the `x-goog-api-key` header. Catches the key sent in BOTH header and URL."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _ok(request)

    _install(monkeypatch, handler)
    assert _respond() == "fine"
    (request,) = seen
    carriers = [str(request.url), *request.headers.values(), request.content.decode()]
    assert sum(c.count(KEY) for c in carriers) == 1
    assert request.headers["x-goog-api-key"] == KEY
    assert "key" not in request.url.params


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


def _error_json(request: httpx.Request) -> httpx.Response:
    return httpx.Response(400, json={"error": {"message": f"API key not valid: {KEY}"}})


def _unexpected(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"echo": {"key": KEY}})


def _transport_error(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"refused while sending key={KEY}", request=request)


def _no_text(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, json={"candidates": [{"content": {"parts": []}, "finishReason": f"BLOCKED {KEY}"}]}
    )


@pytest.mark.parametrize(
    ("handler", "source"),
    [
        pytest.param(_error_json, lambda: json.dumps(_error_json(None).json()), id="error-json"),
        pytest.param(_unexpected, lambda: json.dumps(_unexpected(None).json()), id="unexpected"),
        pytest.param(_transport_error, lambda: f"refused while sending key={KEY}", id="transport"),
        pytest.param(_no_text, lambda: json.dumps(_no_text(None).json()), id="no-text"),
    ],
)
def test_no_error_string_carries_the_key_whatever_its_source_echoes(monkeypatch, handler, source):
    """Every error branch, each with SOURCE text containing the key (a provider error message,
    an unexpected body, a transport exception, a finishReason). `_redact` removes it by
    construction, whatever the source echoes."""
    assert KEY in source(), "precondition: the source this branch quotes carries the key"
    _install(monkeypatch, handler)
    out = _respond()
    assert out.startswith("[ERROR]"), out
    assert KEY not in out
    assert "[REDACTED]" in out


def test_the_logging_belt_is_set_at_import_in_a_fresh_interpreter():
    """A subprocess that ONLY imports server.py: the belt is placed at import time, not by
    some other test or fixture in this process (order-independent)."""
    code = (
        "import logging, server; "
        "print(logging.getLogger('httpx').level, logging.getLogger('httpcore').level)"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=HERE, capture_output=True, text=True, check=True
    )
    assert out.stdout.split() == [str(logging.WARNING), str(logging.WARNING)]


class _FakeResponse:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def read(self) -> bytes:
        return json.dumps({"models": []}).encode()


def test_the_model_listing_sends_the_key_in_its_header_never_its_url(monkeypatch):
    """check_frontier_models' Gemini request, driven from its own provider table."""
    (gemini,) = [p for p in cfm._PROVIDERS if p[0] == "gemini"]
    _name, _env, url, auth = gemini[:4]
    sent: list[urllib.request.Request] = []

    def fake_urlopen(req, timeout=None):
        sent.append(req)
        return _FakeResponse()

    monkeypatch.setattr(cfm.urllib.request, "urlopen", fake_urlopen)
    assert cfm._fetch_models(url, KEY, auth) == []
    (req,) = sent
    assert "key=" not in req.full_url and KEY not in req.full_url
    headers = dict(req.header_items())
    assert headers.get("X-goog-api-key") == KEY
    assert sum(v.count(KEY) for v in [req.full_url, *headers.values()]) == 1


def test_redact_removes_the_url_encoded_form_too():
    """The test key above (and every real Gemini key: [A-Za-z0-9_-]) URL-encodes to ITSELF,
    so nothing else can see `_redact`'s encoded branch. A secret whose encoding differs pins
    it: both forms are removed from a text carrying each."""
    import urllib.parse

    secret = "k/+=y"
    encoded = urllib.parse.quote(secret, safe="")
    assert encoded != secret, "precondition: this secret has a distinct URL-encoded form"
    text = f"raw={secret} url=https://h/x?key={encoded}&a=1"
    out = server._redact(text, secret)
    assert secret not in out and encoded not in out
    assert out.count("[REDACTED]") == 2
