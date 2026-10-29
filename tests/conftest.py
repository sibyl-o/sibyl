"""Root conftest — sets test-mode defaults before any test imports.

SIBYL_TEST_MODE=1 reduces XGBoost hyperparameters (n_estimators=10, max_depth=3)
so trainer tests verify code paths in seconds instead of minutes.

Native thread pools (OpenMP / OpenBLAS / MKL / NumExpr) are forced to a single
thread to stop XGBoost/sklearn oversubscription from crashing pytest-xdist
workers — see the thread-cap block below for why this is assignment, not
setdefault.

Override SIBYL_TEST_MODE with: SIBYL_TEST_MODE=0 uv run pytest ... -n0
"""

import atexit
import logging
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import structlog
from _pytest.logging import LogCaptureHandler

os.environ.setdefault("SIBYL_TEST_MODE", "1")
os.environ.setdefault("SIBYL_AUTH_DISABLED", "1")

# ---------------------------------------------------------------------------
# DX IPC isolation, part 1 of 2 (#2249) — see `_isolate_dx_ipc` below for the
# incident. This half runs at conftest IMPORT time, which is earlier than any
# fixture, and puts the redirect in the ENVIRONMENT, which is the only channel
# that survives fork/exec.
#
# Both matter. A function-scoped fixture is not active during collection or
# inside a session/module-scoped fixture, and `PYTEST_CURRENT_TEST` is unset in
# those phases too. And monkeypatching cannot reach a child process: 135 test
# files import `subprocess`, and `tests/unit/test_sibyl_main.py` runs
# `python -m sibyl ...` — a child that inherits PYTEST_CURRENT_TEST but has no
# pytest in sys.modules and none of the parent's patches, so before this it
# would have resolved the production IPC path and run `cleanup_stale()` on it.
#
# `DXBridge` consults this var ONLY when the default it resolved is the
# production path, so the per-test redirect below still wins in-process; and it
# treats the var's presence as "this is a test process", so an explicit
# production path is refused in a child too.
# The sentinel file is what makes the redirect PROVABLE rather than merely
# claimed: DXBridge honours the variable only when this file is present, so a
# leaked SIBYL_IPC_TEST_DIR in a production environment cannot silently divert a
# real write into a dead temp directory — it falls through to the production
# path and the seal refuses it loudly instead. Assignment, not setdefault: this
# session owns its own directory, and a value inherited from an outer process
# would point at a directory this session does not control.
_DX_IPC_TEST_DIR = tempfile.mkdtemp(prefix="sibyl-dx-pytest-")
(pathlib.Path(_DX_IPC_TEST_DIR) / ".sibyl-pytest-isolation").write_text("1")
os.environ["SIBYL_IPC_TEST_DIR"] = _DX_IPC_TEST_DIR
atexit.register(shutil.rmtree, _DX_IPC_TEST_DIR, True)

# Force every native thread pool to one thread — *assignment, not setdefault*.
# The unit suite runs under pytest-xdist `-n 4` (pyproject addopts), and the
# dispatch-worker environment that invokes `just pre-push` exports
# OMP_NUM_THREADS=8 / OPENBLAS_NUM_THREADS=8 / MKL_NUM_THREADS=8 /
# NUMEXPR_MAX_THREADS=8. With setdefault those pre-set values won, so each of the
# 4 workers ran XGBoost/sklearn fits at 8 threads = 32 threads on 8 cores; the
# oversubscription crashed xdist workers (execnet IOError) non-deterministically
# — a different model-fitting learning test went red each run. The controller
# sets these before xdist spawns workers, so the workers inherit the capped env.
# TEST_MODE models are tiny, so single-threaded fits are also faster here.
for _thread_var in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "NUMEXPR_MAX_THREADS",
    "VECLIB_MAXIMUM_THREADS",
):
    os.environ[_thread_var] = "1"


# External-service credentials that gate *network* dispatch. The unit suite runs
# with `--disable-socket`, so any of these present in the ambient environment
# (a developer's shell, or a CI runner's /etc/sibyl/env) can route code down a
# real-network branch that the socket guard then blocks — a deterministic,
# env-dependent failure that masquerades as a flake. The canonical case: a real
# FINNHUB_API_KEY routed equities `_ingest_fundamentals` to the Finnhub HTTP path
# instead of the documented FMP fallback (it "passed in isolation" only when an
# addopts override dropped --disable-socket and the live API answered).
#
# This list is deliberately scoped to *external* data / broker / LLM API
# credentials. Internal infra (DB_PASSWORD, SIBYL_DASHBOARD_*, SIBYL_AUTH_*) is
# intentionally NOT scrubbed — auth/db/dashboard unit tests read those.
_EXTERNAL_CREDENTIAL_ENV_VARS = frozenset(
    {
        # Equities / macro data providers
        "FINNHUB_API_KEY",
        "FMP_API_KEY",
        "POLYGON_API_KEY",
        "FRED_API_KEY",
        "BLS_API_KEY",
        "UNUSUAL_WHALES_API_KEY",
        "UW_API_KEY",
        "ODDS_API_KEY",
        # Crypto data
        "COINMETRICS_API_KEY",
        "CRYPTOQUANT_API_KEY",
        "DATALASTIC_API_KEY",
        "CRYPTOCOMPARE_API_KEY",  # crypto news/sentiment (#1435 leak class)
        # Brokers / exchanges
        "ALPACA_API_KEY",
        "ALPACA_API_SECRET",
        "ALPACA_SECRET_KEY",
        "APCA_API_SECRET_KEY",
        "KRAKEN_API_KEY",
        "KRAKEN_API_SECRET",
        "BYBIT_API_KEY",
        "BYBIT_API_SECRET",
        "KALSHI_PRIVATE_KEY",
        "KALSHI_KEY_ID",
        "POLYMARKET_API_KEY",
        "POLYMARKET_API_SECRET",
        "POLYMARKET_PASSPHRASE",
        "POLYMARKET_ADDRESS",
        "PUBLIC_API_SECRET",
        "PUBLIC_ACCOUNT_ID",
        # LLMs
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        # Notifications (Slack / Telegram bots dispatch real network calls too)
        "SLACK_BOT_TOKEN",
        "SLACK_APP_TOKEN",
        "SLACK_SIGNING_SECRET",
        "SLACK_WEBHOOK_URL",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_USER_ID",
        "SIBYL_TELEGRAM_USER_ID",  # telegram_sender._resolve_chat_id reads this too
    }
)


# File-based credential fallbacks bypass the env scrub above. A resolver that,
# on a cache miss, falls back to reading a config file (e.g.
# ``telegram_sender._resolve_token`` → ``~/.openclaw/openclaw.json``, PR #674)
# re-imports the very credential we just deleted from the env — because that
# file is present on the self-hosted runners even when the env var is not. The
# 2026-06-03 red-main: ``test_returns_error_when_token_missing`` deleted
# ``TELEGRAM_BOT_TOKEN``, the resolver then read the runner's real OpenClaw
# token, the "missing token" guard never tripped, and the code dispatched a live
# POST to api.telegram.org → ``--disable-socket`` blocked it → SocketBlockedError.
#
# Point any such fallback at a path that cannot exist so "no env var" genuinely
# means "no credential". Keyed by import path → attribute so a module is only
# touched when a test actually imported it (no eager imports, no coupling).
_FILE_CREDENTIAL_FALLBACK_ATTRS = (("sibyl.chat_ops.telegram_sender", "_OPENCLAW_CONFIG"),)
_NONEXISTENT_CONFIG = "/nonexistent/sibyl-test/file-credential-fallback.json"


# ---------------------------------------------------------------------------
# Logging-state isolation (#2446)
# ---------------------------------------------------------------------------


def _logging_state() -> tuple:
    """Every logger's handlers, level, propagate and disabled flag, plus the global
    ``logging.disable`` level and structlog's configuration.

    The root's handler tuple leaves out pytest's own ``LogCaptureHandler``s. The logging
    plugin keeps two for the whole run (caplog's and the report's): it attaches them to the
    root at the start of each phase (setup, call, teardown), resets their records and
    streams, and detaches them at the phase's end. They are attached when the guard takes
    its snapshot (setup) and again when it restores (teardown), but that attachment is
    pytest's, not the test's: the snapshot leaves them out and the restore keeps them.
    """
    root = logging.root
    loggers = {
        "": (
            root,
            tuple(h for h in root.handlers if not isinstance(h, LogCaptureHandler)),
            root.level,
            root.propagate,
            root.disabled,
        )
    }
    for name, lg in list(logging.Logger.manager.loggerDict.items()):
        if isinstance(lg, logging.Logger):  # skip PlaceHolders
            loggers[name] = (lg, tuple(lg.handlers), lg.level, lg.propagate, lg.disabled)
    sl_config = structlog.get_config()
    sl_config["processors"] = list(sl_config["processors"])
    return loggers, logging.root.manager.disable, (structlog.is_configured(), sl_config)


def _on_a_closed_stream(handler: logging.Handler) -> bool:
    """The handler writes to a stream that is closed, so every record it gets raises."""
    return getattr(getattr(handler, "stream", None), "closed", False) is True


def _restore_logging_state(before: tuple) -> None:
    loggers_before, disable_before, structlog_before = before
    loggers_now, disable_now, structlog_now = _logging_state()
    if loggers_now != loggers_before:
        for name, now in loggers_now.items():
            lg, handlers = now[0], now[1]
            prior = loggers_before.get(name)
            if prior is None:
                # Born during the test. A handler on a CLOSED stream was bound to the
                # test's own stream (capsys and CliRunner close theirs before this runs):
                # drop it. Keep every other one, and the level and flags: a module first
                # imported inside the test may have set them up, and that import does
                # not run again.
                kept = [h for h in handlers if not _on_a_closed_stream(h)]
                if len(kept) != len(handlers):
                    lg.handlers[:] = kept
                continue
            if now == prior:
                continue
            _, handlers0, level0, propagate0, disabled0 = prior
            if handlers != handlers0:
                phase = [h for h in lg.handlers if isinstance(h, LogCaptureHandler)]
                lg.handlers[:] = [*handlers0, *phase] if lg is logging.root else handlers0
            if lg.level != level0:
                lg.setLevel(level0)  # setLevel also clears every logger's level cache
            lg.propagate, lg.disabled = propagate0, disabled0
    if disable_now != disable_before:
        logging.disable(disable_before)
    if structlog_now != structlog_before:
        configured0, config0 = structlog_before
        if configured0:
            structlog.configure(**config0)
        else:
            structlog.reset_defaults()


@pytest.fixture(autouse=True)
def _isolate_logging_state():
    """Hand back the logging state a test changed: handlers, levels, flags, structlog (#2446).

    Production entrypoints configure GLOBAL logging. ``configure_logging()`` clears the
    root's handlers, adds a ``StreamHandler`` on whatever ``sys.stderr`` is AT THAT MOMENT,
    sets the root level and calls ``structlog.configure``. Driven from a test, that stderr
    is the test's own stream: a ``capsys`` buffer, or a ``CliRunner`` buffer that click
    closes once ``invoke`` returns. ``tests/unit/trading/festina/test_nightly.py`` (via
    ``scripts/festina_nightly.py``) and ``tests/unit/cli/test_run_validation.py`` (via
    ``sibyl run``) did exactly that, and left the root at INFO with a handler on a
    CLOSED stream. Any later test on that xdist worker that sent a record to
    the root then printed ``--- Logging error --- ... ValueError: I/O operation on closed
    file`` into its own stderr, which failed the tests that assert on stderr. A leaked
    console-renderer handler (``configure_logging(json_output=False)``, from
    ``test_log_config.py`` or the ``train_impl`` tests) renders a later ``exc_info`` record
    as a rich traceback: ``test_xgb_error_falls_back`` took 51 s after one, 0.15 s alone,
    against a 60 s timeout. Which test met the leak depended on xdist's draw, so the
    victim moved from run to run.

    Autouse, and ``monkeypatch`` (overridden below) depends on it, so it is set up before
    ``monkeypatch`` and the fixtures a test asks for (``capsys``, ``caplog``) and torn down
    after them: by the time it restores, a ``capsys`` or ``CliRunner`` buffer is closed and
    every ``monkeypatch`` undo has run. A handler or level set by a module- or
    session-scoped fixture is in the snapshot and stays.
    ``tests/unit/test_logging_state_guard.py`` pins the restore.

    Known limits:

    - A logger BORN during the test keeps its level, ``propagate`` and ``disabled`` as the
      test left them, and every handler that is not on a closed stream: they may be a
      module's import-time configuration, and that import does not run again.
    - A structlog logger first used while a test's ``cache_logger_on_first_use=True`` was
      in force keeps that test's processors; restoring the config cannot reach it.
    - It repairs state BETWEEN tests only. A test that means to catch production code
      misconfiguring logging must assert it inside that test; the next test never sees it.
    """
    before = _logging_state()
    yield
    _restore_logging_state(before)


@pytest.fixture
def monkeypatch(_isolate_logging_state) -> Iterator[pytest.MonkeyPatch]:
    """pytest's ``monkeypatch``, undone BEFORE ``_isolate_logging_state`` restores (#2446).

    ``monkeypatch`` hands back the value it saw when the test patched, not the value from
    before the test. Undone AFTER the guard, it laid the test's own state back over the
    restore: after ``configure_logging()`` and
    ``monkeypatch.setattr(logging.root, "handlers", [])`` it put back the list holding the
    handler on the test's closed stream. That was the default order: pytest registers a
    conftest's fixtures in name order, so ``_autopilot_audit_trail_stays_in_tmp`` set up
    ``monkeypatch`` before the guard. Depending on the guard reverses it. Making the guard
    depend on ``monkeypatch`` instead would set ``monkeypatch`` up first and undo it last:
    the wrong order.
    """
    mpatch = pytest.MonkeyPatch()
    yield mpatch
    mpatch.undo()


@pytest.fixture(autouse=True)
def _scrub_external_credentials(request, monkeypatch):
    """Make unit tests hermetic w.r.t. ambient external-service credentials.

    Runs for every test (autouse) at setup, before any explicitly-requested
    fixture and before the test body — so a test that needs a key can still set
    it via its own ``monkeypatch.setenv`` (which runs afterward and wins).

    Skipped for ``@pytest.mark.integration`` tests, which legitimately hit real
    APIs and need the credentials. (Integration runs clear the default
    ``-m 'not integration'`` addopts via ``-o "addopts="``.)
    """
    if request.node.get_closest_marker("integration") is not None:
        return
    for var in _EXTERNAL_CREDENTIAL_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    # Seal file-based credential fallbacks too (see _FILE_CREDENTIAL_FALLBACK_ATTRS).
    # Only modules a test already imported are in sys.modules; we never import them
    # here. A test that wants to exercise the fallback monkeypatches the same attr
    # in its body, which runs after this fixture and so wins.
    for mod_path, attr in _FILE_CREDENTIAL_FALLBACK_ATTRS:
        mod = sys.modules.get(mod_path)
        if mod is not None and hasattr(mod, attr):
            monkeypatch.setattr(mod, attr, _NONEXISTENT_CONFIG, raising=False)


# Operational feature flags that the production / dispatch-worker environment
# exports (a systemd unit env, the dispatch worker's shell) but that unit tests
# must not inherit. Unlike the external credentials above, these don't gate
# network dispatch — they switch code down a *different behavioral branch*. The
# canonical case: SIBYL_PAPER_LEDGER_CANONICAL=1 (ADR-013 phase-5 cutover) makes
# create_live_trader fold the live `paper_ledger_events` Postgres table over the
# boot checkpoint; when it leaks into the test env, the checkpoint-restore unit
# tests (TestPaperPositionRestore) read real local paper-trading rows and fail —
# deterministic on a box running the paper-trading flywheel, green in CI (which
# never sets it). Tests that exercise the ON path call reconcile_on_boot directly
# with an explicit db=, so forcing the flag OFF here is safe: no unit test reads
# the var by name.
_OPERATIONAL_FLAG_ENV_VARS = frozenset(
    {
        "SIBYL_PAPER_LEDGER_CANONICAL",
        # SIBYL_PAPER_LEDGER_SHADOW=1 is set in /etc/sibyl/env on the production
        # host. It is the ONLY gate on the shadow-ledger producers, so inheriting
        # it lets a test's mock values become real `paper_ledger_events` rows —
        # which happened: a fabricated GOOG row carrying a test mock's
        # `close-goog` order id reached production and was later mistaken for an
        # accounting discrepancy.
        "SIBYL_PAPER_LEDGER_SHADOW",
    }
)


@pytest.fixture(autouse=True)
def _neutralize_operational_flags(request, monkeypatch):
    """Make tests hermetic w.r.t. ambient operational feature flags.

    Autouse + setup-time, mirroring ``_scrub_external_credentials``: a test that
    wants a flag ON sets it via its own ``monkeypatch.setenv`` (which runs after
    this fixture and wins).

    Unlike ``_scrub_external_credentials``, this runs for ``@pytest.mark.integration``
    too. That exemption is right for credentials — an integration test legitimately
    needs real ones — but exactly wrong for these flags. Integration tests are the
    ones that reach a real database, so exempting them meant the only tests that
    *could* write to production were also the only ones not protected from the
    flag that authorizes the write.
    """
    for var in _OPERATIONAL_FLAG_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _isolate_dx_ipc(monkeypatch, tmp_path_factory):
    """Redirect the DXBridge default base_dir away from the production IPC dir.

    ``sibyl.constants.IPC_BASE_DIR`` is ``/tmp/sibyl-dx`` — the directory the
    OCaml sibyl-dx engine reads every cycle. It is a HARDCODED constant and
    ``DXBridge()`` takes it as its default, so any test that drives a code path
    reaching a no-argument ``DXBridge()`` writes production IPC. That is not
    hypothetical: ``tests/unit/cli/test_festina_cli.py`` patched only
    ``FestinaRunRepository`` and ``_make_broker_client``, so ``festina execute``
    ran ``_publish_festina_conviction_ipc`` for real and overwrote the live
    301-ticker Festina allocation with its own fixture — reduced to
    ``{"tickers":[],"run_id":9}`` because that fixture's second invocation sets
    ``operator_override={"AAPL": "EXIT"}`` and the publisher drops TRIM/EXIT.
    gmk's self-hosted runners run as uid 1000 (``sibyl``), the same uid that
    owns ``/tmp/sibyl-dx``, so DXBridge's ownership guard passed and the write
    landed. The OCaml CSP strategy then found every ticker absent from the
    conviction set and produced zero candidates, silently, every cycle (#2249).
    Constructing a bridge is destructive on its own, too: ``__init__`` calls
    ``cleanup_stale()``, which deletes peer IPC files.

    Autouse and unconditional — integration tests included. An integration test
    is the kind that reaches real infrastructure, so exempting it would leave
    the only tests that CAN write production as the only ones unprotected (the
    same reasoning as ``_neutralize_operational_flags``).

    This fixture is part 2 of 2 and is the ergonomics layer: it gives each test
    its own IPC directory. Part 1 is the ``SIBYL_IPC_TEST_DIR`` export at the
    top of this file, which covers collection, session-scoped fixtures and
    child processes — everything a function-scoped monkeypatch cannot reach.

    Neither is the guarantee. The fail-closed seal is ``DXBridge.__init__``
    itself, which raises ``ProductionIPCWriteRefused`` when a test process
    resolves to the production path — so neutering this fixture turns tests RED
    rather than turning production writes back on.
    """
    ipc_dir = tmp_path_factory.mktemp("dx-ipc")
    monkeypatch.setattr("sibyl.ipc.bridge.DEFAULT_BASE_DIR", str(ipc_dir))
    return ipc_dir


# Named worker-thread prefixes the leak guard blames on the spawning test.
# Any NEW named worker thread must join this list at birth (#1830) — an
# unlisted name accumulates silently across the ~20-minute suite instead.
#   pg-event-reconnect — PgEventBus._schedule_reconnect (#1815)
#   scoreboard-worker  — monitoring.scoreboard.ScoreboardSubscriber (#1830)
_LEAK_GUARDED_THREAD_PREFIXES = ("pg-event-reconnect", "scoreboard-worker")


@pytest.fixture(autouse=True)
def _fail_on_leaked_reconnect_threads(request):
    """Name the test that leaks a live named worker thread (#1815, #1830).

    A leaked ``pg-event-reconnect`` daemon retries the (absent) CI database
    every 30s for the remainder of the ~20-minute suite, and once pytest
    closes the leaker's captured streams each retry sprays a
    ``--- Logging error --- ... I/O operation on closed file`` block — noise
    that surfaces 40 minutes from its cause, attached to the wrong test.
    A leaked ``scoreboard-worker`` polls its queue 2×/sec forever, and ~50 of
    them (the 2026-08-15 red run) bury every pytest-timeout thread dump in
    scheduler noise. Baseline-diff (threads live BEFORE the test are excluded)
    so blame lands on the test that SPAWNED the thread, not on whichever test
    is running when an older leak finally logs.

    Known blind spot: a worker constructed by a module/session-scoped fixture
    spawns its thread BEFORE this function-scoped baseline, so it lands in
    ``before`` and escapes blame — keep construction function-scoped. The
    prefixes in ``_LEAK_GUARDED_THREAD_PREFIXES`` are load-bearing: each must
    match the thread name at its spawn site, and any NEW named worker thread
    must be added to that tuple at birth or its leaks go unblamed.
    """

    def _live() -> set[threading.Thread]:
        return {
            t
            for t in threading.enumerate()
            if t.name.startswith(_LEAK_GUARDED_THREAD_PREFIXES) and t.is_alive()
        }

    before = _live()
    yield
    leaked = _live() - before
    if not leaked:
        return
    # Grace period: a correctly stop()ed thread may still be mid-exit.
    deadline = time.monotonic() + 1.0
    for t in leaked:
        t.join(max(0.0, deadline - time.monotonic()))
    leaked = {t for t in leaked if t.is_alive()}
    if leaked:
        names = sorted({t.name for t in leaked})
        pytest.fail(
            f"{request.node.nodeid} leaked {len(leaked)} live worker "
            f"thread(s) {names} — the owner was never stopped. Call the "
            "owning object's stop()/close() in the test (or fixture "
            "teardown); see issues #1815 / #1830."
        )


@pytest.fixture
def close_factory_scoreboard_workers(monkeypatch):
    """Track ScoreboardSubscribers born inside the factory; close() them at teardown.

    ``create_live_trader`` wires a ``ScoreboardSubscriber(defer=True)`` via
    ``create_settlement_subscribers``, spawning a ``scoreboard-worker`` thread —
    but it returns only the trader, so a test has NO public handle to the
    subscriber it must close and ``_fail_on_leaked_reconnect_threads`` blames
    it (#1830). This wraps the factory seam the worker is born in (a pure
    pass-through) and calls the public ``close()`` at teardown. Not autouse
    here: package conftests whose tests build traders through the factory
    (tests/unit/cli, tests/unit/execution) enable it via an autouse shim, so
    the guard keeps naming leaks everywhere else. Integration tests that call
    the real factory (test_config_wiring, test_execution_modules_wiring)
    request this fixture EXPLICITLY by name — deliberately not an
    integration-wide autouse shim, so the guard's forcing function (every new
    leak site must be named and drained) survives in that tree too.
    """
    import sibyl.cli.factory as factory_mod
    from sibyl.monitoring.scoreboard import ScoreboardSubscriber

    real = factory_mod.create_settlement_subscribers
    born: list[ScoreboardSubscriber] = []

    def _tracking(*args, **kwargs):
        bus, subs = real(*args, **kwargs)
        scoreboards = [s for s in subs if isinstance(s, ScoreboardSubscriber)]
        # Extend BEFORE the invariant check so teardown still closes the
        # workers of a failing call — a reddened test must not also leak.
        born.extend(scoreboards)
        # Invariant (#1830 panel round): the factory wires exactly ONE
        # scoreboard per bus. A silent double-wire would double-score every
        # settlement while this fixture dutifully closed both workers, and a
        # lost wire (the factory's fail-soft except swallowing construction)
        # would silently stop measurement — both must redden, and this
        # wrapper is the only place with a handle on the per-call count.
        if len(scoreboards) != 1:
            pytest.fail(
                f"create_settlement_subscribers wired {len(scoreboards)} "
                "ScoreboardSubscriber(s) — expected exactly 1 (silent "
                "double-wire, or a lost wire swallowed by the factory's "
                "fail-soft except)"
            )
        return bus, subs

    monkeypatch.setattr(factory_mod, "create_settlement_subscribers", _tracking)
    yield
    for sub in born:
        # Per-subscriber try/except: one raising close() must not strand the
        # rest un-closed — the guard would then blame this test for EVERY
        # worker, misattributing a close() failure as N leaks. The failure is
        # logged here; the genuinely-unclosed worker still reddens via the
        # guard, with blame on the right test.
        try:
            sub.close(timeout=2.0)
        except Exception:  # noqa: BLE001 — teardown must reach every subscriber
            logging.getLogger(__name__).warning(
                "close_factory_scoreboard_workers: close() failed for %r", sub, exc_info=True
            )


def pytest_collection_modifyitems(config, items):
    """Give XGBoost-fitting (`@pytest.mark.slow`) tests headroom over the global
    30s timeout.

    The global ``timeout = 30`` (pyproject.toml) is a hang-guard — it catches a
    hung CLI/SDK call masquerading as a flake. But ``slow``-marked tests
    legitimately *fit models*; under self-hosted-runner CPU contention
    (pytest-xdist workers + many concurrent CI jobs competing for cores) even
    SIBYL_TEST_MODE's reduced params can blow past 30s of wall-clock — not
    compute — and red the ``test (domains)`` shard with spurious Timeout
    failures (a different trainer test each run). Granting only the slow tests
    180s removes the contention race while keeping the 30s hang-guard in force
    for every other test; 180s is still far short of a true hang.

    A pre-existing explicit ``@pytest.mark.timeout(...)`` on a test always wins.
    """
    for item in items:
        if item.get_closest_marker("slow") and not item.get_closest_marker("timeout"):
            item.add_marker(pytest.mark.timeout(180))


# ---------------------------------------------------------------------------
# Ambient-PG writer seal (2026-07-30 state-writer sweep)
# ---------------------------------------------------------------------------

from sibyl.db import _ALLOW_AMBIENT_ENV  # noqa: E402  (grouped with its own section)

_AMBIENT_ENV_SAVED: dict[str, str | None] = {}


def pytest_runtest_setup(item):
    """Stand the ambient-write guard down for `@pytest.mark.integration` tests.

    Integration tests SHOULD write — they run against a throwaway devdb, which
    is the whole point. `sibyl.db`'s guard exempts them via
    `SIBYL_ALLOW_AMBIENT_DB_IN_TESTS`, but nothing set it, so the guard refused
    their legitimate INSERTs. CI's integration job caught exactly that (the
    local unit run could not: default addopts deselect integration).

    A hook rather than an autouse fixture because it runs BEFORE every fixture
    of the item — including a session-scoped fixture that connects and writes
    during the first integration test's setup, which a function-scoped fixture
    would be too late to cover.
    """
    if item.get_closest_marker("integration") is None:
        return
    _AMBIENT_ENV_SAVED[item.nodeid] = os.environ.get(_ALLOW_AMBIENT_ENV)
    os.environ[_ALLOW_AMBIENT_ENV] = "1"


def pytest_runtest_teardown(item, nextitem):
    """Re-arm the guard, so a mixed `-o addopts=` run does not leave it down
    for the unit tests that follow an integration test."""
    if item.get_closest_marker("integration") is None:
        return
    prior = _AMBIENT_ENV_SAVED.pop(item.nodeid, None)
    if prior is None:
        os.environ.pop(_ALLOW_AMBIENT_ENV, None)
    else:
        os.environ[_ALLOW_AMBIENT_ENV] = prior


@pytest.fixture(autouse=True)
def _seal_ambient_pg_writers(request, monkeypatch):
    """Neutralize the ambient-only PG writers for every unit test.

    `sibyl.db.get_db()` now refuses mutating SQL under pytest (a loud
    BaseException, so the codebase's fail-soft `except Exception` chains
    cannot swallow it). That guard is the backstop; this fixture is the
    ergonomics layer in front of it, so a test that merely *passes through* a
    fail-soft writer keeps behaving like CI-without-PG instead of exploding.

    Sealed here rather than per-suite because the sweep measured these exact
    writers reaching real state from suites that have nothing to do with them:
    the 6-layer risk ladder's DriftGate files a real `research_queue` retrain
    ticket, so `tests/unit/risk/` was writing production tickets. A
    per-directory conftest can never anticipate that.

    Each seal is CONDITIONAL on the instance holding the ambient proxy
    (`is_ambient_test_proxy`), so a test that injects its own db double — the
    correct pattern, used throughout `test_lessons.py` — keeps the real method
    and its assertions on the emitted SQL.
    """
    if request.node.get_closest_marker("integration") is not None:
        return

    from sibyl.db import is_ambient_test_proxy

    def _resolves_ambient(obj):
        """True when this instance will reach the ambient pool.

        `None` counts as ambient: `FestinaFillCostRepository` resolves LAZILY
        (`self._db = db` in `__init__`, `get_db()` behind a `db` property), so
        at seal time the attribute is still None and only becomes the proxy
        once the real method runs — the seal fired but fell straight through.
        The other three sealed classes assign `get_db()` eagerly in `__init__`,
        so their `_db` is never None and this branch cannot over-seal them.

        A test that injected its own double has a non-None, non-proxy `_db`
        and keeps the real method plus its assertions on the emitted SQL.
        """
        db = getattr(obj, "_db", None)
        return db is None or is_ambient_test_proxy(db)

    def seal(cls, name, *, unavailable=False):
        """Neutralize an ambient-resolving writer.

        ``unavailable=True`` makes the seal RAISE instead of returning None,
        for methods whose contract is "returns an id". Returning None from
        those invents a THIRD state no caller was written for: with PG up the
        real method returns an int, and with PG down it raises — so every call
        site is already wrapped in `except Exception`, and none of them guard
        against a clean `None`.

        That is not hypothetical. `dispatch/worker.py::_maybe_request_pr_approval`
        does `action_id = ChatActions().request(...)` and then logs
        `"... (action %d ...)", action_id`. A None sails past the try/except
        and dies in the LOG call — and pytest's LogCaptureHandler re-raises
        logging errors, so the TypeError escaped into the worker's outer
        handler and three dispatch tests reported `retried` instead of
        `completed`. Raising reproduces exactly the PG-down path CI already
        exercises, so the sealed behavior matches an environment that really
        has no database.
        """
        real = getattr(cls, name, None)
        if real is None:
            return

        def sealed(self, *a, **kw):
            if _resolves_ambient(self):
                if unavailable:
                    raise RuntimeError(
                        f"{cls.__name__}.{name}: ambient PG write sealed under pytest "
                        "(inject a db to exercise this path)"
                    )
                return None  # the fail-soft "PG unavailable" outcome
            return real(self, *a, **kw)

        monkeypatch.setattr(cls, name, sealed, raising=False)

    from sibyl.chat_ops.actions import ChatActions
    from sibyl.learning.lessons import LessonsStore
    from sibyl.research.queue import ResearchQueue
    from sibyl.trading.festina.fill_costs import FestinaFillCostRepository

    # Found by the guard AFTER the sweep, because the sweep's own predicate had
    # a hole: this writer passes psycopg2 a BYTES query, and `str(b"INSERT ...")`
    # begins with `B"` — so a leading-keyword check saw no verb and waved it
    # through. Five tests in tests/unit/cli/test_festina_cli.py were writing
    # real `festina_fill_costs` rows on any host with a reachable PG.
    seal(FestinaFillCostRepository, "record_fill_costs")
    seal(ResearchQueue, "enqueue")
    # The dead-letter sweep: `claim_next` calls it, so a test that merely
    # READS the queue was UPDATE-ing real tickets to status='failed'.
    seal(ResearchQueue, "reclaim_stale")
    seal(LessonsStore, "write")
    # These return action IDs, so they seal as UNAVAILABLE rather than None —
    # see `seal`'s docstring for the %d-formatting crash a None caused.
    for method in ("request", "request_alert", "record_auto_executed", "record_promotion_approval"):
        seal(ChatActions, method, unavailable=True)

    # #2358 round 4: the boot's in-flight-action check READS the ledger of every paper
    # book it boots (`paper_ledger.checkpoint_keyed_keys`). On the ambient pool that is
    # whatever database the host points at: on a gmk CI runner, production. A unit test
    # booting `paper_state_weather_v2.json` would then read production's weather ledger
    # and refuse to boot once the restatement has run. Sealed to "no such rows" unless
    # the test injects a db (or patches the reader).
    from sibyl.learning import paper_ledger as _paper_ledger

    real_keyed_keys = _paper_ledger.checkpoint_keyed_keys

    def sealed_keyed_keys(domain, *, account="paper", db=None):
        if db is None or is_ambient_test_proxy(db):
            return set()
        return real_keyed_keys(domain, account=account, db=db)

    monkeypatch.setattr(_paper_ledger, "checkpoint_keyed_keys", sealed_keyed_keys)


# ---------------------------------------------------------------------------
# #2328 — no test may write the real autopilot audit trail
# ---------------------------------------------------------------------------
# ``retrain_loop._DEFAULT_AUDIT_PATH`` is RELATIVE ("data/audit_trail.jsonl"), and
# ``AutopilotConfig.audit_path`` defaults to it, so any canary_check / run_once call
# that omits audit_path appends to the audit trail of whatever checkout it runs in.
# That put 15 fake crypto_v2 promotions into gmk's real trail (#2328). Every audit
# write goes through ``_append_audit``; this wraps it for EVERY test:
#   * a write aimed at the relative default lands in the test's tmp_path instead;
#   * any other write that resolves inside this checkout FAILS the test loudly.
# The broader cwd sandbox for the other relative runtime paths is the follow-up
# issue (tests: a global cwd sandbox + a data/ logs/ tripwire).
_CHECKOUT_ROOT = pathlib.Path(__file__).resolve().parents[1]

# The in-process wrap below cannot see a SUBPROCESS — and a test does spawn the
# real CLI (`uv run sibyl autopilot canary`, test_equities_v8c_canary_decision.py),
# which wrote the checkout's trail anyway. So the redirect also lives in the
# ENVIRONMENT: retrain_loop reads SIBYL_AUTOPILOT_AUDIT_PATH ahead of both its
# relative default and configs/autopilot.toml, and every process this test run
# starts inherits it. Set per process (each xdist worker gets its own dir).
_AUDIT_TMP_DIR = tempfile.mkdtemp(prefix="sibyl-test-audit-")
os.environ["SIBYL_AUTOPILOT_AUDIT_PATH"] = os.path.join(_AUDIT_TMP_DIR, "audit_trail.jsonl")
atexit.register(shutil.rmtree, _AUDIT_TMP_DIR, True)


# ---------------------------------------------------------------------------
# RSI PR-3b — no test may run the live R2 measurement
# ---------------------------------------------------------------------------
# The weekly weather round measures R2 by piping the committed SQL into
# `docker exec -i sibyl-db-1 psql` (scripts/r2_weather_psql.cmd). CI runs on gmk,
# where that container IS production, so a test driving the round's main() would
# query it. Set in the ENVIRONMENT, not patched in-process, so a process a test spawns
# inherits it too (#2328's lesson). A test of the measurement itself deletes it and
# injects its own runner.
os.environ["SIBYL_R2_MEASUREMENT"] = "off"


@pytest.fixture(autouse=True)
def _autopilot_audit_trail_stays_in_tmp(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    try:
        import sibyl.autopilot.retrain_loop as retrain_loop
    except Exception:  # noqa: BLE001 — a test env without the autopilot deps
        return
    real = retrain_loop._append_audit
    default = pathlib.Path(retrain_loop._DEFAULT_AUDIT_PATH)
    redirect: list[pathlib.Path] = []  # made lazily: most tests never write a trail

    def guarded(path, event):  # noqa: ANN001, ANN202
        target = pathlib.Path(path)
        if target == default or target.resolve() == (pathlib.Path.cwd() / default).resolve():
            if not redirect:
                redirect.append(tmp_path_factory.mktemp("audit_trail") / "audit_trail.jsonl")
            target = redirect[0]
        resolved = target.resolve()
        if resolved == _CHECKOUT_ROOT or _CHECKOUT_ROOT in resolved.parents:
            raise AssertionError(
                f"#2328: a test tried to write the checkout's autopilot audit trail "
                f"({resolved}); pass a tmp audit_path"
            )
        return real(target, event)

    monkeypatch.setattr(retrain_loop, "_append_audit", guarded)


#: gmk's live data tree. CI runs on gmk's runner, where LIVE files sit under it: on 2026-10-29
#: the capture's real ``crypto_forward/crypto_determinations.429-TRIPPED`` turned 79 tests red
#: on every PR (the backfill's one-way yield always checks it; the recorders' registry names
#: it). A test must never read, stat, list or write anything there.
GMK_DATA = "/home/sibyl/sibyl/data"


class GmkDataTouched(AssertionError):
    """A test touched :data:`GMK_DATA`: point the path (or the module default) at tmp_path."""


def _gmk_path(arg: object) -> str | None:
    if isinstance(arg, int) or not isinstance(arg, (str, bytes, os.PathLike)):
        return None
    s = os.fspath(arg)
    if isinstance(s, bytes):
        s = s.decode("utf-8", errors="replace")
    s = os.path.normpath(s) if s.startswith("/") else s
    return s if s == GMK_DATA or s.startswith(GMK_DATA + "/") else None


#: The calls the AUDIT hook below cannot see (``os.stat`` and friends raise no audit event), so
#: they are patched: ``Path.exists``/``is_file``/``stat`` go through ``os.stat``. Patching only
#: reaches callers that look the name up on ``os`` at call time, which pathlib and os.path do.
_PATCHED: tuple[tuple[Any, str], ...] = (
    (os, "stat"), (os, "lstat"), (os, "access"), (os, "readlink"), (os, "statvfs"),
)  # fmt: skip
#: The FILESYSTEM audit events whose path arguments the hook checks: every open (``open``:
#: ``io.open``, ``os.open``, ``Path.open/read_text/write_text``) and the os/shutil/glob calls
#: that touch a path. An explicit set, never an ``os.*`` prefix: ``os.putenv`` with a gmk path
#: as its VALUE touches nothing. An audit hook sees the C call itself, so an aliased import
#: (``from os import utime``) cannot slip past it. ``Path.touch`` on an EXISTING file is
#: ``os.utime`` and never ``os.open``: on gmk, where the trip file exists, the first,
#: patch-only guard missed it (#2751's first CI run, 2026-10-29).
_AUDITED_EVENTS = frozenset({
    "open", "os.chdir", "os.chflags", "os.chmod", "os.chown", "os.getxattr", "os.lchflags",
    "os.link", "os.listdir", "os.listxattr", "os.mkdir", "os.remove", "os.removexattr",
    "os.rename", "os.rmdir", "os.scandir", "os.setxattr", "os.symlink", "os.truncate",
    "os.utime", "shutil.chown", "shutil.copyfile", "shutil.copymode", "shutil.copystat",
    "shutil.copytree", "shutil.make_archive", "shutil.move", "shutil.rmtree",
    "shutil.unpack_archive", "glob.glob", "glob.glob/2",
})  # fmt: skip
#: The running guarded test's touch list (empty between tests: the hook is idle).
_GMK_TOUCHES: list[list[str]] = []


#: The ONLY place a test may opt out (``@pytest.mark.live_gmk_data``): the ops tests whose
#: whole point is reality contact with gmk's live deploy. A static test pins it, too.
LIVE_GMK_DATA_DIR = "tests/integration/ops/"


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not _GMK_TOUCHES or event not in _AUDITED_EVENTS:
        return
    for arg in args:
        hit = _gmk_path(arg)
        if hit is not None:
            _GMK_TOUCHES[-1].append(f"{event}({hit})")
            raise GmkDataTouched(f"a test touched {hit} via {event}: use tmp_path")


sys.addaudithook(_audit)  # once per process; idle unless a guarded test is running


@pytest.fixture(autouse=True)
def gmk_data_guard(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[str]]:
    """Fail any test that touches :data:`GMK_DATA`: the call raises :class:`GmkDataTouched`,
    and, in case the code under test swallowed it, teardown fails on the recorded touch.
    Yields the touch list (a test of the guard itself clears it). A test marked
    ``live_gmk_data`` is not guarded, and may carry the mark only under
    :data:`LIVE_GMK_DATA_DIR`."""
    if request.node.get_closest_marker("live_gmk_data") is not None:
        where = (
            pathlib.Path(str(request.node.path)).resolve().relative_to(_CHECKOUT_ROOT).as_posix()
        )
        if not where.startswith(LIVE_GMK_DATA_DIR):
            pytest.fail(f"live_gmk_data is allowed only under {LIVE_GMK_DATA_DIR}, not {where}",
                        pytrace=False)  # fmt: skip
        yield []
        return
    touches: list[str] = []

    def wrap(fn: Callable[..., Any], name: str) -> Callable[..., Any]:
        def guarded(*args: Any, **kwargs: Any) -> Any:
            for arg in (*args, *kwargs.values()):
                hit = _gmk_path(arg)
                if hit is not None:
                    touches.append(f"{name}({hit})")
                    raise GmkDataTouched(f"a test touched {hit} via {name}: use tmp_path")
            return fn(*args, **kwargs)

        return guarded

    for mod, attr in _PATCHED:
        if hasattr(mod, attr):
            monkeypatch.setattr(mod, attr, wrap(getattr(mod, attr), f"{mod.__name__}.{attr}"))
    _GMK_TOUCHES.append(touches)
    try:
        yield touches
    finally:
        _GMK_TOUCHES.remove(touches)
    if touches:
        pytest.fail(f"touched {GMK_DATA}: {sorted(set(touches))}", pytrace=False)
