"""RSI S3a-1 on REAL PostgreSQL: migration 072, the look-1 store, and transition().

What the unit fakes model and only PostgreSQL can prove:
- 072's DDL applies, its append-only triggers refuse UPDATE / DELETE / TRUNCATE, and its
  partial unique indexes exist (one paper_active per domain, one weather shadow);
- ``record_first`` writes the store row and its research_verdicts copy in ONE
  transaction, and a failing archive insert leaves neither;
- ``transition()`` against the real SQL: version binding, ``require_tier_empty``, the log
  row in the same transaction, and a TRUE two-connection race, where the partial unique
  index turns the loser into False (pgcode 23505);
- ``transition(then=...)`` (RSI S3a-1 (b)): the weather flip's pre-registration commits
  with it, and a failing one leaves nothing;
- the collisions, FORCED (a hook pauses a writer right after its tier check):
  ``require_tier_empty`` writers queue on the (domain, tier) advisory lock, and a writer
  that bypasses ``transition()`` is refused by 072's index;
- 072 against a POPULATED registry in gmk's shape, and its refusal of two paper_active in
  one domain; the downgrade's refusal while either table holds a row; and a weather flip
  with no 072 at all, which fails closed.

It never touches the shared database's own tables. It runs in a throwaway schema
``s3a1_itest_<hex>``, holding copies of ``model_registry``, ``research_verdicts`` and
``promotion_trial_registry`` (``LIKE public.… INCLUDING ALL``), where migration 072's own
``upgrade()`` runs. Every connection's search path is that schema ALONE (never
``public``, where CI has applied 072 itself), and the schema is dropped at the end. ``LIKE`` copies a ``serial`` column's default, which still names the PUBLIC
sequence, so each such column is re-pointed at a schema-local sequence first: a copy never
advances a shared sequence.
"""

from __future__ import annotations

import importlib.util
import os
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.integration

_REPO = Path(__file__).resolve().parents[2]


def _unavailable(reason: str) -> None:
    if os.environ.get("CI") == "true":
        pytest.fail(f"{reason}: the real-PG S3a-1 tests must run in CI, not skip")
    pytest.skip(reason)


class _SchemaDb:
    """The ``sibyl.db`` surface the store and the registry use, on connections whose
    search path is the throwaway schema."""

    def __init__(self, url: str, schema: str) -> None:
        self.url, self.schema = url, schema

    def _connect(self) -> Any:
        import psycopg2

        conn = psycopg2.connect(self.url)
        with conn.cursor() as cur:
            cur.execute(f"SET search_path TO {self.schema}")
        conn.commit()
        return conn

    @contextmanager
    def transaction(self) -> Any:
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def fetch_one_dict(self, query: str, params: Any = None) -> Any:
        import psycopg2.extras

        conn = self._connect()
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(query, params)
                row = cur.fetchone()
                return dict(row) if row else None
        finally:
            conn.close()

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        import psycopg2.extras

        conn = self._connect()
        try:
            with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
                cur.execute(query, params)
                return [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

    def execute(self, query: str, params: Any = None) -> None:
        with self.transaction() as conn, conn.cursor() as cur:
            cur.execute(query, params)

    def execute_returning(self, query: str, params: Any = None) -> Any:
        """``sibyl.db``'s: one statement in its own transaction, its first row or None."""
        with self.transaction() as conn, conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchone()


_COPIED = ("model_registry", "research_verdicts", "promotion_trial_registry")


def _local_sequences(cur: Any, schema: str, table: str) -> None:
    """Re-point every ``nextval(...)`` default of the copy at a sequence in ``schema``."""
    cur.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = %s "
        "AND table_name = %s AND column_default LIKE 'nextval(%%'",
        (schema, table),
    )
    for (column,) in cur.fetchall():
        seq = f"{schema}.{table}_{column}_seq"
        cur.execute(f"CREATE SEQUENCE {seq} OWNED BY {schema}.{table}.{column}")
        cur.execute(
            f"ALTER TABLE {schema}.{table} ALTER COLUMN {column} SET DEFAULT nextval('{seq}')"
        )


_TIER_INDEXES_SQL = """
    SELECT c.relname
    FROM pg_index i
    JOIN pg_class c ON c.oid = i.indexrelid
    JOIN pg_class tb ON tb.oid = i.indrelid
    JOIN pg_namespace n ON n.oid = tb.relnamespace
    WHERE n.nspname = %s AND tb.relname = 'model_registry' AND i.indpred IS NOT NULL
      AND (pg_get_expr(i.indpred, i.indrelid) LIKE '%%paper_active%%'
           OR pg_get_expr(i.indpred, i.indrelid) LIKE '%%shadow_production%%')
    ORDER BY 1
"""


def _tier_index_names(cur: Any, schema: str) -> list[str]:
    """Every partial index on ``schema.model_registry`` that holds a 072 tier."""
    cur.execute(_TIER_INDEXES_SQL, (schema,))
    return [r[0] for r in cur.fetchall()]


def _tier_indexes(sdb: Any) -> list[str]:
    return [r["relname"] for r in sdb.fetch_all_dicts(_TIER_INDEXES_SQL, (sdb.schema,))]


class _Op:
    """Just enough of alembic's ``op`` to run 072's ``upgrade()`` / ``downgrade()`` on one
    cursor."""

    def __init__(self, cur: Any) -> None:
        self.cur = cur

    def execute(self, sql: str) -> None:
        self.cur.execute(sql)


def _m072() -> Any:
    spec = importlib.util.spec_from_file_location(
        "m072", _REPO / "migrations" / "versions" / "072_live_gate_decisions.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _run_072(sdb: Any, step: str) -> None:
    """Run 072's ``upgrade`` or ``downgrade`` in ``sdb``'s schema, in one transaction."""
    mod = _m072()
    with sdb.transaction() as conn, conn.cursor() as cur:
        mod.op = _Op(cur)
        getattr(mod, step)()


@contextmanager
def _schema_ctx(*, populate: Any = None, run_072: bool = True) -> Any:
    """A throwaway schema: the copies (with schema-local sequences, and WITHOUT any 072
    tier index), then ``populate(sdb)`` if given, then 072's ``upgrade()`` unless
    ``run_072`` is False. Dropped at the end, whatever happened."""
    psycopg2 = pytest.importorskip("psycopg2")
    from sibyl.db import SibylDatabaseConfig

    url = SibylDatabaseConfig.from_env().to_url()
    try:
        admin = psycopg2.connect(url)
    except Exception as exc:  # noqa: BLE001
        _unavailable(f"no database: {type(exc).__name__}")
    schema = f"s3a1_itest_{uuid.uuid4().hex[:10]}"
    sdb = _SchemaDb(url, schema)
    try:
        with admin.cursor() as cur:
            for table in _COPIED:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    _unavailable(f"public.{table} absent (its migration is not applied)")
            cur.execute(f"CREATE SCHEMA {schema}")
            for table in _COPIED:
                cur.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)")
                _local_sequences(cur, schema, table)
            # Where public is already AT 072 (CI after merge), INCLUDING ALL copies its tier
            # indexes too, and every test below would prove them by the COPY's indexes.
            for name in _tier_index_names(cur, schema):
                cur.execute(f"DROP INDEX {schema}.{name}")
        admin.commit()
        if populate is not None:
            populate(sdb)
        if run_072:
            _run_072(sdb, "upgrade")
        yield sdb
    finally:
        admin.rollback()
        with admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.commit()
        admin.close()


@pytest.fixture
def sdb() -> Any:
    """A FRESH throwaway schema per test: order-independent (pytest-randomly reorders)."""
    with _schema_ctx() as db:
        yield db


class _Hooked(_SchemaDb):
    """``_SchemaDb`` whose cursors call ``hook(statement)`` after every statement: a test
    pauses a writer at an exact point of its transaction."""

    def __init__(self, url: str, schema: str, hook: Any, pids: list[int] | None = None) -> None:
        super().__init__(url, schema)
        self.hook, self.pids = hook, pids

    @contextmanager
    def transaction(self) -> Any:
        with super().transaction() as conn:
            if self.pids is not None:
                self.pids.append(conn.get_backend_pid())
            yield _HookedConn(conn, self.hook)


class _HookedConn:
    def __init__(self, conn: Any, hook: Any) -> None:
        self._conn, self._hook = conn, hook

    @contextmanager
    def cursor(self, *a: Any, **kw: Any) -> Any:
        with self._conn.cursor(*a, **kw) as cur:
            yield _HookedCursor(cur, self._hook)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class _HookedCursor:
    def __init__(self, cur: Any, hook: Any) -> None:
        self._cur, self._hook = cur, hook

    def execute(self, query: str, params: Any = None) -> None:
        self._cur.execute(query, params)
        self._hook(" ".join(query.split()))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._cur, name)


#: transition()'s tier check (the statement after which the forced tests pause a writer).
_TIER_CHECK = "SELECT model_id FROM model_registry WHERE domain"


def _register(
    sdb: Any, model_id: str, status: str, *, version: int = 1, domain: str = "weather"
) -> None:
    from sibyl.models.registry import ModelEntry, ModelRegistry

    ModelRegistry(backend="pg", db=sdb).register(
        ModelEntry(
            model_id=model_id,
            domain=domain,
            version=version,
            path=f"models/{model_id}",
            status=status,
            trained_at="2026-09-28T06:42:00+00:00",
            registered_at="2026-09-28T06:42:00+00:00",
            n_features=2,
            features=["incumbent_p_yes", "yes_mid"],
        )
    )


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


# ── 072 ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("table", ["live_gate_decisions", "model_registry_transitions"])
@pytest.mark.parametrize(
    "stmt", ["UPDATE {t} SET written_by = 'x'", "DELETE FROM {t}", "TRUNCATE {t}"]
)
def test_072s_tables_are_append_only(sdb: Any, table: str, stmt: str) -> None:
    """A row-level trigger fires only on a row, so each table gets one first (TRUNCATE's
    trigger is statement-level)."""
    import psycopg2

    if table == "live_gate_decisions":
        from sibyl.autopilot import look1_decisions as L

        assert L.record_first(sdb, _record(_uid("theta_ao"), "PASS"))
    else:
        sdb.execute(
            "INSERT INTO model_registry_transitions (model_id, model_version, domain, "
            "from_status, to_status, written_by) VALUES ('m', 1, 'weather', 'a', 'b', 't')"
        )
    with pytest.raises(psycopg2.Error, match="append-only"):
        sdb.execute(stmt.format(t=table))


def test_072s_partial_unique_indexes_exist(sdb: Any) -> None:
    rows = sdb.fetch_all_dicts(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = %s AND tablename = 'model_registry'",
        (sdb.schema,),
    )
    defs = {r["indexname"]: r["indexdef"] for r in rows}
    assert "WHERE (status = 'paper_active'::text)" in defs["idx_model_registry_domain_paper_active"]
    weather = defs["idx_model_registry_weather_shadow"]
    assert "shadow_production" in weather and "weather" in weather


# ── the store ───────────────────────────────────────────────────────────────────────


def _record(model_id: str, outcome: str, sha: str = "a" * 64) -> Any:
    from sibyl.autopilot.look1_decisions import Look1Record

    return Look1Record(
        domain="weather",
        model_id=model_id,
        model_version=1,
        metric_kind="weather_event_brier_look1",
        outcome=outcome,
        reason_code=f"{outcome.lower()}_superiority",
        event_set_sha256=sha,
        window_start="2026-10-19T06:30:00+00:00",
        window_end="2026-11-02T06:30:00+00:00",
        detail={"bar": {"min_n": 60, "superiority_n": 60}, "n_observations": 60},
    )


def test_the_first_durable_decision_and_its_archive_copy_on_real_pg(sdb: Any) -> None:
    from sibyl.autopilot import look1_decisions as L

    mid = _uid("theta_pg")
    assert L.record_first(sdb, _record(mid, "PASS")) is True
    assert L.record_first(sdb, _record(mid, "FAIL", sha="b" * 64)) is True  # a drifted recompute
    first = L.read_first(sdb, _record(mid, "PASS").key)
    assert (first.outcome, first.event_set_sha256) == ("PASS", "a" * 64)
    assert first.decided_at is not None
    rows = sdb.fetch_all_dicts(
        "SELECT outcome, reason_code, stage, n_observations FROM research_verdicts "
        "WHERE idempotency_key = %s",
        (first.key,),
    )
    assert rows == [
        {
            "outcome": "PASS",
            "reason_code": "pass_superiority",
            "stage": "live_look1",
            "n_observations": 60,
        }
    ]


def test_a_failing_archive_insert_leaves_neither_row_on_real_pg(sdb: Any, monkeypatch) -> None:
    from sibyl.autopilot import look1_decisions as L
    from sibyl.research import verdicts

    def broken(cur: Any, **fields: Any) -> Any:
        cur.execute("SELECT 1/0")  # a real server-side error inside the transaction

    monkeypatch.setattr(L, "insert_verdict_on", broken)
    mid = _uid("theta_pg_fail")
    assert L.record_first(sdb, _record(mid, "FAIL")) is False
    assert L.read_first(sdb, _record(mid, "FAIL").key) is L.ABSENT
    assert verdicts  # (the real writer is untouched by this monkeypatch)


# ── transition() ────────────────────────────────────────────────────────────────────


def test_transition_on_real_pg(sdb: Any) -> None:
    from sibyl.models.registry import ModelRegistry

    reg = ModelRegistry(backend="pg", db=sdb)
    a = _uid("theta_tr")
    _register(sdb, a, "shadow_production")
    assert (
        reg.transition(a, version=2, expected="shadow_production", to="deprecated", by="t") is False
    )
    assert reg.transition(a, version=1, expected="experimental", to="deprecated", by="t") is False
    assert reg.transition(a, version=1, expected="shadow_production", to="paper_active",
                          require_tier_empty=True, by="auto:canary", reason="look-1 PASS")  # fmt: skip
    assert reg.get(a).status == "paper_active"
    (t,) = reg.transitions(a, 1)
    assert (t.from_status, t.to_status, t.written_by, t.reason) == (
        "shadow_production", "paper_active", "auto:canary", "look-1 PASS",
    )  # fmt: skip
    assert reg.transition(a, version=1, expected="paper_active", to="deprecated", by="t")
    assert [t.to_status for t in reg.transitions(a, 1)] == ["paper_active", "deprecated"]


def test_require_tier_empty_refuses_a_held_tier_on_real_pg(sdb: Any) -> None:
    """The run that motivated the per-test schema: a paper_active holder left by another
    test made this very call return False. That False is the contract; pin it."""
    from sibyl.models.registry import ModelRegistry

    reg = ModelRegistry(backend="pg", db=sdb)
    holder, a = _uid("theta_hold"), _uid("theta_tr")
    _register(sdb, holder, "paper_active")
    _register(sdb, a, "shadow_production")
    assert reg.transition(a, version=1, expected="shadow_production", to="paper_active",
                          require_tier_empty=True, by="auto:canary") is False  # fmt: skip
    assert (reg.get(a).status, reg.get(holder).status) == ("shadow_production", "paper_active")
    assert reg.transitions(a, 1) == []


def test_require_tier_empty_holds_where_no_index_backs_it_on_real_pg(sdb: Any) -> None:
    """072 indexes paper_active and the WEATHER shadow tier only (hedging holds 3 shadows).
    On crypto's shadow tier the holder check alone keeps ``require_tier_empty`` true."""
    from sibyl.models.registry import ModelRegistry

    reg = ModelRegistry(backend="pg", db=sdb)
    holder, b = _uid("crypto_hold"), _uid("crypto_b")
    _register(sdb, holder, "shadow_production", domain="crypto")
    _register(sdb, b, "experimental", domain="crypto")
    assert reg.transition(b, version=1, expected="experimental", to="shadow_production",
                          require_tier_empty=True, by="t") is False  # fmt: skip
    assert (reg.get(b).status, reg.get(holder).status) == ("experimental", "shadow_production")


def _transition_in_thread(sdb: Any, hook: Any, results: dict[str, Any], model_id: str,
                          pids: list[int] | None = None, **kw: Any) -> threading.Thread:  # fmt: skip
    from sibyl.models.registry import ModelRegistry

    def run() -> None:
        try:
            results[model_id] = ModelRegistry(
                backend="pg", db=_Hooked(sdb.url, sdb.schema, hook, pids)
            ).transition(model_id, version=1, by="race", **kw)
        except Exception as exc:  # noqa: BLE001
            results[model_id] = exc

    th = threading.Thread(target=run)
    th.start()
    return th


def _waits_on_the_advisory_lock(sdb: Any, pid: int, timeout: float = 20.0) -> bool:
    """Poll ``pg_stat_activity`` until backend ``pid`` is waiting on an advisory lock."""
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = sdb.fetch_one_dict(
            "SELECT wait_event_type, wait_event FROM pg_stat_activity WHERE pid = %s", (pid,)
        )
        if row and (row["wait_event_type"], row["wait_event"]) == ("Lock", "advisory"):
            return True
        time.sleep(0.05)
    return False


def test_two_require_tier_empty_writers_are_serialised_by_the_tier_lock_on_real_pg(
    sdb: Any,
) -> None:
    """FORCED: writer A is paused right after its tier check (it saw the tier empty),
    holding the (domain, tier) advisory lock. Writer B is then OBSERVED waiting on that
    advisory lock (pg_stat_activity: Lock/advisory), never at its own check, and after A
    commits its check sees A. On crypto's shadow tier, which NO index backs, the lock is
    the only thing between them and two holders."""
    a, b = _uid("crypto_ra"), _uid("crypto_rb")
    _register(sdb, a, "experimental", domain="crypto")
    _register(sdb, b, "experimental", domain="crypto")
    a_checked, release_a, b_checked = threading.Event(), threading.Event(), threading.Event()

    def hook_a(q: str) -> None:
        if q.startswith(_TIER_CHECK):
            a_checked.set()
            assert release_a.wait(30)

    def hook_b(q: str) -> None:
        if q.startswith(_TIER_CHECK):
            b_checked.set()

    results: dict[str, Any] = {}
    b_pids: list[int] = []
    kw = {"expected": "experimental", "to": "shadow_production", "require_tier_empty": True}
    threads = [_transition_in_thread(sdb, hook_a, results, a, **kw)]
    try:
        assert a_checked.wait(30)
        threads.append(_transition_in_thread(sdb, hook_b, results, b, pids=b_pids, **kw))
        for _ in range(400):
            if b_pids:
                break
            threading.Event().wait(0.05)
        assert b_pids, "B never opened its transaction"
        b_waited = _waits_on_the_advisory_lock(sdb, b_pids[0])
        b_checked_while_a_held = b_checked.is_set()
    finally:
        release_a.set()
        for th in threads:
            th.join(60)
    assert b_waited, "B was never seen waiting on the (domain, tier) advisory lock"
    assert not b_checked_while_a_held, "B's tier check ran while A held the tier lock"
    assert results == {a: True, b: False}, results
    holders = sdb.fetch_all_dicts(
        "SELECT model_id FROM model_registry WHERE domain = 'crypto' "
        "AND status = 'shadow_production'"
    )
    assert holders == [{"model_id": a}]


def test_lock_keys_queue_a_transition_behind_the_family_registration_lock_on_real_pg(
    sdb: Any,
) -> None:
    """RSI S3, FORCED: another connection holds the weather family's registration lock,
    exactly as ``register_counted(lock_key=FAMILY_TAG)`` holds it while it reads every row.
    A transition with ``lock_keys=(FAMILY_TAG,)`` (Edge A's, the flip's) is OBSERVED waiting
    on an advisory lock before it has run any other statement: no source-row read, no row
    lock. When the holder commits it proceeds and moves."""
    from sibyl.models.registry import ModelRegistry, _advisory_key
    from sibyl.research.weather_predictor import FAMILY_TAG

    a = _uid("theta_lk")
    _register(sdb, a, "shadow_production")
    seen: list[str] = []
    results: dict[str, Any] = {}
    pids: list[int] = []
    holder = sdb._connect()
    threads: list[threading.Thread] = []
    try:
        with holder.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_advisory_key(FAMILY_TAG),))
        threads.append(
            _transition_in_thread(
                sdb,
                seen.append,
                results,
                a,
                pids=pids,
                expected="shadow_production",
                to="paper_active",
                require_tier_empty=True,
                lock_keys=(FAMILY_TAG,),
            )
        )
        for _ in range(400):
            if pids:
                break
            threading.Event().wait(0.05)
        assert pids, "the transition never opened its transaction"
        waited = _waits_on_the_advisory_lock(sdb, pids[0])
        seen_while_held = list(seen)
    finally:
        holder.commit()
        holder.close()
        for th in threads:
            th.join(60)
    assert waited, "the transition was never seen waiting on the family lock"
    assert seen_while_held == [], seen_while_held
    assert results == {a: True}, results
    assert seen[0].startswith("SELECT pg_advisory_xact_lock(%s)"), seen
    assert seen[1].startswith("SELECT domain FROM model_registry"), seen
    assert ModelRegistry(backend="pg", db=sdb).get(a).status == "paper_active"


def test_a_writer_bypassing_transition_is_refused_by_the_index_on_real_pg(sdb: Any) -> None:
    """FORCED: A (a transition() into weather paper_active) is paused right after its tier
    check saw it empty. A writer that bypasses transition() (a raw UPDATE, as promote() or
    a manual CLI promote would do) takes no lock and commits θ_b into paper_active. A's
    UPDATE then hits 072's partial unique index: unique_violation, False, rolled back.
    Never two holders."""
    import psycopg2  # noqa: F401 (the driver the fixture connected with)

    from sibyl.models.registry import ModelRegistry

    a, b = _uid("theta_ra"), _uid("theta_rb")
    _register(sdb, a, "shadow_production")
    _register(sdb, b, "experimental")
    a_checked, release_a = threading.Event(), threading.Event()

    def hook_a(q: str) -> None:
        if q.startswith(_TIER_CHECK):
            a_checked.set()
            assert release_a.wait(30)

    results: dict[str, Any] = {}
    ta = _transition_in_thread(sdb, hook_a, results, a, expected="shadow_production",
                               to="paper_active", require_tier_empty=True)  # fmt: skip
    assert a_checked.wait(30)
    sdb.execute("UPDATE model_registry SET status = 'paper_active' WHERE model_id = %s", (b,))
    release_a.set()
    ta.join(60)
    assert results == {a: False}, results
    reg = ModelRegistry(backend="pg", db=sdb)
    assert (reg.get(a).status, reg.get(b).status) == ("shadow_production", "paper_active")
    assert reg.transitions(a, 1) == []


def test_the_weather_shadow_index_refuses_a_second_weather_shadow_on_real_pg(sdb: Any) -> None:
    """072's weather index, exercised: a second weather shadow_production row is refused,
    by a raw UPDATE (unique_violation) and through transition() (False). CONTROL: it is
    weather-only, so crypto and hedging take several shadows."""
    import psycopg2

    from sibyl.models.registry import ModelRegistry

    reg = ModelRegistry(backend="pg", db=sdb)
    a, b = _uid("theta_s1"), _uid("theta_s2")
    _register(sdb, a, "shadow_production")
    _register(sdb, b, "experimental")
    with pytest.raises(psycopg2.errors.UniqueViolation):
        sdb.execute("UPDATE model_registry SET status = 'shadow_production' WHERE model_id = %s",
                    (b,))  # fmt: skip
    assert reg.transition(b, version=1, expected="experimental", to="shadow_production",
                          by="t") is False  # fmt: skip
    assert reg.get(b).status == "experimental"
    for domain, n in (("crypto", 2), ("hedging", 3)):
        for i in range(n):
            _register(sdb, _uid(f"{domain}_{i}"), "shadow_production", domain=domain)
    counts = sdb.fetch_all_dicts(
        "SELECT domain, count(*) AS n FROM model_registry WHERE status = 'shadow_production' "
        "GROUP BY domain ORDER BY domain"
    )
    assert counts == [{"domain": "crypto", "n": 2}, {"domain": "hedging", "n": 3},
                      {"domain": "weather", "n": 1}]  # fmt: skip


# ── transition(then=...): the weather flip and its pre-registration (RSI S3a-1 (b)) ─────


def _trial_kw(model_id: str) -> dict[str, Any]:
    from sibyl.autopilot.live_confirmation import LiveGateConfig

    return {"model_id": model_id, "model_version": 1, "domain": "weather",
            "incumbent_id": "weather_v2", "incumbent_version": 2,
            "config": LiveGateConfig(min_n=60, superiority_n=60)}  # fmt: skip


def _trials(sdb: Any, model_id: str) -> list[dict[str, Any]]:
    return sdb.fetch_all_dicts(
        "SELECT model_id, incumbent_id, metric_kind FROM promotion_trial_registry "
        "WHERE model_id = %s",
        (model_id,),
    )


def test_the_flip_and_its_pre_registration_commit_together_on_real_pg(sdb: Any) -> None:
    from sibyl.autopilot.live_confirmation import pre_register_trial_on
    from sibyl.models.registry import ModelRegistry

    reg = ModelRegistry(backend="pg", db=sdb)
    a = _uid("theta_flip")
    _register(sdb, a, "experimental")
    assert reg.transition(
        a, version=1, expected="experimental", to="shadow_production", require_tier_empty=True,
        by="auto:tournament", then=lambda cur: pre_register_trial_on(cur, **_trial_kw(a)),
    )  # fmt: skip
    assert reg.get(a).status == "shadow_production"
    assert [t.to_status for t in reg.transitions(a, 1)] == ["shadow_production"]
    assert _trials(sdb, a) == [
        {"model_id": a, "incumbent_id": "weather_v2", "metric_kind": "weather_event_brier_look1"}
    ]


def test_a_failing_pre_registration_leaves_nothing_on_real_pg(sdb: Any) -> None:
    """The trial row is written, then a real server-side error: the status, the log row
    and the trial row all roll back together."""
    from sibyl.autopilot.live_confirmation import pre_register_trial_on
    from sibyl.models.registry import ModelRegistry, TransitionSideEffectFailed

    reg = ModelRegistry(backend="pg", db=sdb)
    a = _uid("theta_noflip")
    _register(sdb, a, "experimental")

    def then(cur: Any) -> None:
        pre_register_trial_on(cur, **_trial_kw(a))
        cur.execute("SELECT 1/0")

    with pytest.raises(TransitionSideEffectFailed):
        reg.transition(a, version=1, expected="experimental", to="shadow_production",
                       require_tier_empty=True, by="auto:tournament", then=then)  # fmt: skip
    assert reg.get(a).status == "experimental"
    assert reg.transitions(a, 1) == [] and _trials(sdb, a) == []


def test_the_copies_never_draw_from_a_shared_sequence(sdb: Any) -> None:
    """The fixture's own guard: every sequence a copy's column default depends on lives in
    the throwaway schema, so the tests above never advance the shared database's. Resolved
    through pg_depend: a regclass PRINTS unqualified whenever it is on the search path."""
    rows = sdb.fetch_all_dicts(
        "SELECT c.relname AS table_name, sn.nspname AS seq_schema "
        "FROM pg_attrdef d "
        "JOIN pg_class c ON c.oid = d.adrelid "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_depend dep ON dep.classid = 'pg_attrdef'::regclass AND dep.objid = d.oid "
        "  AND dep.refclassid = 'pg_class'::regclass "
        "JOIN pg_class s ON s.oid = dep.refobjid AND s.relkind = 'S' "
        "JOIN pg_namespace sn ON sn.oid = s.relnamespace "
        "WHERE n.nspname = %s",
        (sdb.schema,),
    )
    assert {r["table_name"] for r in rows} >= {"research_verdicts", "promotion_trial_registry"}
    assert {r["seq_schema"] for r in rows} == {sdb.schema}, rows


# ── 072 against real data, its downgrade, and no 072 at all (panel round 1) ──────────────

#: gmk's model_registry, rows per (domain, status), 867 rows: a read-only count
#: (``SELECT domain, status, count(*) FROM model_registry GROUP BY 1, 2`` in sibyl-db-1) at
#: 2026-09-30 03:26:31Z. No paper_active anywhere, no weather shadow; hedging holds 3
#: shadows. 072 must apply to exactly this.
_GMK_SHAPE = {
    ("crypto", "deprecated"): 246, ("crypto", "experimental"): 307, ("crypto", "failed"): 3,
    ("crypto", "production"): 1, ("crypto", "shadow_production"): 1,
    ("economics", "deprecated"): 5, ("economics", "production"): 1,
    ("equities", "deprecated"): 58, ("equities", "experimental"): 21,
    ("equities", "production"): 1,
    ("hedging", "experimental"): 1, ("hedging", "shadow_production"): 3,
    ("mlb", "deprecated"): 6, ("mlb", "experimental"): 73,
    ("nfl", "deprecated"): 18, ("nfl", "experimental"): 47, ("nfl", "production"): 1,
    ("nhl", "deprecated"): 3, ("nhl", "experimental"): 16, ("nhl", "production"): 1,
    ("rstrat", "experimental"): 40,
    ("weather", "deprecated"): 1, ("weather", "experimental"): 12, ("weather", "production"): 1,
}  # fmt: skip


def _populate(shape: dict[tuple[str, str], int]) -> Any:
    """Rows in ``shape``, through the registry's own upsert, in ONE transaction."""
    from sibyl.models.registry import ModelEntry, ModelRegistry

    def populate(sdb: Any) -> None:
        with sdb.transaction() as conn, conn.cursor() as cur:
            for (domain, status), n in shape.items():
                for i in range(n):
                    mid = f"{domain}_{status}_{i}"
                    entry = ModelEntry(
                        model_id=mid, domain=domain, version=1, path=f"models/{mid}",
                        status=status, trained_at="2026-09-28T06:42:00+00:00",
                        registered_at="2026-09-28T06:42:00+00:00", n_features=1,
                        features=["x"],
                    )  # fmt: skip
                    cur.execute(ModelRegistry._UPSERT_SQL, ModelRegistry._upsert_params(entry))

    return populate


def _exists(sdb: Any, name: str) -> bool:
    row = sdb.fetch_one_dict("SELECT to_regclass(%s) AS r", (f"{sdb.schema}.{name}",))
    return row["r"] is not None


def test_072_applies_to_a_registry_in_gmks_shape_and_moves_no_row() -> None:
    with _schema_ctx(populate=_populate(_GMK_SHAPE), run_072=False) as sdb:
        assert _tier_indexes(sdb) == [], "the copy carries a tier index before 072 ran"
        _run_072(sdb, "upgrade")
        counts = sdb.fetch_all_dicts(
            "SELECT domain, status, count(*) AS n FROM model_registry GROUP BY domain, status"
        )
        assert {(r["domain"], r["status"]): r["n"] for r in counts} == _GMK_SHAPE
        assert _tier_indexes(sdb) == [
            "idx_model_registry_domain_paper_active",
            "idx_model_registry_weather_shadow",
        ]
        assert _exists(sdb, "live_gate_decisions") and _exists(sdb, "model_registry_transitions")


@pytest.mark.parametrize(
    "shape",
    [{("weather", "paper_active"): 2}, {("weather", "shadow_production"): 2}],
    ids=["two-paper-active", "two-weather-shadows"],
)
def test_072_refuses_a_registry_its_indexes_cannot_hold(shape: dict[tuple[str, str], int]) -> None:
    """A registry already holding two rows in an indexed tier: the upgrade FAILS (the index
    cannot build) instead of quietly leaving the tier unguarded. Populated OUTSIDE the
    ``raises``, so only the upgrade can satisfy it."""
    import psycopg2

    with _schema_ctx(populate=_populate(shape), run_072=False) as sdb:
        assert _tier_indexes(sdb) == []
        with pytest.raises(psycopg2.errors.UniqueViolation):
            _run_072(sdb, "upgrade")
        assert _tier_indexes(sdb) == []


@pytest.mark.parametrize("table", ["live_gate_decisions", "model_registry_transitions"])
def test_the_downgrade_refuses_while_either_table_holds_a_row(
    sdb: Any, monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    import psycopg2

    from sibyl.autopilot import look1_decisions as L

    env = _m072().DROP_POPULATED_ENV
    monkeypatch.delenv(env, raising=False)
    if table == "live_gate_decisions":
        assert L.record_first(sdb, _record(_uid("theta_dg"), "PASS"))
        counts = "holds 1 row(s) and model_registry_transitions 0 row(s)"
    else:
        sdb.execute(
            "INSERT INTO model_registry_transitions (model_id, model_version, domain, "
            "from_status, to_status, written_by) VALUES ('m', 1, 'weather', 'a', 'b', 't')"
        )
        counts = "holds 0 row(s) and model_registry_transitions 1 row(s)"
    with pytest.raises(psycopg2.Error, match="072 downgrade REFUSED") as refused:
        _run_072(sdb, "downgrade")
    assert counts in str(refused.value)
    for name in ("live_gate_decisions", "model_registry_transitions",
                 "idx_model_registry_domain_paper_active", "idx_model_registry_weather_shadow"):  # fmt: skip
        assert _exists(sdb, name), f"{name} was dropped by a REFUSED downgrade"
    monkeypatch.setenv(env, "1")  # the documented override: export first, then drop
    _run_072(sdb, "downgrade")
    assert not _exists(sdb, "live_gate_decisions")
    assert not _exists(sdb, "model_registry_transitions")
    assert not _exists(sdb, "idx_model_registry_weather_shadow")


def test_control_the_downgrade_of_empty_tables_needs_no_override(
    sdb: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(_m072().DROP_POPULATED_ENV, raising=False)
    _run_072(sdb, "downgrade")
    assert not _exists(sdb, "live_gate_decisions")
    assert not _exists(sdb, "idx_model_registry_domain_paper_active")


def test_without_072_a_weather_flip_fails_closed_on_real_pg(tmp_path: Path) -> None:
    """The code deployed before its migration. At the registry: the flip's log INSERT hits
    an undefined table, which is NOT a unique violation, so it RAISES, and the transaction
    rolls back (the θ stays experimental, with no trial row). At the tournament (tau's
    ruling): that is REGISTRY_WRITE_FAILED, INSUFFICIENT, never a FAIL on a θ that passed."""
    import psycopg2

    from sibyl.autopilot.live_confirmation import pre_register_trial_on
    from sibyl.models.registry import ModelRegistry
    from sibyl.research.tournament import ReasonCode, WeatherTournament

    with _schema_ctx(run_072=False) as sdb:
        assert not _exists(sdb, "model_registry_transitions")
        reg = ModelRegistry(backend="pg", db=sdb)
        a = _uid("theta_no072")
        _register(sdb, a, "experimental")
        with pytest.raises(psycopg2.errors.UndefinedTable):
            reg.transition(
                a, version=1, expected="experimental", to="shadow_production",
                require_tier_empty=True, by="auto:tournament",
                then=lambda cur: pre_register_trial_on(cur, **_trial_kw(a)),
            )  # fmt: skip
        assert reg.get(a).status == "experimental"
        assert _trials(sdb, a) == []

        t = WeatherTournament(state_path=tmp_path / "state.json")
        refused = t._flip_to_shadow(a, {}, reg, current=reg.get(a), reason="gate passed")
        assert refused is not None and refused.code == ReasonCode.REGISTRY_WRITE_FAILED
        assert "UndefinedTable" in str(refused)
        assert reg.get(a).status == "experimental" and _trials(sdb, a) == []


def test_a_v0_weather_flip_freezes_a_v0_trial_on_real_pg(sdb: Any, tmp_path: Path) -> None:
    """Version 0 is a real version (crypto_v16b is v0 on gmk). The flip of a v0 θ freezes
    ITS trial, v0, never a v1 trial for a flip that never happened (``or 1``)."""
    from sibyl.models.registry import ModelRegistry
    from sibyl.research.tournament import WeatherTournament

    reg = ModelRegistry(backend="pg", db=sdb)
    a = _uid("theta_v0")
    _register(sdb, a, "experimental", version=0)
    t = WeatherTournament(state_path=tmp_path / "state.json")
    assert t._flip_to_shadow(a, {}, reg, current=reg.get(a), reason="gate passed") is None
    assert (reg.get(a).status, int(reg.get(a).version)) == ("shadow_production", 0)
    trials = sdb.fetch_all_dicts(
        "SELECT model_version FROM promotion_trial_registry WHERE model_id = %s", (a,)
    )
    assert trials == [{"model_version": 0}]
    assert [x.to_status for x in reg.transitions(a, 0)] == ["shadow_production"]
