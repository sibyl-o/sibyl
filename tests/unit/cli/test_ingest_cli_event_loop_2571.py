"""`sibyl ingest` must run an ingester's work and its close() in ONE event loop,
and the NFL odds CLI path must hand OddsIngester a real DB handle (#2571).

THE DEFECT (gmk, 2026-10-10 .. 10-15): 124 of 124 ``sibyl-ingest-odds`` runs
died with ``RuntimeError: Event loop is closed``. ``ingest_cli`` ran
``asyncio.run(ingester.ingest(...))`` and then, in a ``finally``,
``asyncio.run(ingester.close())``. The ``httpx.AsyncClient`` pooled a
keep-alive connection bound to the FIRST loop; ``aclose()`` on the second loop
touched the dead one and raised. And even a run that survived stored nothing:
the CLI built ``OddsIngester(config=config)`` with ``db=None``, so
``_store_odds_rows`` returned without writing (``odds_history`` max
``captured_at`` = 2026-09-08 12:00Z on gmk).

These tests use a REAL keep-alive ``httpx.AsyncClient`` against a local
HTTP/1.1 server, so the closed-loop failure is the library's own, not a mock's.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from sibyl.cli import ingest_cli

# Loopback only: the local HTTP/1.1 server below binds 127.0.0.1.
pytestmark = pytest.mark.enable_socket

_BULK_ODDS = [
    {
        "id": "evt-kc-buf",
        "sport_key": "americanfootball_nfl",
        "commence_time": "2026-10-19T00:20:00Z",
        "home_team": "Kansas City Chiefs",
        "away_team": "Buffalo Bills",
        "bookmakers": [
            {
                "key": "draftkings",
                "last_update": "2026-10-15T12:00:00Z",
                "markets": [
                    {
                        "key": "spreads",
                        "outcomes": [
                            {"name": "Kansas City Chiefs", "price": -110, "point": -2.5},
                            {"name": "Buffalo Bills", "price": -110, "point": 2.5},
                        ],
                    },
                    {
                        "key": "totals",
                        "outcomes": [
                            {"name": "Over", "price": -105, "point": 47.5},
                            {"name": "Under", "price": -115, "point": 47.5},
                        ],
                    },
                ],
            }
        ],
    }
]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive: the pooled connection outlives the request

    def do_GET(self) -> None:  # noqa: N802 - stdlib name
        body = json.dumps(_BULK_ODDS).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("x-requests-remaining", "19000")
        self.send_header("x-requests-used", "1000")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def local_server() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class _FakeNflDb:
    """Captures the calls OddsIngester / QBRIngester make on ``NFLDatabase``."""

    instances: list[_FakeNflDb] = []

    def __init__(self, config: Any = None) -> None:
        self.config = config
        self.executed: list[tuple[str, Any]] = []
        self.closed = False
        _FakeNflDb.instances.append(self)

    def execute(self, query: str, params: Any = None) -> None:
        assert not self.closed, "execute() on a DB handle the CLI already closed"
        self.executed.append((query, params))

    def fetch_one(self, query: str, params: Any = None) -> tuple[str] | None:
        assert not self.closed, "fetch_one() on a DB handle the CLI already closed"
        return ("2026_07_BUF_KC",)

    def close(self) -> None:
        _EVENTS.append("db.close")
        self.closed = True


# One ordered log shared by the fake DB and the recording ingester, so a test can
# assert that the DB handle closes AFTER the work and after the ingester's close().
_EVENTS: list[str] = []

# What the patched ``NFLDatabaseConfig.from_env`` returns: the CLI must hand THIS
# object to ``NFLDatabase`` (a bare ``NFLDatabase()`` falls back to default config,
# localhost / password "", which cannot reach gmk's docker PG).
_DB_CONFIG_SENTINEL = object()


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> type[_FakeNflDb]:
    import sibyl.domains.nfl.db as nfl_db

    _FakeNflDb.instances = []
    _EVENTS.clear()
    monkeypatch.setattr(nfl_db, "NFLDatabase", _FakeNflDb)
    monkeypatch.setattr(
        nfl_db.NFLDatabaseConfig, "from_env", classmethod(lambda cls: _DB_CONFIG_SENTINEL)
    )
    return _FakeNflDb


class _LoopBoundIngester:
    """An ingester whose work uses a REAL keep-alive client, and whose close()
    asserts it runs on the loop that did the work."""

    instances: list[_LoopBoundIngester] = []
    base_url = ""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.db = kwargs.get("db")
        self._client: httpx.AsyncClient | None = None
        self.work_loop: asyncio.AbstractEventLoop | None = None
        self.close_loop: asyncio.AbstractEventLoop | None = None
        _LoopBoundIngester.instances.append(self)

    async def _work(self) -> int:
        self.work_loop = asyncio.get_running_loop()
        self._client = httpx.AsyncClient()
        resp = await self._client.get(f"{_LoopBoundIngester.base_url}/x")
        resp.raise_for_status()
        return 1

    async def ingest(self, *args: Any, **kwargs: Any) -> int:
        return await self._work()

    async def backfill(self, *args: Any, **kwargs: Any) -> int:
        return await self._work()

    async def close(self) -> None:
        self.close_loop = asyncio.get_running_loop()
        assert self.close_loop is self.work_loop, "close() ran on a different loop than ingest()"
        assert self._client is not None
        await self._client.aclose()


def _run_ingest(domain: str, source: str, **overrides: Any) -> None:
    kwargs: dict[str, Any] = {
        "domain": domain,
        "source": source,
        "season": 2026,
        "week": 7,
        "seasons": None,
        "start_season": None,
        "end_season": None,
        "backfill": False,
        "tickers": None,
        "lookback_days": 5,
        "include_boxscores": False,
        "include_statcast": False,
    }
    kwargs.update(overrides)
    ingest_cli.ingest_impl(**kwargs)


def _patch_odds(monkeypatch: pytest.MonkeyPatch, base_url: str) -> list[Any]:
    """Point the REAL OddsIngester at the local server; return built ingesters."""
    from sibyl.domains.nfl.ingestion import odds_ingest
    from sibyl.monitoring.opportunities.odds_budget import OddsBudget

    monkeypatch.setenv("ODDS_API_KEY", "test-key")
    monkeypatch.setattr(
        odds_ingest.OddsConfig,
        "from_env",
        classmethod(lambda cls: cls(api_key="test-key", base_url=base_url)),
    )
    monkeypatch.setattr(OddsBudget, "from_env", classmethod(lambda cls: cls(persist_path=None)))

    built: list[Any] = []
    real_cls = odds_ingest.OddsIngester

    class _Recording(real_cls):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            built.append(self)

    monkeypatch.setattr(odds_ingest, "OddsIngester", _Recording)
    return built


def test_odds_cli_ingest_and_close_share_one_loop(
    monkeypatch: pytest.MonkeyPatch, local_server: str, fake_db: type[_FakeNflDb]
) -> None:
    """The real OddsIngester + real keep-alive client: close must not hit a dead loop."""
    built = _patch_odds(monkeypatch, local_server)

    _run_ingest("nfl", "odds")  # raised RuntimeError("Event loop is closed") pre-fix

    assert len(built) == 1
    assert built[0]._client is None, "close() did not run to completion"


def test_odds_cli_builds_ingester_with_db_and_stores_rows(
    monkeypatch: pytest.MonkeyPatch, local_server: str, fake_db: type[_FakeNflDb]
) -> None:
    """The CLI-built OddsIngester carries a DB handle, and one run reaches
    ``_store_odds_rows`` with the bulk response's rows (1 event x 1 book x 2 markets)."""
    built = _patch_odds(monkeypatch, local_server)
    stored: list[list[dict[str, Any]]] = []

    from sibyl.domains.nfl.ingestion import odds_ingest

    orig = odds_ingest.OddsIngester._store_odds_rows

    def _spy(self: Any, rows: list[dict[str, Any]]) -> None:
        stored.append(list(rows))
        orig(self, rows)

    monkeypatch.setattr(odds_ingest.OddsIngester, "_store_odds_rows", _spy)

    _run_ingest("nfl", "odds")

    assert len(built) == 1
    assert built[0].db is not None, "CLI built OddsIngester with db=None"
    assert len(fake_db.instances) == 1
    db = fake_db.instances[0]
    assert built[0].db is db
    assert [len(r) for r in stored] == [2]
    inserts = [p for q, p in db.executed if "INSERT INTO odds_history" in q]
    assert len(inserts) == 2
    assert {p["market_type"] for p in inserts} == {"spreads", "totals"}
    assert {p["game_id"] for p in inserts} == {"2026_07_BUF_KC"}
    assert {p["bookmaker"] for p in inserts} == {"draftkings"}
    assert db.closed, "the CLI must close the DB handle it opened"


@pytest.mark.parametrize(
    ("domain", "source", "target", "overrides"),
    [
        ("nfl", "scores", "sibyl.domains.nfl.ingestion.scores_ingest.ScoresIngester", {}),
        ("nfl", "qbr", "sibyl.domains.nfl.ingestion.qbr_ingest.QBRIngester", {}),
        (
            "nfl",
            "qbr",
            "sibyl.domains.nfl.ingestion.qbr_ingest.QBRIngester",
            {"backfill": True, "start_season": 2025, "end_season": 2025},
        ),
        (
            "equities",
            "prices",
            "sibyl.domains.equities.ingestion.EquityIngestion",
            {"tickers": "AAPL"},
        ),
    ],
    ids=["nfl-scores", "nfl-qbr", "nfl-qbr-backfill", "equities"],
)
def test_every_split_loop_site_closes_on_the_work_loop(
    monkeypatch: pytest.MonkeyPatch,
    local_server: str,
    fake_db: type[_FakeNflDb],
    domain: str,
    source: str,
    target: str,
    overrides: dict[str, Any],
) -> None:
    _LoopBoundIngester.instances = []
    _LoopBoundIngester.base_url = local_server
    monkeypatch.setattr(target, _LoopBoundIngester)

    _run_ingest(domain, source, **overrides)

    assert len(_LoopBoundIngester.instances) == 1
    ing = _LoopBoundIngester.instances[0]
    assert ing.work_loop is not None
    assert ing.close_loop is ing.work_loop


def test_qbr_weekly_cli_passes_a_db(
    monkeypatch: pytest.MonkeyPatch, local_server: str, fake_db: type[_FakeNflDb]
) -> None:
    """The weekly QBR path stores via the same NFLDatabase handle its backfill uses."""
    _LoopBoundIngester.instances = []
    _LoopBoundIngester.base_url = local_server
    monkeypatch.setattr("sibyl.domains.nfl.ingestion.qbr_ingest.QBRIngester", _LoopBoundIngester)

    _run_ingest("nfl", "qbr")

    ing = _LoopBoundIngester.instances[0]
    assert ing.db is not None
    assert ing.db is fake_db.instances[0]
    assert fake_db.instances[0].closed


# --------------------------------------------------------------------------
# Fold: pins that kill the verifier's surviving mutants (M1-M4).
# --------------------------------------------------------------------------


class _Boom(Exception):
    pass


def test_run_then_close_closes_on_the_work_loop_when_work_raises() -> None:
    """M1: an exception from work() must still run close() on the SAME loop, and re-raise."""
    seen: dict[str, Any] = {}

    async def work() -> int:
        seen["work_loop"] = asyncio.get_running_loop()
        raise _Boom("work failed")

    async def close() -> None:
        seen["close_loop"] = asyncio.get_running_loop()

    with pytest.raises(_Boom, match="work failed"):
        ingest_cli._run_then_close(work, close)

    assert "close_loop" in seen, "close() did not run after work() raised"
    assert seen["close_loop"] is seen["work_loop"]


def test_run_then_close_returns_the_work_result() -> None:
    """M2: the helper returns exactly what work() returned."""
    sentinel = object()
    closed: list[bool] = []

    async def work() -> object:
        return sentinel

    async def close() -> None:
        closed.append(True)

    assert ingest_cli._run_then_close(work, close) is sentinel
    assert closed == [True]


_RESULT = 4242


class _ArgRecorder:
    """Records the exact arguments each ingester entry point receives."""

    instances: list[_ArgRecorder] = []
    work_error: BaseException | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.db = kwargs.get("db")
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.closed = False
        _ArgRecorder.instances.append(self)

    async def _record(self, name: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> int:
        self.calls.append((name, args, kwargs))
        _EVENTS.append("work")
        if _ArgRecorder.work_error is not None:
            raise _ArgRecorder.work_error
        return _RESULT

    async def ingest(self, *args: Any, **kwargs: Any) -> int:
        return await self._record("ingest", args, kwargs)

    async def backfill(self, *args: Any, **kwargs: Any) -> int:
        return await self._record("backfill", args, kwargs)

    async def close(self) -> None:
        _EVENTS.append("ingester.close")
        self.closed = True


class _PrintRecorder:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def print(self, *args: Any, **kwargs: Any) -> None:
        self.lines.append(" ".join(str(a) for a in args))


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> _PrintRecorder:
    _ArgRecorder.instances = []
    _ArgRecorder.work_error = None
    printed = _PrintRecorder()
    monkeypatch.setattr(ingest_cli, "console", printed)
    return printed


def _patch_odds_recorder(monkeypatch: pytest.MonkeyPatch) -> None:
    from sibyl.domains.nfl.ingestion import odds_ingest

    monkeypatch.setenv("ODDS_API_KEY", "test-key")
    monkeypatch.setattr(
        odds_ingest.OddsConfig,
        "from_env",
        classmethod(lambda cls: cls(api_key="test-key")),
    )
    monkeypatch.setattr(odds_ingest, "OddsIngester", _ArgRecorder)


@pytest.mark.parametrize(
    ("source", "target", "overrides", "expected_call", "expected_line"),
    [
        (
            "odds",
            None,
            {},
            ("ingest", (), {"season": 2026, "week": 7}),
            f"[green]Done.[/] {_RESULT} records processed.",
        ),
        (
            "scores",
            "sibyl.domains.nfl.ingestion.scores_ingest.ScoresIngester",
            {},
            ("ingest", (), {"season": 2026, "week": 7}),
            f"[green]Done.[/] {_RESULT} records processed.",
        ),
        (
            "qbr",
            "sibyl.domains.nfl.ingestion.qbr_ingest.QBRIngester",
            {},
            ("ingest", (), {"season": 2026, "week": 7}),
            f"[green]Done.[/] {_RESULT} records processed.",
        ),
        (
            "qbr",
            "sibyl.domains.nfl.ingestion.qbr_ingest.QBRIngester",
            {"backfill": True, "start_season": 2019, "end_season": 2023},
            ("backfill", (2019, 2023), {}),
            f"[green]Done.[/] {_RESULT} QBR records backfilled.",
        ),
    ],
    ids=["nfl-odds", "nfl-scores", "nfl-qbr", "nfl-qbr-backfill"],
)
def test_nfl_sites_forward_exact_arguments_and_print_the_work_result(
    monkeypatch: pytest.MonkeyPatch,
    fake_db: type[_FakeNflDb],
    recorder: _PrintRecorder,
    source: str,
    target: str | None,
    overrides: dict[str, Any],
    expected_call: tuple[str, tuple[Any, ...], dict[str, Any]],
    expected_line: str,
) -> None:
    """M2/M3: each site forwards its arguments unchanged (season=2026 != week=7, so a
    swap is visible) and the printed count is the work's own result."""
    if target is None:
        _patch_odds_recorder(monkeypatch)
    else:
        monkeypatch.setattr(target, _ArgRecorder)

    _run_ingest("nfl", source, **overrides)

    assert len(_ArgRecorder.instances) == 1
    ing = _ArgRecorder.instances[0]
    assert ing.calls == [expected_call]
    assert ing.closed
    assert expected_line in recorder.lines


def test_equities_forwards_source_tickers_and_lookback_days(
    monkeypatch: pytest.MonkeyPatch, recorder: _PrintRecorder
) -> None:
    """M4: lookback_days reaches EquityIngestion.ingest (a non-default 37, not 1100)."""
    monkeypatch.setattr("sibyl.domains.equities.ingestion.EquityIngestion", _ArgRecorder)

    _run_ingest("equities", "prices", tickers="aapl, msft", lookback_days=37)

    assert len(_ArgRecorder.instances) == 1
    ing = _ArgRecorder.instances[0]
    assert ing.calls == [
        ("ingest", ("prices",), {"tickers": ["AAPL", "MSFT"], "lookback_days": 37})
    ]
    assert ing.closed


def test_odds_db_handle_closed_when_ingest_raises(
    monkeypatch: pytest.MonkeyPatch, fake_db: type[_FakeNflDb], recorder: _PrintRecorder
) -> None:
    """The odds path closes both the ingester and the DB handle it opened when ingest raises."""
    _patch_odds_recorder(monkeypatch)
    _ArgRecorder.work_error = _Boom("ingest failed")

    with pytest.raises(_Boom, match="ingest failed"):
        _run_ingest("nfl", "odds")

    assert len(fake_db.instances) == 1
    assert fake_db.instances[0].closed, "odds DB handle leaked when ingest raised"
    assert _ArgRecorder.instances[0].closed
    assert _ArgRecorder.instances[0].db is fake_db.instances[0]


# --------------------------------------------------------------------------
# Fold 2: pins for the first panel's surviving mutants (C1, C2, C3).
# --------------------------------------------------------------------------

_DB_SITES = [
    pytest.param("odds", None, {}, id="nfl-odds"),
    pytest.param("qbr", "sibyl.domains.nfl.ingestion.qbr_ingest.QBRIngester", {}, id="nfl-qbr"),
    pytest.param(
        "qbr",
        "sibyl.domains.nfl.ingestion.qbr_ingest.QBRIngester",
        {"backfill": True, "start_season": 2019, "end_season": 2023},
        id="nfl-qbr-backfill",
    ),
]


def _patch_db_site(monkeypatch: pytest.MonkeyPatch, target: str | None) -> None:
    if target is None:
        _patch_odds_recorder(monkeypatch)
    else:
        monkeypatch.setattr(target, _ArgRecorder)


@pytest.mark.parametrize(("source", "target", "overrides"), _DB_SITES)
def test_db_sites_build_nfl_database_from_env_config(
    monkeypatch: pytest.MonkeyPatch,
    fake_db: type[_FakeNflDb],
    recorder: _PrintRecorder,
    source: str,
    target: str | None,
    overrides: dict[str, Any],
) -> None:
    """C1: the handle is built from ``NFLDatabaseConfig.from_env()``, not a default
    ``NFLDatabase()`` (which would aim at localhost with an empty password)."""
    _patch_db_site(monkeypatch, target)

    _run_ingest("nfl", source, **overrides)

    assert len(fake_db.instances) == 1
    assert fake_db.instances[0].config is _DB_CONFIG_SENTINEL
    assert _ArgRecorder.instances[0].db is fake_db.instances[0]


@pytest.mark.parametrize(
    "work_error",
    [
        pytest.param(None, id="success"),
        pytest.param(_Boom("work failed"), id="Exception"),
        pytest.param(KeyboardInterrupt(), id="KeyboardInterrupt"),
        pytest.param(SystemExit(3), id="SystemExit"),
    ],
)
@pytest.mark.parametrize(("source", "target", "overrides"), _DB_SITES)
def test_db_sites_close_the_db_after_the_work_on_every_path(
    monkeypatch: pytest.MonkeyPatch,
    fake_db: type[_FakeNflDb],
    recorder: _PrintRecorder,
    source: str,
    target: str | None,
    overrides: dict[str, Any],
    work_error: BaseException | None,
) -> None:
    """C2/C3: the DB handle closes exactly once, AFTER the work and after the
    ingester's close(), on success and when the work raises (including the
    BaseExceptions a Ctrl-C or ``sys.exit`` produce); the work's error propagates."""
    _patch_db_site(monkeypatch, target)
    _ArgRecorder.work_error = work_error

    if work_error is None:
        _run_ingest("nfl", source, **overrides)
    else:
        with pytest.raises(type(work_error)) as exc_info:
            _run_ingest("nfl", source, **overrides)
        assert exc_info.value is work_error

    assert _EVENTS == ["work", "ingester.close", "db.close"]
    assert fake_db.instances[0].closed
    assert _ArgRecorder.instances[0].closed


@pytest.mark.parametrize(
    "work_error",
    [
        pytest.param(KeyboardInterrupt(), id="KeyboardInterrupt"),
        pytest.param(SystemExit(3), id="SystemExit"),
        pytest.param(asyncio.CancelledError(), id="CancelledError"),
    ],
)
def test_run_then_close_closes_on_base_exceptions(work_error: BaseException) -> None:
    """C3 (Grok's mutant): an ``except Exception`` cleanup skips close() on Ctrl-C,
    ``sys.exit`` and cancellation. close() must run to completion, across a real
    suspension, on the work loop, and the BaseException must propagate unchanged."""
    log: list[str] = []
    loops: dict[str, asyncio.AbstractEventLoop] = {}

    async def work() -> int:
        loops["work"] = asyncio.get_running_loop()
        log.append("work")
        raise work_error

    async def close() -> None:
        loops["close"] = asyncio.get_running_loop()
        log.append("close_start")
        await asyncio.sleep(0)
        log.append("close_done")

    with pytest.raises(type(work_error)) as exc_info:
        ingest_cli._run_then_close(work, close)

    assert exc_info.value is work_error
    assert log == ["work", "close_start", "close_done"]
    assert loops["close"] is loops["work"]


class _CloseError(Exception):
    pass


def test_run_then_close_does_not_suppress_a_close_error_after_success() -> None:
    """C3 (MUT-D): a close() failure after successful work is raised, not swallowed
    into a normal return of the work's result."""

    async def work() -> int:
        return _RESULT

    async def close() -> None:
        raise _CloseError("close failed")

    with pytest.raises(_CloseError, match="close failed"):
        ingest_cli._run_then_close(work, close)


def test_run_then_close_when_work_and_close_both_raise() -> None:
    """C3: both errors reach the traceback. Python's try/finally semantics (the
    same shape origin/main had with ``finally: asyncio.run(x.close())``): the
    close() error is raised and the work's error is kept as its ``__context__``
    ("During handling of the above exception..."), so neither is lost and the
    exit is non-zero. A ``suppress`` around close() would hide the close error."""
    work_err = _Boom("work failed")

    async def work() -> int:
        raise work_err

    async def close() -> None:
        raise _CloseError("close failed")

    with pytest.raises(_CloseError, match="close failed") as exc_info:
        ingest_cli._run_then_close(work, close)

    assert exc_info.value.__context__ is work_err
