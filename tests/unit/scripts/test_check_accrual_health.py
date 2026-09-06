"""Tests for ``scripts/check_accrual_health.py``'s PG gauge (VS-13 follow-up).

The weekly accrual check reports M4 (MLB merit-promotion) settlement
starvation by counting settled, non-backtest ledger rows. That count is the
only thing separating "the forward gate cannot accrue because nothing settles"
from "a unit is down" — so a count that can never be taken turns the whole M4
clock permanently ``unmeasurable``.

It shipped that way. ``_settled_count`` opened the pool with the bare
``SibylDatabase()`` constructor, which builds its config from dataclass
DEFAULTS (``password=""``, ``src/sibyl/db.py``), so psycopg2 refused with
"no password supplied"; the function's broad ``except`` mapped that to
``None`` and the reading said "settled-row count unavailable (PG
unreachable?)" while PG was reachable and answering. Measured on gmk
2026-09-02: the real answer is 0 rows in 14 days (last MLB settlement
2026-08-11) — a genuine STARVED detection the check could not see.

``test_the_bare_constructor_really_is_the_trap_this_guards`` is the null test:
it asserts against the REAL ``sibyl.db`` that the two constructors differ, so
if db.py ever makes the bare form env-aware this guard becomes visibly
redundant rather than silently pointless.
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_accrual_health.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("check_accrual_health", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@dataclass
class _FakeConfig:
    password: str = ""


class _FakeDatabase:
    """Models the ONE asymmetry that makes the bare constructor a bug.

    Real ``sibyl.db``: ``SibylDatabase()`` takes ``SibylDatabaseConfig()`` —
    dataclass defaults, empty password — and only ``from_env()`` reads
    ``DB_PASSWORD``. A fake that answered queries from either constructor
    could not catch this class of bug at all, which is the whole point of
    modelling it here rather than asserting on call counts.

    The merged script (#2089) also issues a provenance read — ``SELECT
    current_database(), inet_server_addr()`` — before the settled-count query,
    on every call. This fake answers that one distinctly (``db``/``host`` keys,
    no ``n``) so a test can tell the two queries apart instead of assuming
    position.
    """

    #: (sql, params) of every query this fake was asked, for semantic pinning.
    seen: list[tuple[str, Any]]

    def __init__(self, config: _FakeConfig | None = None) -> None:
        self.config = config or _FakeConfig()
        self.seen = []

    @classmethod
    def from_env(cls) -> _FakeDatabase:
        return cls(_FakeConfig(password="pw-from-the-environment"))

    def fetch_one_dict(self, sql: str, params: Any = None) -> dict[str, Any]:
        self.seen.append((sql, params))
        if not self.config.password:
            raise RuntimeError(
                'connection to server at "127.0.0.1", port 5432 failed: '
                "fe_sendauth: no password supplied"
            )
        if "current_database" in sql:
            return {"db": "sibyl_test", "host": "127.0.0.1"}
        return {"n": 7}


def test_settled_count_reads_the_environment_configured_pool(monkeypatch) -> None:
    mod = _load_module()
    monkeypatch.setattr("sibyl.db.SibylDatabase", _FakeDatabase)

    assert mod._settled_count("mlb", 14) == 7


def test_settled_count_asks_for_settled_non_backtest_rows_in_the_window(monkeypatch) -> None:
    """The gauge's SEMANTICS, not just its plumbing.

    Counting backtest rows, or unsettled ones, would report a fed clock while
    the forward gate starved — the same wrong-direction failure as the
    connection bug, one layer up.
    """
    mod = _load_module()
    captured: list[_FakeDatabase] = []

    class _Recording(_FakeDatabase):
        @classmethod
        def from_env(cls) -> _Recording:
            inst = cls(_FakeConfig(password="pw"))
            captured.append(inst)
            return inst

    monkeypatch.setattr("sibyl.db.SibylDatabase", _Recording)
    mod._settled_count("mlb", 14)

    # Two reads per call now (panel F18's provenance stamp, #2089): the
    # provenance query first, unparameterized, then the parameterized count.
    assert len(captured[0].seen) == 2
    prov_sql, prov_params = captured[0].seen[0]
    assert "current_database" in prov_sql
    assert prov_params is None

    sql, params = captured[0].seen[1]
    assert params == ("mlb", 14)
    normalized = " ".join(sql.split()).lower()
    assert "from alpha_event_ledger" in normalized
    assert "settled_at >=" in normalized
    assert "is_backtest" in normalized


def test_a_genuinely_unreachable_pg_still_reads_none_not_zero(monkeypatch) -> None:
    """Fail-soft is preserved: a broken gauge must not read as a starved clock.

    ``None`` and ``0`` mean opposite things to ``m4_reading`` — 0 in season is
    a STARVED detection, None is "starvation cannot be ruled out".
    """
    mod = _load_module()

    class _Unreachable(_FakeDatabase):
        @classmethod
        def from_env(cls) -> _Unreachable:
            raise OSError("connection refused")

    monkeypatch.setattr("sibyl.db.SibylDatabase", _Unreachable)

    assert mod._settled_count("mlb", 14) is None


def test_a_zero_row_answer_is_reported_as_zero(monkeypatch) -> None:
    mod = _load_module()

    class _Empty(_FakeDatabase):
        def fetch_one_dict(self, sql: str, params: Any = None) -> dict[str, int]:
            return {"n": 0}

    monkeypatch.setattr("sibyl.db.SibylDatabase", _Empty)

    result = mod._settled_count("mlb", 14)
    assert result == 0
    assert result is not None


def test_the_bare_constructor_really_is_the_trap_this_guards(monkeypatch) -> None:
    """Null test — pins WHY the fix is `from_env()`, against the real db.py.

    If a future db.py makes the bare constructor environment-aware, this test
    fails loudly and the guard above can be retired deliberately, rather than
    surviving as a rule nobody can justify.
    """
    monkeypatch.setenv("SIBYL_TEST_MODE", "1")
    monkeypatch.setenv("DB_PASSWORD", "s3cret-from-the-environment")

    from sibyl.db import SibylDatabase, SibylDatabaseConfig

    assert SibylDatabase().config.password == ""
    assert SibylDatabaseConfig.from_env().password == "s3cret-from-the-environment"


def test_the_script_does_not_reintroduce_the_bare_constructor() -> None:
    """Retirement guard, in the idiom PR #2084 used for MIN_CREDIT_CENTS.

    The behavioural tests above are the real proof; this one keeps the fix
    from being undone by a plausible-looking edit that never runs against PG
    in CI.
    """
    code = "\n".join(line.split("#", 1)[0] for line in _SCRIPT.read_text().splitlines())
    assert "SibylDatabase.from_env()" in code
    assert "SibylDatabase()" not in code.replace("SibylDatabase.from_env()", "")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
