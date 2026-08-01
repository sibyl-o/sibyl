"""Tests for the ambient-PG write guard in `sibyl.db.get_db` (2026-07-30).

Why this guard exists: two incidents in one day had TESTS writing real
production data — 31 fabricated `paper_ledger_events` rows, and 23 fabricated
`strategy_trials` rows that inflated the `rstrat` DSR multiple-testing floor
from 40 real trials to 63, corrupting a PRE-REGISTERED input to the 2026-08-19
decision look. A sweep then measured 198 tests reaching real state, so
per-fixture discipline demonstrably does not hold.
"""

from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock

import pytest

from sibyl.db import (
    AmbientDbWriteUnderTest,
    _refuse,
    _WriteRefusingDb,
    is_ambient_test_proxy,
)


class TestRefusalPredicate:
    """Write-only by design: refusing every ambient resolution was measured at
    245 tests to remediate vs 66 for writes alone, and would break read paths
    that legitimately fail soft. The goal is to stop tests WRITING."""

    @pytest.mark.parametrize(
        "sql",
        [
            "INSERT INTO strategy_trials (strategy) VALUES (%s)",
            "  update research_queue set status='failed'",
            "DELETE FROM incidents WHERE id=%s",
            "TRUNCATE alpha_event_ledger",
            "COPY foo FROM STDIN",
        ],
    )
    def test_mutating_sql_refused(self, sql):
        with pytest.raises(AmbientDbWriteUnderTest):
            _refuse(sql)

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT * FROM incidents",
            "  select count(*) from lessons",
            "WITH x AS (SELECT 1) SELECT * FROM x",
            "EXPLAIN SELECT 1",
        ],
    )
    def test_reads_pass_through(self, sql):
        _refuse(sql)  # must not raise

    def test_mutating_cte_refused(self):
        """Several writers use `WITH upd AS (UPDATE ... RETURNING) SELECT` —
        a leading-keyword check alone would wave those straight through."""
        with pytest.raises(AmbientDbWriteUnderTest):
            _refuse("WITH upd AS (UPDATE incidents SET x=1 RETURNING 1) SELECT * FROM upd")

    @pytest.mark.parametrize(
        "sql",
        [
            "WITH recent AS (SELECT id FROM incidents WHERE created_at > now()) SELECT * FROM recent",
            "WITH d AS (SELECT dropped_at FROM x) SELECT * FROM d",
            "WITH u AS (SELECT updated_at, inserted_by FROM y) SELECT * FROM u",
        ],
    )
    def test_readonly_cte_with_mutating_substrings_passes(self, sql):
        """`created_at` CONTAINS "CREATE" — and appears in 57 source files.

        A substring scan of the CTE body flags all of these as writes. That is
        not a soft failure: the guard raises a BaseException, so it tears
        through every `except Exception` and kills a legitimate read outright.
        Token-boundary matching is load-bearing, not tidiness."""
        _refuse(sql)  # must not raise

    def test_psycopg2_composable_write_is_refused(self):
        """The bypass this predicate was BUILT wrong for, first time around.

        `str()` on a psycopg2 Composable is a *repr* —
        `Composed([SQL('INSERT INTO '), Identifier('strategy_trials'), ...])` —
        so a leading-keyword check reads "COMPOSED" and passes the write
        through. `strategy_trials` is exactly the table the incident polluted.
        """
        from psycopg2 import sql as pgsql

        q = pgsql.SQL("INSERT INTO {} VALUES (1)").format(pgsql.Identifier("strategy_trials"))
        with pytest.raises(AmbientDbWriteUnderTest):
            _refuse(q)

    def test_psycopg2_composable_read_passes(self):
        from psycopg2 import sql as pgsql

        _refuse(pgsql.SQL("SELECT * FROM {}").format(pgsql.Identifier("incidents")))

    @pytest.mark.parametrize(
        "sql",
        [
            "-- back-fill the ledger\nINSERT INTO alpha_event_ledger VALUES (1)",
            "/* migration 059 */ UPDATE incidents SET x=1",
            b"INSERT INTO lessons VALUES (1)",
        ],
    )
    def test_writes_hidden_behind_comments_or_bytes_are_refused(self, sql):
        """psycopg2 accepts bytes, and a leading comment displaces the verb."""
        with pytest.raises(AmbientDbWriteUnderTest):
            _refuse(sql)

    def test_guard_is_a_baseexception(self):
        """Nearly every writer here is fail-soft and wraps DB work in
        `except Exception` ("the shadow path must never break trading"), so an
        Exception subclass would be swallowed and the guard silently inert —
        the exact failure mode it exists to prevent (same reasoning as #1568)."""
        assert issubclass(AmbientDbWriteUnderTest, BaseException)
        assert not issubclass(AmbientDbWriteUnderTest, Exception)


class TestProxyBehavior:
    def test_execute_refuses_writes_but_forwards_reads(self):
        inner = MagicMock()
        proxy = _WriteRefusingDb(inner)

        proxy.execute("SELECT 1")
        inner.execute.assert_called_once()

        with pytest.raises(AmbientDbWriteUnderTest):
            proxy.execute("INSERT INTO lessons VALUES (1)")

    def test_cursor_writes_refused_through_the_connection_path(self):
        """Most writers go through `with db.transaction() as conn, conn.cursor()`
        — guarding only the top-level helpers would miss them entirely."""
        inner = MagicMock()
        proxy = _WriteRefusingDb(inner)
        with proxy.transaction() as conn, conn.cursor() as cur:
            cur.execute("SELECT 1")
            with pytest.raises(AmbientDbWriteUnderTest):
                cur.execute("INSERT INTO chat_actions VALUES (1)")

    def test_unknown_attributes_delegate(self):
        inner = MagicMock()
        inner.some_helper.return_value = 7
        assert _WriteRefusingDb(inner).some_helper() == 7

    def test_connection_call_is_eager_not_deferred(self):
        """`tests/unit/monitoring/conftest.py` patches `get_connection` to RAISE
        ON CALL as its unit-isolation seam, and asserts that. Wrapping it in a
        @contextmanager would defer the call to __enter__ and silently disable
        that isolation — a real bug caught during this guard's development."""
        inner = MagicMock()
        inner.get_connection.side_effect = RuntimeError("unit isolation")
        with pytest.raises(RuntimeError, match="unit isolation"):
            _WriteRefusingDb(inner).get_connection()


class TestBypassSurface:
    """Escapes an expert panel raised on this PR, adjudicated against source.

    Each was checked against the real `SibylDatabase` surface rather than
    taken on authority — two were confirmed and named here, one was refuted
    (see `TestProductionSafety`)."""

    @pytest.mark.parametrize("attr", ["_fresh_connection", "_get_pool", "_return_connection"])
    def test_raw_handle_escapes_are_refused(self, attr):
        """CONFIRMED: `db._get_pool().getconn().cursor().execute("INSERT ...")`
        has no proxy anywhere in the path. A blanket `__getattr__` forwards
        these happily; the panel guessed the name (`db.pool`) wrong but the
        mechanism right."""
        proxy = _WriteRefusingDb(MagicMock())
        with pytest.raises(AmbientDbWriteUnderTest):
            getattr(proxy, attr)

    def test_inner_is_not_reachable_as_a_plain_attribute(self):
        """`db._inner` would hand back the unguarded database.

        Deliberately NOT a MagicMock: a mock auto-creates `_inner` and the
        assertion would pass for the wrong reason. A real `SibylDatabase` has
        no `_inner`, so the mangled name leaves nothing to reach."""

        class _Inner:  # stands in for SibylDatabase's attribute surface
            pass

        proxy = _WriteRefusingDb(_Inner())
        assert "_inner" not in vars(proxy)
        with pytest.raises(AttributeError):
            proxy._inner  # noqa: B018

    def test_bare_cursor_is_still_guarded(self):
        """CONFIRMED: `cur = conn.cursor()` (no `with`) at two real call sites
        — pg_event_bus.py:598 and calibration_tracker.py:355. Under a
        @contextmanager `cursor`, those got a _GeneratorContextManager whose
        `.execute` raises AttributeError, which the surrounding fail-soft
        handler swallows: the write vanishes and the guard reports nothing."""
        proxy = _WriteRefusingDb(MagicMock())
        with proxy.transaction() as conn:
            cur = conn.cursor()  # NOT a `with`
            cur.execute("SELECT 1")
            with pytest.raises(AmbientDbWriteUnderTest):
                cur.execute("INSERT INTO festina_fill_costs VALUES (1)")

    def test_copy_and_callproc_paths_are_refused(self):
        """These never route their SQL through `execute`, so `__getattr__`
        would forward them to the raw cursor — yet "COPY" is in _MUTATING_SQL,
        so blocking it is explicitly intended."""
        proxy = _WriteRefusingDb(MagicMock())
        with proxy.transaction() as conn:
            cur = conn.cursor()
            with pytest.raises(AmbientDbWriteUnderTest):
                cur.copy_expert("COPY strategy_trials FROM STDIN", None)
            with pytest.raises(AmbientDbWriteUnderTest):
                cur.copy_from(None, "strategy_trials")
            with pytest.raises(AmbientDbWriteUnderTest):
                cur.callproc("some_writer")

    def test_proxy_covers_the_whole_write_surface(self):
        """Meta-test: the sweep could only measure paths the proxy intercepts.

        If someone adds a writer to `SibylDatabase`, the proxy must grow with
        it — otherwise the guard silently stops covering the new path and no
        existing test notices. Every public name must be wrapped or explicitly
        reviewed as read-only."""
        from sibyl.db import SibylDatabase

        read_only = {
            "fetch_one",
            "fetch_all",
            "fetch_one_dict",
            "fetch_all_dicts",
            "dsn",
            "pool_stats",
            "close",
            "from_env",
        }
        wrapped = {"execute", "execute_returning", "transaction", "get_connection"}
        public = {n for n in dir(SibylDatabase) if not n.startswith("_")}
        assert public <= (wrapped | read_only), (
            f"unreviewed SibylDatabase surface: {sorted(public - wrapped - read_only)} — "
            "wrap it in _WriteRefusingDb or add it to read_only after confirming it cannot write"
        )


class TestProductionSafety:
    """REFUTED, with evidence: four panel legs called the arming predicate a
    production-outage vector — a daemon started from a shell that had exported
    PYTEST_CURRENT_TEST would refuse every live write (a BaseException, so
    fail-soft handlers cannot catch it).

    It does not, because arming requires BOTH the env var AND pytest actually
    being imported, and no production import path pulls pytest in (verified
    across live_trader, scoreboard, lessons, chat_ops, research.queue,
    risk_manager, festina.fill_costs). These tests exist so a later edit
    cannot quietly drop half the predicate and reintroduce the vector."""

    def test_env_var_alone_does_not_arm_the_guard(self, monkeypatch):
        """The daemon-inherits-a-leaked-env-var case."""
        import sibyl.db as db_mod

        monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/foo.py::bar (call)")
        monkeypatch.setattr(db_mod.sys, "modules", {k: v for k, v in sys.modules.items()})
        db_mod.sys.modules.pop("pytest", None)
        assert db_mod._ambient_writes_forbidden() is False

    def test_pytest_imported_alone_does_not_arm_the_guard(self, monkeypatch):
        """A process that merely imports pytest is not running a test."""
        import sibyl.db as db_mod

        monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
        assert db_mod._ambient_writes_forbidden() is False

    def test_explicit_opt_out_disarms_the_guard(self, monkeypatch):
        import sibyl.db as db_mod

        monkeypatch.setenv(db_mod._ALLOW_AMBIENT_ENV, "1")
        assert db_mod._ambient_writes_forbidden() is False


class TestAmbientProxyPredicate:
    """`is_ambient_test_proxy` lets a conftest seal a writer ONLY when it
    resolved the ambient pool, so tests that inject their own db double (the
    correct pattern) keep the real method and their SQL assertions."""

    def test_true_for_the_proxy(self):
        assert is_ambient_test_proxy(_WriteRefusingDb(MagicMock())) is True

    def test_false_for_an_injected_double(self):
        assert is_ambient_test_proxy(MagicMock()) is False
        assert is_ambient_test_proxy(None) is False


class TestIntegrationExemption:
    """Integration tests SHOULD write — they run against a throwaway devdb.

    The guard refused their legitimate INSERTs until the root conftest armed
    `SIBYL_ALLOW_AMBIENT_DB_IN_TESTS` for integration-marked items. The local
    unit run could not catch that (default addopts deselect integration); CI's
    integration job did. The marked test below therefore runs in exactly the
    job that regressed.
    """

    @pytest.mark.integration
    def test_integration_marked_test_stands_the_guard_down(self):
        from sibyl.db import _ALLOW_AMBIENT_ENV, _ambient_writes_forbidden

        assert os.environ.get(_ALLOW_AMBIENT_ENV) == "1"
        assert _ambient_writes_forbidden() is False

    def test_unit_test_keeps_the_guard_armed(self):
        """Also pins the teardown: in a mixed `-o addopts=` run this must hold
        even when an integration test ran immediately before."""
        from sibyl.db import _ALLOW_AMBIENT_ENV, _ambient_writes_forbidden

        assert os.environ.get(_ALLOW_AMBIENT_ENV) is None
        assert _ambient_writes_forbidden() is True


class TestGuardIsArmedInThisSuite:
    def test_get_db_returns_a_refusing_proxy_under_pytest(self):
        """End-to-end: the guard is actually armed for this very test run."""
        from sibyl.db import get_db

        assert is_ambient_test_proxy(get_db()), "ambient write guard is NOT armed"

    def test_singleton_identity_holds(self):
        """Several callers cache the handle and compare identity, so the proxy
        must be memoized rather than rebuilt per call."""
        from sibyl.db import get_db

        assert get_db() is get_db()
