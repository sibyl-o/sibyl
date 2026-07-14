"""Unit tests for the read-only PUBLIC Kalshi result fetcher (ADR-021 #44).

httpx is monkeypatched so the tests never touch the network. Verifies the
finalized-only gate, yes/no parsing, and that every non-authoritative response
(non-200, non-finalized, garbage result, error) collapses to ``None`` — the
caller's signal to SKIP rather than guess.

P1b hardening (188-GET settlement burst transiently rate-limits): also verifies
bounded retry-with-backoff on RETRYABLE outcomes (429 / 5xx / network exception)
and the inter-request throttle, while confirming a genuinely NOT-finalized market
is never retried (that's a real state, not a transient failure).
"""

from __future__ import annotations

import sys
import types

from sibyl.domains.crypto.data import kalshi_public_results as kpr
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


def _install_fake_httpx_client(monkeypatch, client) -> None:
    """Install a fake ``httpx`` module whose ``Client(...)`` returns ``client``
    directly (``client`` implements the context-manager protocol itself)."""
    fake = types.ModuleType("httpx")
    fake.Client = lambda *a, **k: client  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "httpx", fake)


def _no_sleep(monkeypatch) -> list[float]:
    """Patch the module's ``time.sleep`` to a no-op recorder; return the log."""
    sleeps: list[float] = []
    monkeypatch.setattr(kpr.time, "sleep", lambda s: sleeps.append(s))
    return sleeps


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


class _FlakyClient:
    """200-finalized only on the Nth attempt per ticker; earlier attempts 429."""

    def __init__(self, succeed_on: int = 2) -> None:
        self.calls: dict[str, int] = {}
        self._succeed_on = succeed_on

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url: str):
        self.calls[url] = self.calls.get(url, 0) + 1
        if self.calls[url] < self._succeed_on:
            return _Resp(429, {})
        return _Resp(200, {"market": {"status": "finalized", "result": "yes"}})


class _CountingClient:
    """Returns a fixed response every call; counts calls."""

    def __init__(self, resp_factory) -> None:
        self._resp_factory = resp_factory
        self.call_count = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url: str):
        self.call_count += 1
        return self._resp_factory()


class _RaisingThenOkClient:
    """Raises a network exception on the first N calls, then returns 200."""

    def __init__(self, fail_calls: int = 1) -> None:
        self.call_count = 0
        self._fail_calls = fail_calls

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url: str):
        self.call_count += 1
        if self.call_count <= self._fail_calls:
            raise ConnectionError("transient network failure")
        return _Resp(200, {"market": {"status": "finalized", "result": "no"}})


def test_transient_429_is_retried_then_resolves(monkeypatch) -> None:
    # a bracket that 429s once then finalizes must resolve to "yes", not None
    sleeps = _no_sleep(monkeypatch)
    client = _FlakyClient(succeed_on=2)
    _install_fake_httpx_client(monkeypatch, client)

    out = fetch_kalshi_public_results(["AAA"], max_retries=3, throttle_s=0.15)

    assert out == {"AAA": "yes"}
    assert list(client.calls.values()) == [2]  # 429 then 200 — exactly one retry
    assert sleeps == [0.15]  # one backoff sleep: throttle_s * 2**0


def test_persistent_non_finalized_stays_none(monkeypatch) -> None:
    # status=active forever -> None even with retries available (never guesses)
    sleeps = _no_sleep(monkeypatch)
    client = _CountingClient(lambda: _Resp(200, {"market": {"status": "active", "result": ""}}))
    _install_fake_httpx_client(monkeypatch, client)

    out = fetch_kalshi_public_results(["AAA"], max_retries=3, throttle_s=0.15)

    assert out == {"AAA": None}
    assert client.call_count == 1  # not-finalized is a real state — no retry
    assert sleeps == []  # no backoff triggered


def test_persistent_429_exhausts_retries_then_none(monkeypatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    client = _CountingClient(lambda: _Resp(429, {}))
    _install_fake_httpx_client(monkeypatch, client)

    out = fetch_kalshi_public_results(["AAA"], max_retries=3, throttle_s=0.1)

    assert out == {"AAA": None}
    assert client.call_count == 4  # initial attempt + 3 retries, then give up
    assert sleeps == [0.1, 0.2, 0.4]  # exponential backoff: throttle_s * 2**attempt


def test_persistent_5xx_exhausts_retries_then_none(monkeypatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    client = _CountingClient(lambda: _Resp(503, {}))
    _install_fake_httpx_client(monkeypatch, client)

    out = fetch_kalshi_public_results(["AAA"], max_retries=2, throttle_s=0.05)

    assert out == {"AAA": None}
    assert client.call_count == 3  # initial + 2 retries
    assert sleeps == [0.05, 0.1]


def test_network_exception_is_retried_then_resolves(monkeypatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    client = _RaisingThenOkClient(fail_calls=1)
    _install_fake_httpx_client(monkeypatch, client)

    out = fetch_kalshi_public_results(["AAA"], max_retries=3, throttle_s=0.05)

    assert out == {"AAA": "no"}
    assert client.call_count == 2
    assert sleeps == [0.05]


def test_404_is_not_retried(monkeypatch) -> None:
    sleeps = _no_sleep(monkeypatch)
    client = _CountingClient(lambda: _Resp(404, {}))
    _install_fake_httpx_client(monkeypatch, client)

    out = fetch_kalshi_public_results(["AAA"], max_retries=3, throttle_s=0.1)

    assert out == {"AAA": None}
    assert client.call_count == 1  # 404 is not retryable
    assert sleeps == []


def test_throttle_between_requests_is_applied(monkeypatch) -> None:
    # assert time.sleep(throttle_s) is called between contracts (record calls)
    sleeps = _no_sleep(monkeypatch)

    def by_url(url: str):
        return _Resp(200, {"market": {"status": "finalized", "result": "yes"}})

    _install_fake_httpx(monkeypatch, by_url)

    out = fetch_kalshi_public_results(["AAA", "BBB", "CCC"], throttle_s=0.15)

    assert out == {"AAA": "yes", "BBB": "yes", "CCC": "yes"}
    # exactly 2 throttle sleeps for 3 contracts — paced BETWEEN requests, not
    # after the last one, and none of these came from retries (all succeeded
    # on the first attempt).
    assert sleeps == [0.15, 0.15]
