"""The cohort daemons' live IO against a REAL local HTTP server (#2338).

``scripts/run_{nfl,mlb,nhl}_cohort_shadow.py`` build ONE Kalshi client at startup and scan
once per cycle. The client's ``httpx.AsyncClient`` pools connections, and a pooled
connection is bound to the event loop that opened it. The scripts used to wrap each scan in
``asyncio.run``: a new loop per cycle, closed on exit. When Kalshi dropped an idle pooled
connection BETWEEN cycles, the next cycle's pool tried to close it through the dead loop,
and raised ``RuntimeError: Event loop is closed``. The scanner caught that per series, so
the first series of every cycle (``KXNFLGAME``, the one with every game market) came back
empty. That is gmk's journal: one "Failed to search series KXNFLGAME" per cycle since the
restart, 39 of them.

WHY A REAL SERVER. ``httpx.MockTransport`` has no connection pool, so it cannot hold a
connection across loops, and the bug does not exist there. The server below is plain
``http.server`` on 127.0.0.1 speaking HTTP/1.1 keep-alive. ``drop_idle()`` shuts the idle
sockets down between cycles, while no loop runs, which is what Kalshi's idle timeout does.
Dropping them WITHIN a cycle does not reproduce the bug: the running loop sees the EOF and
closes the transport itself. Nothing touches the network.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

pytestmark = pytest.mark.enable_socket

ROOT = Path(__file__).resolve().parents[3]

#: One real game per domain: the event and BOTH of its contracts (a binary game lists two).
GAMES = {
    "nfl": ("KXNFLGAME", "KXNFLGAME-26SEP27LARSEA", ("SEA", "LAR")),
    "mlb": ("KXMLBGAME", "KXMLBGAME-26SEP271410LAAMIN", ("MIN", "LAA")),
    "nhl": ("KXNHLGAME", "KXNHLGAME-26OCT07BOSTOR", ("TOR", "BOS")),
}


class _KalshiStub:
    """A keep-alive HTTP/1.1 server answering /events and /markets for one game."""

    def __init__(self, series: str, event: str, teams: tuple[str, ...]) -> None:
        self.requests: list[tuple[str, str]] = []
        self._socks: set[socket.socket] = set()
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802 — the http.server hook name
                stub._socks.add(self.connection)
                url = urlparse(self.path)
                q = parse_qs(url.query)
                key = (q.get("series_ticker") or q.get("event_ticker") or [""])[0]
                stub.requests.append((url.path.rsplit("/", 1)[-1], key))
                if url.path.endswith("/events"):
                    events = [{"event_ticker": event}] if key == series else []
                    body: dict[str, Any] = {"events": events, "cursor": ""}
                elif url.path.endswith("/markets"):
                    markets = [
                        {"ticker": f"{event}-{t}", "event_ticker": event, "status": "active",
                         "yes_bid_dollars": "0.4000", "yes_ask_dollars": "0.4200",
                         "last_price_dollars": "0.4100", "yes_bid_size_fp": "10.00",
                         "yes_ask_size_fp": "10.00", "volume_fp": "100.00",
                         "open_interest_fp": "50.00"}
                        for t in teams
                    ]  # fmt: skip
                    body = {"markets": markets, "cursor": ""}
                else:
                    body = {}
                raw = json.dumps(body).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(raw)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/trade-api/v2"

    def drop_idle(self) -> None:
        """Between cycles, while no loop runs: drop every idle keep-alive connection."""
        for sock in list(self._socks):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        self._socks.clear()

    def close(self) -> None:
        self.drop_idle()
        self._server.shutdown()
        self._server.server_close()


def _load_script(domain: str) -> Any:
    path = ROOT / "scripts" / f"run_{domain}_cohort_shadow.py"
    spec = importlib.util.spec_from_file_location(f"_cohort_live_io_{domain}", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def live_io(monkeypatch, request):
    """(script module, the stub server, the domain) with the script's REAL Kalshi client
    pointed at the stub. Only the auth, the DB and the feature extractor are faked; the
    client, its pool, the scanner and the parser are real."""
    domain = request.param
    series, event, teams = GAMES[domain]
    stub = _KalshiStub(series, event, teams)

    import sibyl.db
    import sibyl.exchanges.kalshi.auth as kalshi_auth
    import sibyl.exchanges.kalshi.client as kalshi_client

    monkeypatch.setattr(kalshi_client, "PROD_BASE_URL", stub.base_url)
    monkeypatch.setattr(
        kalshi_auth.KalshiAuth,
        "from_env",
        classmethod(lambda cls: type("_Auth", (), {"sign": lambda self, m, p: {}})()),
    )
    monkeypatch.setattr(sibyl.db, "get_db", lambda *a, **k: object())
    extractor_mod = importlib.import_module(f"sibyl.domains.{domain}.features.extractor")
    extractor_cls = f"{domain.upper()}FeatureExtractor"
    monkeypatch.setattr(extractor_mod, extractor_cls, lambda *a, **k: object())
    try:
        yield _load_script(domain), stub, domain
    finally:
        stub.close()


@pytest.mark.parametrize("live_io", ["nfl", "mlb", "nhl"], indirect=True)
def test_every_cycle_reaches_kalshi_when_idle_connections_drop_between_cycles(live_io, caplog):
    """RED on main (#2338): cycles 2 and 3 lose their FIRST series (the game series) to
    `RuntimeError: Event loop is closed`. With one persistent loop per daemon, every cycle
    sends the same requests and nothing is logged."""
    mod, stub, domain = live_io
    scan = mod._build_live_io()[0]
    per_cycle = []
    with caplog.at_level(logging.WARNING):
        for cycle in range(3):
            if cycle:
                stub.drop_idle()
            before = len(stub.requests)
            scan()
            per_cycle.append(sorted(stub.requests[before:]))
    loop_errors = [
        r for r in caplog.records if r.exc_info and "Event loop is closed" in str(r.exc_info[1])
    ]
    assert not loop_errors, [r.getMessage() for r in loop_errors]
    assert per_cycle[0] == per_cycle[1] == per_cycle[2], per_cycle
    series = GAMES[domain][0]
    assert ("events", series) in per_cycle[2]  # the game series reached Kalshi on cycle 3


# ── shutdown: the client, then its loop, on the normal exit AND on SIGTERM ──────────────


class _RecordingClient:
    def __init__(self) -> None:
        self.closed_on: tuple[Any, bool] | None = None

    async def close(self) -> None:
        import asyncio

        loop = asyncio.get_running_loop()
        self.closed_on = (loop, loop.is_closed())


def test_persistent_loop_closes_the_client_on_its_own_loop_then_the_loop():
    from sibyl.domains.shared.cohort_live_io import PersistentLoop

    client = _RecordingClient()
    live = PersistentLoop(client)
    assert live.run(_answer()) == 42  # scans run on the persistent loop
    loop = live._loop
    live.close()
    assert client.closed_on == (loop, False)  # closed ON the loop, while it was still open
    assert live.closed and loop.is_closed()
    live.close()  # idempotent


async def _answer() -> int:
    return 42


@pytest.mark.parametrize("live_io", ["nfl", "mlb", "nhl"], indirect=True)
def test_the_live_io_close_shuts_the_real_client_and_its_loop(live_io):
    """The third element of `_build_live_io()` closes the REAL httpx client, then the loop."""
    mod, stub, _domain = live_io
    scan, _extract, close = mod._build_live_io()
    scan()
    live = close.__self__
    http = live._client._http
    assert not http.is_closed and not live.closed
    close()
    assert http.is_closed and live.closed


@pytest.mark.parametrize("raising", ["extractor", "scanner"])
@pytest.mark.parametrize("live_io", ["nfl", "mlb", "nhl"], indirect=True)
def test_a_constructor_that_raises_leaves_no_loop_behind(live_io, monkeypatch, raising):
    """#2338 r1 (GLM): the idle branch closes nothing, so everything that must be closed is
    built LAST. An extractor that cannot be built (no DB) leaves no loop AND no client; a
    scanner that cannot be built leaves no loop (the client it was handed never connected)."""
    import sibyl.domains.shared.cohort_live_io as live_io_mod
    import sibyl.exchanges.kalshi.client as kalshi_client

    mod, _stub, domain = live_io
    loops: list = []
    clients: list = []

    class _Loop(live_io_mod.PersistentLoop):
        def __init__(self, client: Any) -> None:
            super().__init__(client)
            loops.append(self)

    class _Client(kalshi_client.KalshiClient):
        def __init__(self, *a: Any, **k: Any) -> None:
            super().__init__(*a, **k)
            clients.append(self)

    def _cannot_build(*a: Any, **k: Any) -> Any:
        raise RuntimeError(f"no {raising} here")

    monkeypatch.setattr(live_io_mod, "PersistentLoop", _Loop)
    monkeypatch.setattr(kalshi_client, "KalshiClient", _Client)
    if raising == "extractor":
        target = importlib.import_module(f"sibyl.domains.{domain}.features.extractor")
        monkeypatch.setattr(target, f"{domain.upper()}FeatureExtractor", _cannot_build)
    else:
        target = importlib.import_module(f"sibyl.domains.{domain}.market_scanner")
        monkeypatch.setattr(target, f"{domain.upper()}MarketScanner", _cannot_build)
    try:
        scan, _extract, close = mod._build_live_io()
        assert scan() == []  # the daemon idles
        close()
        assert loops == [], "a loop was built before a constructor that can fail"
        if raising == "extractor":
            assert clients == [], "a client was built before the extractor"
    finally:
        for loop in loops:
            loop.close()


class _Daemon:
    def __init__(self, action: str) -> None:
        self.action = action

    def run_forever(self, *, max_cycles: int | None = None) -> None:
        if self.action == "sigterm":
            import os
            import signal
            import time

            os.kill(os.getpid(), signal.SIGTERM)  # what `systemctl stop` sends
            time.sleep(5)  # the handler interrupts this
            raise AssertionError("SIGTERM did not stop the daemon")


class _UnhandledSigterm(Exception):
    """Raised by the test's guard handler: run_daemon did NOT handle the SIGTERM."""


@pytest.fixture
def sigterm_guard():
    """Without this, a missing handler would let the default SIGTERM action kill pytest
    itself (no report at all). The guard turns that into a readable failure; run_daemon
    installs its own handler over it and restores it after."""
    import signal

    def _guard(signum, frame):
        raise _UnhandledSigterm

    previous = signal.signal(signal.SIGTERM, _guard)
    try:
        yield _guard
    finally:
        signal.signal(signal.SIGTERM, previous)


@pytest.mark.parametrize("action", ["return", "sigterm"])
def test_run_daemon_closes_on_the_normal_exit_and_on_sigterm(action, sigterm_guard):
    """The default SIGTERM action kills the process without running any `finally`. Under
    `run_daemon` it is a clean SystemExit(0), the live IO is closed, and the previous
    handler is restored."""
    import signal

    from sibyl.domains.shared.cohort_live_io import run_daemon

    closed: list[bool] = []
    before = signal.getsignal(signal.SIGTERM)
    if action == "return":
        run_daemon(_Daemon(action), max_cycles=1, close=lambda: closed.append(True))
    else:
        with pytest.raises(SystemExit) as exc:
            run_daemon(_Daemon(action), max_cycles=1, close=lambda: closed.append(True))
        assert exc.value.code == 0
    assert closed == [True]
    assert signal.getsignal(signal.SIGTERM) is before


@pytest.mark.parametrize("domain", ["nfl", "mlb", "nhl"])
def test_each_script_main_closes_its_live_io_through_run_daemon(monkeypatch, domain, sigterm_guard):
    """main() hands the daemon AND `_build_live_io`'s close to run_daemon: a SIGTERM during
    the daemon's run closes the live IO. Everything but the wiring is stubbed."""
    D = domain.upper()
    mod = _load_script(domain)
    closed: list[bool] = []
    monkeypatch.setattr(
        mod, "_build_live_io", lambda: (lambda: [], lambda *a: {}, lambda: closed.append(True))
    )
    cfg = type("_Cfg", (), {"decisions_path": "/dev/null", "base_signal": {}, "cycle_seconds": 1})()
    import sibyl.domains.shared.cohort_runner as cr

    monkeypatch.setattr(cr, "load_cohort_until_ready", lambda **k: (cfg, ["p"]))
    runner_mod = importlib.import_module(f"sibyl.domains.{domain}.cohort_shadow")
    monkeypatch.setattr(
        runner_mod, f"{D}CohortShadowRunner", lambda **k: type("_R", (), {"model_ids": ["m"]})()
    )
    daemon_mod = importlib.import_module(f"sibyl.domains.{domain}.cohort_shadow_daemon")
    monkeypatch.setattr(daemon_mod, f"{D}CohortShadowDaemon", lambda **k: _Daemon("sigterm"))
    with pytest.raises(SystemExit) as exc:
        mod.main(["--config", "/dev/null"])
    assert exc.value.code == 0
    assert closed == [True]


# ── #2338 bug 2: every game was dropped (the fields live in ``parsed.extra``) ────────────

#: Both contracts of the stub's game, with the parser's is_home for each.
BOTH_SLOTS = {
    "nfl": [("KXNFLGAME-26SEP27LARSEA-LAR", False), ("KXNFLGAME-26SEP27LARSEA-SEA", True)],
    "mlb": [("KXMLBGAME-26SEP271410LAAMIN-LAA", False), ("KXMLBGAME-26SEP271410LAAMIN-MIN", True)],
    "nhl": [("KXNHLGAME-26OCT07BOSTOR-BOS", False), ("KXNHLGAME-26OCT07BOSTOR-TOR", True)],
}
GAME = {
    "mlb": {"home_team": "MIN", "away_team": "LAA", "game_date": "2026-09-27", "season": 2026},
    # the NHL parser labels the 2026-27 season 2027: exactly what NHLModel reads
    "nhl": {"home_team": "TOR", "away_team": "BOS", "game_date": "2026-10-07", "season": 2027},
}


def _schedule(monkeypatch, result):
    """Stub the NFL schedule lookup the live model uses (no DB here)."""
    import sibyl.domains.nfl.season_week as season_week

    calls: list[tuple[str, str, Any]] = []

    def resolve(db, *, home_team, away_team, game_date):
        calls.append((home_team, away_team, game_date))
        return result

    monkeypatch.setattr(season_week, "resolve_season_week", resolve)
    return calls


def _week3(monkeypatch):
    from sibyl.domains.nfl.season_week import ScheduleAddress

    return _schedule(
        monkeypatch,
        ScheduleAddress(
            season=2026, week=3, home_team="SEA", away_team="LA", resolved_by="exact_day"
        ),
    )


@pytest.mark.parametrize("live_io", ["nfl", "mlb", "nhl"], indirect=True)
def test_every_cycle_returns_both_contracts_of_the_game(live_io, monkeypatch):
    """RED on main: ZERO rows, even on cycle 1. The scripts read home_team/away_team/season
    (nfl: week) as top-level attributes; ContractMetadata keeps them in ``extra`` and has no
    week, so getattr() returned "" and the filter dropped every game."""
    mod, stub, domain = live_io
    calls = _week3(monkeypatch) if domain == "nfl" else None
    scan = mod._build_live_io()[0]
    for cycle in range(3):
        if cycle:
            stub.drop_idle()
        rows = scan()
        assert sorted((r["contract_id"], r["is_home"]) for r in rows) == BOTH_SLOTS[domain], cycle
    if domain == "nfl":
        assert {(r["home_team"], r["away_team"], r["season"], r["week"]) for r in rows} == {
            ("SEA", "LA", 2026, 3)
        }
        # the schedule got the ticker's game in the DB's spelling (team_for_db: LAR -> LA)
        assert calls[0] == ("SEA", "LA", "2026-09-27")
    else:
        assert all(r["game"] == GAME[domain] for r in rows)


@pytest.mark.parametrize("live_io", ["nfl"], indirect=True)
def test_an_nfl_game_the_schedule_cannot_place_is_skipped_and_counted(live_io, monkeypatch, caplog):
    """Never guessed: an Unresolved address drops the row and is counted in the cycle log."""
    from sibyl.domains.nfl.season_week import Unresolved

    mod, _stub, _domain = live_io
    _schedule(monkeypatch, Unresolved.NOT_ON_SCHEDULE)
    with caplog.at_level(logging.INFO):
        assert mod._build_live_io()[0]() == []
    assert any("'unresolved:not_on_schedule': 2" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("live_io", "kept"), [("nfl", 0), ("nhl", 0), ("mlb", 2)], indirect=["live_io"]
)
def test_a_contract_without_is_home_is_skipped_where_the_cohort_orients(
    live_io, monkeypatch, caplog, kept
):
    """nfl/nhl orient on is_home, so a missing one is SKIPPED and COUNTED (stricter than
    NHLModel's default True). mlb deliberately does not orient until #2315, so it keeps the
    row and carries is_home=None."""
    mod, _stub, domain = live_io
    if domain == "nfl":
        _week3(monkeypatch)
    parser_mod = importlib.import_module(f"sibyl.domains.{domain}.parser")
    parser_cls = getattr(parser_mod, f"{domain.upper()}ContractParser")
    real_parse = parser_cls.parse

    def parse_without_is_home(self, ticker):
        meta = real_parse(self, ticker)
        if meta is not None:
            meta.extra.pop("is_home", None)
        return meta

    monkeypatch.setattr(parser_cls, "parse", parse_without_is_home)
    with caplog.at_level(logging.INFO):
        rows = mod._build_live_io()[0]()
    assert len(rows) == kept
    if kept:
        assert all(r["is_home"] is None for r in rows)
    else:
        assert any("'no_is_home': 2" in r.getMessage() for r in caplog.records)
