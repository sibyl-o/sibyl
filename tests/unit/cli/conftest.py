"""Package-level teardown for factory-built traders (#1830).

Every ``create_live_trader`` call in this package wires a
``ScoreboardSubscriber(defer=True)`` (via ``create_settlement_subscribers``),
spawning a ``scoreboard-worker`` thread the returned trader gives tests no
public handle to close. The root conftest's leak guard names each such test;
this autouse shim enables the shared ``close_factory_scoreboard_workers``
fixture (tests/conftest.py) so the worker is ``close()``d — the public API —
at teardown.

TODO(#1842): this shim is TEMPORARY — it exists only because
``LiveTrader.stop()`` does not cascade ``close()`` to the settlement
subscribers the factory wired for it (production ownership follow-up). Once
stop() owns that teardown, tests close workers by stopping the trader they
already hold, and this shim (plus the shared fixture) can be deleted.

Teardown-ordering contract: the root conftest's autouse leak guard
(``_fail_on_leaked_reconnect_threads``) is defined at a HIGHER conftest
level, and pytest instantiates same-scope autouse fixtures outer-conftest
first — so the guard sets up (baselines live threads) BEFORE this shim and
tears down AFTER it. This shim relies on tearing down FIRST: its close()
must run before the guard's leak check, or every factory test here would
redden with the very leak the shim exists to drain.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _close_factory_scoreboard_workers(close_factory_scoreboard_workers):
    yield
