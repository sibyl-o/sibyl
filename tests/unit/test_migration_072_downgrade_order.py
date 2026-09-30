"""Migration 072's downgrade: LOCK both tables, THEN count, THEN drop (panel round 3).

A count followed by a later DROP lets a writer commit a row in between: the refusal would
have counted zero, and the drop destroys the row. The downgrade takes ``ACCESS EXCLUSIVE``
on both tables (a fixed order) before counting, and every statement runs in the one
migration transaction, so the locks hold through the drops. The refusal itself runs on real
PostgreSQL in ``tests/integration/test_live_gate_decisions_pg.py``.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_REPO = Path(__file__).resolve().parents[2]


class _Recorder:
    def __init__(self) -> None:
        self.sql: list[str] = []

    def execute(self, sql: str) -> None:
        self.sql.append(" ".join(sql.split()))


def _downgrade(monkeypatch: pytest.MonkeyPatch, *, override: bool) -> list[str]:
    # The migration's only third-party import is `from alembic import op`. CI's unit job
    # installs no `db` extra, so where alembic is absent give that import a stub to bind
    # (every call below replaces `op` with `_Recorder`). A real alembic is left alone, and
    # the stub leaves sys.modules with the test. Never importorskip: CI would then skip
    # the lock -> count -> drop pin silently.
    try:
        importlib.import_module("alembic")
    except ModuleNotFoundError:
        stub = ModuleType("alembic")
        stub.op = None  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "alembic", stub)
    spec = importlib.util.spec_from_file_location(
        "m072", _REPO / "migrations" / "versions" / "072_live_gate_decisions.py"
    )
    mod: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    if override:
        monkeypatch.setenv(mod.DROP_POPULATED_ENV, "1")
    else:
        monkeypatch.delenv(mod.DROP_POPULATED_ENV, raising=False)
    mod.op = _Recorder()
    mod.downgrade()
    return mod.op.sql


def test_the_downgrade_locks_then_counts_then_drops(monkeypatch: pytest.MonkeyPatch) -> None:
    sql = _downgrade(monkeypatch, override=False)
    guard = sql[0]
    needles = (
        "LOCK TABLE live_gate_decisions IN ACCESS EXCLUSIVE MODE",
        "LOCK TABLE model_registry_transitions IN ACCESS EXCLUSIVE MODE",
        "SELECT count(*) INTO n_decisions",
        "SELECT count(*) INTO n_transitions",
        "RAISE EXCEPTION",
    )
    missing = [n for n in needles if n not in guard]
    assert missing == [], f"the downgrade guard lacks {missing}"
    at = {needle: guard.index(needle) for needle in needles}
    assert list(at) == sorted(at, key=at.get), at  # lock, lock, count, count, raise
    first_drop = next(i for i, s in enumerate(sql) if s.startswith("DROP "))
    assert first_drop > 0 and all(not s.startswith("DROP ") for s in sql[:first_drop])


def test_control_the_override_skips_the_refusal_and_drops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sql = _downgrade(monkeypatch, override=True)
    assert not any("RAISE EXCEPTION" in s for s in sql)
    assert sql[0].startswith("DROP ")
