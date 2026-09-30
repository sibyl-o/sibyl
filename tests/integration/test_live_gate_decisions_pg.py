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
  with it, and a failing one leaves nothing.

It never touches the shared database's own tables. It runs in a throwaway schema
``s3a1_itest_<hex>``, holding copies of ``model_registry``, ``research_verdicts`` and
``promotion_trial_registry`` (``LIKE public.… INCLUDING ALL``), where migration 072's own
``upgrade()`` runs. Every connection sets that search path, and the schema is dropped at
the end. ``LIKE`` copies a ``serial`` column's default, which still names the PUBLIC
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
            cur.execute(f"SET search_path TO {self.schema}, public")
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


class _Op:
    """Just enough of alembic's ``op`` to run 072's ``upgrade()`` on one cursor."""

    def __init__(self, cur: Any) -> None:
        self.cur = cur

    def execute(self, sql: str) -> None:
        self.cur.execute(sql)


@pytest.fixture
def sdb() -> Any:
    """A FRESH throwaway schema per test: order-independent (pytest-randomly reorders)."""
    psycopg2 = pytest.importorskip("psycopg2")
    from sibyl.db import SibylDatabaseConfig

    url = SibylDatabaseConfig.from_env().to_url()
    try:
        admin = psycopg2.connect(url)
    except Exception as exc:  # noqa: BLE001
        _unavailable(f"no database: {type(exc).__name__}")
    schema = f"s3a1_itest_{uuid.uuid4().hex[:10]}"
    try:
        with admin.cursor() as cur:
            for table in _COPIED:
                cur.execute("SELECT to_regclass(%s)", (f"public.{table}",))
                if cur.fetchone()[0] is None:
                    _unavailable(f"public.{table} absent (its migration is not applied)")
            cur.execute(f"CREATE SCHEMA {schema}")
            cur.execute(f"SET search_path TO {schema}, public")
            for table in _COPIED:
                cur.execute(f"CREATE TABLE {schema}.{table} (LIKE public.{table} INCLUDING ALL)")
                _local_sequences(cur, schema, table)
            spec = importlib.util.spec_from_file_location(
                "m072", _REPO / "migrations" / "versions" / "072_live_gate_decisions.py"
            )
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)  # type: ignore[union-attr]
            mod.op = _Op(cur)
            mod.upgrade()
        admin.commit()
        yield _SchemaDb(url, schema)
    finally:
        admin.rollback()
        with admin.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        admin.commit()
        admin.close()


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


def test_a_true_two_connection_race_has_one_winner_and_one_false(sdb: Any) -> None:
    """Both writers check the EMPTY paper_active tier (FOR UPDATE locks nothing there) and
    both UPDATE. The partial unique index serializes them: one commits, and the other
    hits unique_violation, which transition() turns into False. Never two holders."""
    from sibyl.models.registry import ModelRegistry

    a, b = _uid("theta_ra"), _uid("theta_rb")
    _register(sdb, a, "shadow_production")
    _register(sdb, b, "experimental")
    barrier = threading.Barrier(2)
    results: dict[str, Any] = {}

    class _Gated(_SchemaDb):
        @contextmanager
        def transaction(self) -> Any:
            with super().transaction() as conn:
                barrier.wait(timeout=30)  # both transactions are open before either writes
                yield conn

    def run(model_id: str, expected: str) -> None:
        try:
            results[model_id] = ModelRegistry(backend="pg", db=_Gated(sdb.url, sdb.schema)).transition(
                model_id, version=1, expected=expected, to="paper_active",
                require_tier_empty=True, by="race",
            )  # fmt: skip
        except Exception as exc:  # noqa: BLE001
            results[model_id] = exc

    threads = [
        threading.Thread(target=run, args=(a, "shadow_production")),
        threading.Thread(target=run, args=(b, "experimental")),
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=60)
    assert sorted(results.values(), key=str) == [False, True], results
    holders = sdb.fetch_all_dicts(
        "SELECT model_id FROM model_registry WHERE domain = 'weather' AND status = 'paper_active'"
    )
    assert len(holders) == 1, holders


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
