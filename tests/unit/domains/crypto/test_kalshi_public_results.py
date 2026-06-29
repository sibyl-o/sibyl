"""Unit tests for the read-only PUBLIC Kalshi result fetcher (ADR-021 #44).

httpx is monkeypatched so the tests never touch the network. Verifies the
finalized-only gate, yes/no parsing, and that every non-authoritative response
(non-200, non-finalized, garbage result, error) collapses to ``None`` — the
caller's signal to SKIP rather than guess.
"""

from __future__ import annotations

import sys
import types

from sibyl.domains.crypto.data.kalshi_public_results import fetch_kalshi_public_results


class _Resp:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict:
        return self._payload


class _Client:
    def __init__(self, by_url) -> None:
        self._by_url = by_url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url: str):
        return self._by_url(url)


def _install_fake_httpx(monkeypatch, by_url) -> None:
    fake = types.ModuleType("httpx")
    fake.Client = lambda *a, **k: _Client(by_url)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "httpx", fake)


def test_finalized_results_parsed(monkeypatch) -> None:
    def by_url(url: str):
        if url.endswith("AAA"):
            return _Resp(200, {"market": {"status": "finalized", "result": "yes"}})
        if url.endswith("BBB"):
            return _Resp(200, {"market": {"status": "finalized", "result": "no"}})
        return _Resp(200, {"market": {"status": "active", "result": ""}})  # not finalized

    _install_fake_httpx(monkeypatch, by_url)
    out = fetch_kalshi_public_results(["AAA", "BBB", "CCC"])
    assert out == {"AAA": "yes", "BBB": "no", "CCC": None}


def test_non_200_and_garbage_collapse_to_none(monkeypatch) -> None:
    def by_url(url: str):
        if url.endswith("X404"):
            return _Resp(404, {})
        return _Resp(200, {"market": {"status": "finalized", "result": "maybe"}})  # bad result

    _install_fake_httpx(monkeypatch, by_url)
    out = fetch_kalshi_public_results(["X404", "XBAD"])
    assert out == {"X404": None, "XBAD": None}


def test_empty_input_no_client() -> None:
    assert fetch_kalshi_public_results([]) == {}
