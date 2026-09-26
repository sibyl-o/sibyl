"""The live FRED fallback in ``_wire_economics_macro`` keeps what it fetched (#2341).

``MacroFetcher`` builds its ``httpx.AsyncClient`` in ``__init__``, and a pooled
connection is bound to the loop that opened it. The factory fetched in one
``asyncio.run`` and closed the fetcher in a SECOND one. That close raised
``RuntimeError: Event loop is closed``, the ``except`` caught it BEFORE the
build/save loop, and every fetched series was discarded: nothing reached the plugin
and no parquet was saved, so every restart repeated it. The EMPTY warning then
blamed FRED ("returned no series").

Driven for real: a keep-alive HTTP/1.1 server stands in for FRED (a MockTransport
has no pool, so it cannot reproduce this), the REAL ``MacroFetcher`` and the REAL
``CryptoDataStore`` on an empty directory. Only the plugin is a recorder.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from sibyl.cli.factory import _wire_economics_macro
from sibyl.domains.crypto.data import macro_fetcher as macro_mod
from sibyl.domains.crypto.data.schema import MacroPoint
from sibyl.domains.crypto.data.store import CryptoDataStore

pytestmark = pytest.mark.enable_socket

OBSERVATIONS = [{"date": "2026-09-01", "value": "4.33"}, {"date": "2026-09-02", "value": "4.30"}]
#: A FAKE key literal: never a real one. Distinctive, so any log that carries it is found.
FAKE_KEY = "FAKEFREDKEY0000000000000000000000"


class _FredStub:
    """A keep-alive HTTP/1.1 server answering FRED's /fred/series/observations.

    ``statuses`` are answered in order, one per request (429 carries a tiny Retry-After);
    once they run out every request gets 200 with ``observations``.
    """

    def __init__(self, observations: list[dict[str, str]], statuses: list[int] | None = None):
        self.series_asked: list[str] = []
        pending = list(statuses or [])
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802 — the http.server hook name
                stub.series_asked.append(parse_qs(urlparse(self.path).query)["series_id"][0])
                status = pending.pop(0) if pending else 200
                raw = json.dumps({"observations": observations} if status == 200 else {}).encode()
                self.send_response(status)
                if status == 429:
                    self.send_header("Retry-After", "0.01")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _Plugin:
    def __init__(self) -> None:
        self.macro: dict[str, Any] | None = None

    def set_macro_data(self, macro: dict[str, Any]) -> None:
        self.macro = macro


def _wire(tmp_path) -> _Plugin:
    plugin = _Plugin()
    registry = SimpleNamespace(_plugins={"economics": plugin})
    config = SimpleNamespace(
        domains={"economics": SimpleNamespace(extra={"data_dir": str(tmp_path)})}
    )
    _wire_economics_macro(registry, config)  # type: ignore[arg-type]
    return plugin


@pytest.fixture
def fred(monkeypatch):
    """A stub FRED with two observations per series, and a key set."""
    stub = _FredStub(OBSERVATIONS)
    monkeypatch.setattr(macro_mod, "FRED_BASE", stub.base_url)
    monkeypatch.setenv("FRED_API_KEY", FAKE_KEY)
    try:
        yield stub
    finally:
        stub.close()


def test_a_fred_fetch_with_no_local_parquet_reaches_the_plugin_and_the_parquet(fred, tmp_path):
    """RED on main: the close in a second loop raised, and every fetched series was dropped."""
    plugin = _wire(tmp_path)

    assert fred.series_asked == list(macro_mod.MACRO_SERIES)
    assert plugin.macro is not None, "nothing reached the plugin"
    assert set(plugin.macro) == set(macro_mod.MACRO_SERIES)
    assert list(plugin.macro["DFF"]["value"]) == [4.33, 4.30]
    store = CryptoDataStore(str(tmp_path))
    for series_id in macro_mod.MACRO_SERIES:
        assert list(store.load_macro(series_id)["value"]) == [4.33, 4.30], series_id


def test_the_fetcher_is_closed_on_the_loop_that_fetched(fred, tmp_path, monkeypatch):
    """The mechanism itself, not only its symptom: ONE close, on the fetch's own loop. A
    second ``asyncio.run`` whose error was merely swallowed would keep the data and
    still close a pool across loops."""
    loops: dict[str, list[Any]] = {"fetch": [], "close": []}
    real_fetch_all, real_close = macro_mod.MacroFetcher.fetch_all, macro_mod.MacroFetcher.close

    async def fetch_all(self: Any, *a: Any, **k: Any) -> Any:
        loops["fetch"].append(asyncio.get_running_loop())
        return await real_fetch_all(self, *a, **k)

    async def close(self: Any) -> None:
        loops["close"].append(asyncio.get_running_loop())
        await real_close(self)

    monkeypatch.setattr(macro_mod.MacroFetcher, "fetch_all", fetch_all)
    monkeypatch.setattr(macro_mod.MacroFetcher, "close", close)
    _wire(tmp_path)
    assert len(loops["fetch"]) == 1
    assert loops["close"] == loops["fetch"], "closed on a different loop than it fetched on"


def test_a_failed_fetch_is_named_in_the_empty_warning(fred, tmp_path, monkeypatch, caplog):
    """RED on main: a fetch that RAISED was reported as FRED having "returned no series"."""
    closed: list[bool] = []
    real_close = macro_mod.MacroFetcher.close

    async def fetch_all(self: Any, *a: Any, **k: Any) -> Any:
        raise RuntimeError("FRED down")

    async def close(self: Any) -> None:
        closed.append(True)
        await real_close(self)

    monkeypatch.setattr(macro_mod.MacroFetcher, "fetch_all", fetch_all)
    monkeypatch.setattr(macro_mod.MacroFetcher, "close", close)
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
        plugin = _wire(tmp_path)
    empty = [r.getMessage() for r in caplog.records if "economics macro is EMPTY" in r.getMessage()]
    assert plugin.macro is None
    assert len(empty) == 1 and "FRED fetch FAILED (RuntimeError: FRED down)" in empty[0], empty
    assert "returned no series" not in empty[0]
    assert closed == [True], "the fetcher must still be closed when its fetch raises"


@pytest.mark.parametrize("error", [RuntimeError, ValueError])
def test_a_close_that_fails_never_costs_the_fetched_series(fred, tmp_path, monkeypatch, error):
    """The defect's own shape, from another cause: a failing close is cleanup, and the
    series are already in hand. It must not discard them, whatever the close raises
    (not only the RuntimeError of the cross-loop case: r1, M1)."""

    async def close(self: Any) -> None:
        raise error("close failed")

    monkeypatch.setattr(macro_mod.MacroFetcher, "close", close)
    plugin = _wire(tmp_path)
    assert plugin.macro is not None and set(plugin.macro) == set(macro_mod.MACRO_SERIES)
    assert list(CryptoDataStore(str(tmp_path)).load_macro("DFF")["value"]) == [4.33, 4.30]


def _no_record_carries_the_key(caplog) -> None:
    """Every captured record, at every level, message AND any formatted traceback."""
    assert FAKE_KEY not in caplog.text, "the FRED key reached a log"
    assert not any(FAKE_KEY in r.getMessage() for r in caplog.records)


def test_a_raising_fetch_logs_no_fred_key_and_still_names_the_failure(
    fred, tmp_path, monkeypatch, caplog
):
    """r1 [CODE]: FRED authenticates by QUERY PARAMETER, and an httpx error embeds the
    request URL. Neither the EMPTY reason nor any other record (message or traceback)
    may carry the key, and the reason still names the failure type."""
    url = f"{fred.base_url}/fred/series/observations?series_id=DFF&api_key={FAKE_KEY}"

    async def fetch_all(self: Any, *a: Any, **k: Any) -> Any:
        request = httpx.Request("GET", url)
        response = httpx.Response(500, request=request)
        raise httpx.HTTPStatusError(
            f"Server error '500 Internal Server Error' for url '{url}'",
            request=request,
            response=response,
        )

    monkeypatch.setattr(macro_mod.MacroFetcher, "fetch_all", fetch_all)
    with caplog.at_level(logging.DEBUG):
        plugin = _wire(tmp_path)
    _no_record_carries_the_key(caplog)
    empty = [r.getMessage() for r in caplog.records if "economics macro is EMPTY" in r.getMessage()]
    assert plugin.macro is None
    assert len(empty) == 1 and "FRED fetch FAILED (HTTPStatusError: " in empty[0], empty
    assert "api_key=<redacted>" in empty[0], "the message is kept, with the key scrubbed"


def test_real_fred_http_errors_log_no_fred_key(tmp_path, monkeypatch, caplog):
    """The same rule on the REAL request path: a 429 (the rate limiter logs its URL) and
    then a 500 per series (the fetcher logs the HTTPStatusError, which embeds the URL)."""
    stub = _FredStub(OBSERVATIONS, statuses=[429] + [500] * (len(macro_mod.MACRO_SERIES) + 1))
    monkeypatch.setattr(macro_mod, "FRED_BASE", stub.base_url)
    monkeypatch.setenv("FRED_API_KEY", FAKE_KEY)
    try:
        with caplog.at_level(logging.DEBUG):
            plugin = _wire(tmp_path)
    finally:
        stub.close()
    _no_record_carries_the_key(caplog)
    messages = [r.getMessage() for r in caplog.records]
    assert any("HTTP 429 rate limited" in m for m in messages), "the 429 path did not run"
    assert any("FRED fetch failed for" in m and "HTTPStatusError" in m for m in messages)
    assert plugin.macro is None


def test_one_series_that_cannot_be_saved_never_costs_the_others(
    fred, tmp_path, monkeypatch, caplog
):
    """r1 [CODE]: a save failure AFTER a successful fetch is not a failed FETCH, and it
    must not stop the series after it. The FIRST series fails, so every later one must
    survive it; the failed one is still used this run."""
    first = macro_mod.MACRO_SERIES[0]
    real_save = CryptoDataStore.save_macro

    def save_macro(self: Any, series_id: str, points: Any) -> int:
        if series_id == first:
            raise OSError("disk full")
        return real_save(self, series_id, points)

    monkeypatch.setattr(CryptoDataStore, "save_macro", save_macro)
    with caplog.at_level(logging.WARNING):
        plugin = _wire(tmp_path)
    assert plugin.macro is not None and set(plugin.macro) == set(macro_mod.MACRO_SERIES)
    store = CryptoDataStore(str(tmp_path))
    assert store.load_macro(first).empty
    for series_id in macro_mod.MACRO_SERIES[1:]:
        assert list(store.load_macro(series_id)["value"]) == [4.33, 4.30], series_id
    messages = [r.getMessage() for r in caplog.records]
    assert any(first in m and "OSError: disk full" in m for m in messages)
    assert not any("FAILED" in m for m in messages), "a save failure read as a failed fetch"


# ── CONTROLS: these pass before and after the fix ────────────────────────────────────


def test_control_a_present_local_parquet_is_used_and_fred_is_not_asked(fred, tmp_path):
    """The gmk path (every start since 09-20 loads from parquet): unchanged."""
    ts = datetime(2026, 9, 1, tzinfo=UTC)
    CryptoDataStore(str(tmp_path)).save_macro("DFF", [MacroPoint(timestamp=ts, value=4.33)])
    plugin = _wire(tmp_path)
    assert fred.series_asked == []
    assert plugin.macro is not None and list(plugin.macro) == ["DFF"]


def test_control_without_a_fred_key_fred_is_not_asked(fred, tmp_path, monkeypatch, caplog):
    monkeypatch.delenv("FRED_API_KEY")
    with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
        plugin = _wire(tmp_path)
    assert fred.series_asked == []
    assert plugin.macro is None
    assert any("FRED_API_KEY unset" in r.getMessage() for r in caplog.records)


def test_control_a_fetch_that_returns_nothing_is_still_reported_as_no_series(
    tmp_path, monkeypatch, caplog
):
    """The other direction of the reason: FRED answered, with no observations. That IS
    "returned no series", never a failure."""
    stub = _FredStub([])
    monkeypatch.setattr(macro_mod, "FRED_BASE", stub.base_url)
    monkeypatch.setenv("FRED_API_KEY", "test-key")
    try:
        with caplog.at_level(logging.WARNING, logger="sibyl.cli.factory"):
            plugin = _wire(tmp_path)
    finally:
        stub.close()
    empty = [r.getMessage() for r in caplog.records if "economics macro is EMPTY" in r.getMessage()]
    assert plugin.macro is None
    assert len(empty) == 1 and "FRED fetch returned no series" in empty[0], empty
    assert "FAILED" not in empty[0]
