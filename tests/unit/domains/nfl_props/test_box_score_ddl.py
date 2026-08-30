"""Drift guard for player_game_stats DDL, and migration-065 applicability.

Migration 065 keeps its own frozen `_VIEW`/`_MATVIEW` strings (no migration in
this repo imports from `sibyl` — a migration must not depend on evolving app
code), while `sibyl.domains.nfl_props.box_score_ddl` keeps a second,
byte-identical copy so `ensure_player_game_stats` can create-if-missing at
ingest time on a database where migration 065 no-opped for lack of
`plays`/`games`. Nothing enforces those two copies stay in sync except this
test — see `test_migration_ddl_matches_package_ddl_byte_for_byte`.

The applicability tests drive `migration.upgrade()` directly against a fake
`op`/bind, so they exercise the SAME conditional guard that runs inside a
real `alembic upgrade heads` — see `Task13`'s brief for the CI defect this
closes (a fresh database has no `plays`/`games`, so migration 065 used to
raise `UndefinedTable`).
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import sys
from pathlib import Path
from types import ModuleType

import pytest

from sibyl.domains.nfl_props.box_score_ddl import (
    PLAYER_GAME_STATS_MATVIEW_SQL,
    PLAYER_GAME_STATS_VIEW_SQL,
    REFRESH_PLAYER_GAME_STATS_SQL,
    ensure_player_game_stats,
    refresh_player_game_stats,
)

# tests/unit/domains/nfl_props/test_box_score_ddl.py -> repo root is 4 parents up.
_REPO_ROOT = Path(__file__).resolve().parents[4]
_MIGRATION_PATH = _REPO_ROOT / "migrations" / "versions" / "065_player_game_stats.py"

_counter = 0


def _load_migration_065() -> ModuleType:
    """Load migration 065 by path.

    Each call uses a fresh, uniquely-named module object so one test's
    `migration.op = fake_op` patch can never leak into another test that
    also calls this loader.
    """
    global _counter
    _counter += 1
    # The migration's only import is `from alembic import op`. CI's `test (domains)`
    # job installs no `db` extra (no alembic, no sqlalchemy), so give the import a
    # stub to bind — every test below replaces `module.op` with `_FakeOp` anyway,
    # and the drift test only reads the DDL strings. A real alembic is left alone.
    if "alembic" not in sys.modules:
        try:
            importlib.import_module("alembic")
        except ModuleNotFoundError:
            stub = ModuleType("alembic")
            stub.op = None  # type: ignore[attr-defined]
            sys.modules["alembic"] = stub
    spec = importlib.util.spec_from_file_location(
        f"_test_migration_065_player_game_stats_{_counter}", _MIGRATION_PATH
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeDb:
    """Records every `execute(sql)` call, in order — stands in for `SibylDatabase`."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def execute(self, sql: str, params: object = None) -> None:
        self.calls.append(sql)


class _FakeBindResult:
    def __init__(self, row: tuple) -> None:
        self._row = row

    def fetchone(self) -> tuple:
        return self._row


class _FakeBind:
    """Stand-in for the SQLAlchemy `Connection` `op.get_bind()` returns."""

    def __init__(self, row: tuple) -> None:
        self._row = row

    def exec_driver_sql(self, _sql: str) -> _FakeBindResult:
        return _FakeBindResult(self._row)


class _FakeOp:
    """Stand-in for `alembic.op`: records every DDL string passed to `execute`."""

    def __init__(self, to_regclass_row: tuple) -> None:
        self.executed: list[str] = []
        self._bind = _FakeBind(to_regclass_row)

    def get_bind(self) -> _FakeBind:
        return self._bind

    def execute(self, sql: str) -> None:
        self.executed.append(sql)


def test_migration_ddl_matches_package_ddl_byte_for_byte() -> None:
    migration = _load_migration_065()
    assert migration._VIEW == PLAYER_GAME_STATS_VIEW_SQL
    assert migration._MATVIEW == PLAYER_GAME_STATS_MATVIEW_SQL


def test_ensure_player_game_stats_executes_view_then_matview() -> None:
    db = _FakeDb()
    ensure_player_game_stats(db)
    assert db.calls == [PLAYER_GAME_STATS_VIEW_SQL, PLAYER_GAME_STATS_MATVIEW_SQL]


def test_refresh_player_game_stats_executes_view_matview_then_refresh() -> None:
    db = _FakeDb()
    refresh_player_game_stats(db)
    assert db.calls == [
        PLAYER_GAME_STATS_VIEW_SQL,
        PLAYER_GAME_STATS_MATVIEW_SQL,
        REFRESH_PLAYER_GAME_STATS_SQL,
    ]


def test_upgrade_is_a_noop_and_warns_when_games_absent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`to_regclass('public.games')` returns NULL -> defer, no DDL, WARNING logged."""
    migration = _load_migration_065()
    fake_op = _FakeOp((None, "games"))
    migration.op = fake_op

    with caplog.at_level(logging.WARNING, logger="alembic.runtime.migration"):
        migration.upgrade()

    assert fake_op.executed == [], "no DDL should run when plays/games are absent"
    assert any("plays/games not present" in r.message for r in caplog.records), (
        "expected a WARNING through the alembic.runtime.migration logger"
    )


def test_upgrade_is_a_noop_and_warns_when_plays_absent(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`to_regclass('public.plays')` returns NULL -> defer, no DDL, WARNING logged."""
    migration = _load_migration_065()
    fake_op = _FakeOp(("plays", None))
    migration.op = fake_op

    with caplog.at_level(logging.WARNING, logger="alembic.runtime.migration"):
        migration.upgrade()

    assert fake_op.executed == []
    assert any("plays/games not present" in r.message for r in caplog.records)


def test_upgrade_creates_view_then_matview_when_both_present() -> None:
    migration = _load_migration_065()
    fake_op = _FakeOp(("plays", "games"))
    migration.op = fake_op

    migration.upgrade()

    assert fake_op.executed == [migration._VIEW, migration._MATVIEW]
