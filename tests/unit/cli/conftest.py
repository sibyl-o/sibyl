"""Package-level teardown for factory-built traders (#1830).

Every ``create_live_trader`` call in this package wires a
``ScoreboardSubscriber(defer=True)`` (via ``create_settlement_subscribers``),
spawning a ``scoreboard-worker`` thread the returned trader gives tests no
public handle to close. The root conftest's leak guard names each such test;
this autouse shim enables the shared ``close_factory_scoreboard_workers``
fixture (tests/conftest.py) so the worker is ``close()``d — the public API —
at teardown.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _close_factory_scoreboard_workers(close_factory_scoreboard_workers):
    yield
