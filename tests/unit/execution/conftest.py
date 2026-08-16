"""Test isolation for execution-layer tests.

The default ``CopyExecutorConfig.ipc_dir`` is ``IPC_BASE_DIR = "/tmp/sibyl-dx"``
(a hardcoded global path in ``sibyl.constants``). Tests that don't override
``ipc_dir`` therefore share state with whatever else on the machine writes
to ``/tmp/sibyl-dx/`` — paper traders, the OCaml DX engine, prior CI runs
on the same self-hosted runner.

The specific leak that caused the 2026-05-20 regression: any test (or
external process) that triggers the copy-trade kill switch persists
``kill_switch_active=true`` to ``/tmp/sibyl-dx/copy_pnl_state.json``.
Subsequent ``CopyTradeExecutor`` instantiations with the default config
load that state via ``_load_pnl_state()``, and every filter-chain test
fails because the kill switch short-circuits the chain at line 423 with
rejection reason ``"kill_switch"`` instead of the expected filter name.

Two layers of defense:

1. ``_clear_leaked_state_at_session_start`` (session-scoped, autouse):
   removes ``copy_pnl_state.json`` once before any test runs. Handles
   contamination from prior CI runs / paper-traders / dev sessions.
2. ``_clear_leaked_state_after_each_test`` (function-scoped, autouse):
   removes the same file after every test so any in-test write of
   ``kill_switch_active=true`` cannot leak forward.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sibyl.constants import IPC_BASE_DIR

_LEAKED_STATE = Path(IPC_BASE_DIR) / "copy_pnl_state.json"


@pytest.fixture(scope="session", autouse=True)
def _clear_leaked_state_at_session_start():
    _LEAKED_STATE.unlink(missing_ok=True)
    yield


@pytest.fixture(autouse=True)
def _clear_leaked_state_after_each_test():
    yield
    _LEAKED_STATE.unlink(missing_ok=True)


@pytest.fixture(autouse=True)
def _close_factory_scoreboard_workers(close_factory_scoreboard_workers):
    """#1830: tests here build traders via ``create_live_trader``, whose
    ``ScoreboardSubscriber(defer=True)`` spawns a ``scoreboard-worker`` thread
    the returned trader gives no public handle to close. This shim enables the
    shared ``close_factory_scoreboard_workers`` fixture (tests/conftest.py) so
    the worker is ``close()``d at teardown instead of being blamed as a leak.

    TODO(#1842): TEMPORARY — exists only because ``LiveTrader.stop()`` does
    not cascade ``close()`` to the settlement subscribers the factory wired
    for it (production ownership follow-up). Once stop() owns that teardown,
    tests close workers by stopping the trader and this shim (plus the shared
    fixture) can be deleted.

    Teardown-ordering contract: the root conftest's autouse leak guard
    (``_fail_on_leaked_reconnect_threads``) is defined at a HIGHER conftest
    level, and pytest instantiates same-scope autouse fixtures outer-conftest
    first — so the guard sets up (baselines live threads) BEFORE this shim
    and tears down AFTER it. This shim relies on tearing down FIRST: its
    close() must run before the guard's leak check, or every factory test
    here would redden with the very leak the shim exists to drain.
    """
    yield
