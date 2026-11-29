"""RSI S3a-1: ``ModelRegistry.transition``, a CONDITIONAL tier move with a durable log.

S3 design v3.2.1 §7 (F7). Unlike ``promote``, it touches no other row, and it writes only
when the row is still ``expected`` at ``version`` and, with ``require_tier_empty``, the
target tier is empty. A precondition that does not hold, or a partial unique index
catching a concurrent claimant, is False; an outage raises.

The JSON backend is tested end to end. The PG backend runs against ``_PgRegistry``,
which executes the SQL ``_pg_transition`` issues against in-memory tables: the
conditional UPDATE's rowcount, the partial unique indexes of migration 072 (pgcode 23505),
rollback on an exception, and an outage.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sibyl.models.registry import ModelEntry, ModelRegistry


def _entry(model_id: str, status: str, *, domain: str = "weather", version: int = 1) -> ModelEntry:
    return ModelEntry(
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


@pytest.fixture
def reg(tmp_path: Path) -> ModelRegistry:
    r = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    r.register(_entry("weather_v2", "production", version=2))
    r.register(_entry("theta_a", "shadow_production"))
    r.register(_entry("theta_b", "experimental"))
    return r


def _move(reg: ModelRegistry, model_id: str, **kw: Any) -> bool:
    return reg.transition(model_id, **{"version": 1, "by": "auto:canary", **kw})


# ── the JSON backend ────────────────────────────────────────────────────────────────


def test_edge_a_moves_a_shadow_into_an_empty_paper_active_and_logs_it(reg: ModelRegistry) -> None:
    assert _move(reg, "theta_a", expected="shadow_production", to="paper_active",
                 require_tier_empty=True, reason="look-1 PASS")  # fmt: skip
    assert reg.get("theta_a").status == "paper_active"
    (t,) = reg.transitions("theta_a", 1)
    assert (t.from_status, t.to_status, t.written_by, t.reason, t.domain) == (
        "shadow_production", "paper_active", "auto:canary", "look-1 PASS", "weather",
    )  # fmt: skip
    assert t.at  # the durable entry time graduation reads
    assert reg.get("weather_v2").status == "production"  # nothing else touched


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"expected": "experimental"}, "the source moved"),
        ({"expected": "shadow_production", "version": 2}, "another version"),
    ],
)
def test_a_precondition_that_does_not_hold_writes_nothing(reg: ModelRegistry, kw, why) -> None:  # noqa: ANN001
    assert _move(reg, "theta_a", to="deprecated", **kw) is False, why
    assert reg.get("theta_a").status == "shadow_production"
    assert reg.transitions("theta_a", 1) == []


def test_an_occupied_tier_refuses_when_it_must_be_empty(reg: ModelRegistry) -> None:
    reg.register(_entry("theta_c", "paper_active"))
    assert _move(reg, "theta_a", expected="shadow_production", to="paper_active",
                 require_tier_empty=True) is False  # fmt: skip
    assert (reg.get("theta_a").status, reg.get("theta_c").status) == (
        "shadow_production", "paper_active",
    )  # fmt: skip


def test_unlike_promote_it_never_deprecates_a_holder(reg: ModelRegistry) -> None:
    """CONTROL on the difference: promote() sweeps the tier's holder; transition() without
    require_tier_empty moves only its own row."""
    reg.register(_entry("theta_c", "paper_active"))
    assert _move(reg, "theta_a", expected="shadow_production", to="paper_active")
    assert reg.get("theta_c").status == "paper_active"


def test_an_unknown_status_raises(reg: ModelRegistry) -> None:
    with pytest.raises(ValueError, match="Invalid status"):
        _move(reg, "theta_a", expected="shadow_production", to="served")


def test_the_log_is_per_model_and_version(reg: ModelRegistry) -> None:
    _move(reg, "theta_a", expected="shadow_production", to="deprecated", reason="look-1 FAIL")
    _move(reg, "theta_b", expected="experimental", to="deprecated")
    assert [t.to_status for t in reg.transitions("theta_a", 1)] == ["deprecated"]
    assert reg.transitions("theta_a", 2) == []
    # a fresh registry object over the same files reads the same log
    again = ModelRegistry(path=reg._path, backend="json")
    assert [t.reason for t in again.transitions("theta_a", 1)] == ["look-1 FAIL"]


# ── the PG backend (the SQL, against in-memory tables) ──────────────────────────────


class _UniqueViolation(Exception):
    """psycopg2's shape: the SQLSTATE, and ``diag.constraint_name``."""

    pgcode = "23505"

    def __init__(self, msg: str, constraint: str | None = None) -> None:
        super().__init__(msg)
        self.diag = SimpleNamespace(constraint_name=constraint)


class _Outage(Exception):
    pgcode = None


class _PgDb:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self.rows = rows
        self.log: list[tuple[Any, ...]] = []
        #: promotion_trial_registry rows, written by a ``then`` inside the transaction.
        self.trials: list[tuple[Any, ...]] = []
        #: a concurrent claimant commits into the target tier just before our UPDATE.
        self.race: tuple[str, str] | None = None
        self.down = False
        #: every statement's kind, in order, across transactions (the lock's position).
        self.statements: list[str] = []
        #: the advisory-lock keys taken.
        self.locks: list[str] = []
        #: the bigint advisory keys taken (register_counted's and lock_keys' form).
        self.key_locks: list[int] = []

    @contextmanager
    def transaction(self) -> Any:
        if self.down:
            raise _Outage("could not connect to server")
        rows = {k: dict(v) for k, v in self.rows.items()}
        log, trials = list(self.log), list(self.trials)
        conn = _PgConn(self, rows, log, trials)
        yield conn  # an exception propagates: nothing below runs (rolled back)
        self.rows, self.log, self.trials = rows, log, trials


class _PgConn:
    def __init__(self, db: _PgDb, rows: dict[str, dict[str, Any]], log: list, trials: list) -> None:
        self.db, self.rows, self.log, self.trials = db, rows, log, trials

    @contextmanager
    def cursor(self) -> Any:
        yield _PgCursor(self)


_KINDS = (
    ("SELECT pg_advisory_xact_lock", "lock"),
    ("SELECT domain FROM model_registry", "source"),
    ("SELECT model_id FROM model_registry", "holder"),
    ("UPDATE model_registry", "update"),
    ("INSERT INTO model_registry_transitions", "log"),
    ("INSERT INTO promotion_trial_registry", "then"),
)


class _PgCursor:
    def __init__(self, conn: _PgConn) -> None:
        self.c, self._one, self.rowcount = conn, None, 0

    def execute(self, query: str, params: Any = None) -> None:
        q = " ".join(query.split())
        rows = self.c.rows
        kind = next(
            (k for p, k in _KINDS if q.startswith(p)), None
        )  # fmt: skip
        self.c.db.statements.append(kind or q[:40])
        if q.startswith("SELECT pg_advisory_xact_lock(hashtext(%s))"):
            self.c.db.locks.append(params[0])
        elif q.startswith("SELECT pg_advisory_xact_lock(%s)"):
            # register_counted's form: a bigint key (_advisory_key of a lock name).
            self.c.db.key_locks.append(params[0])
        elif q.startswith("SELECT domain FROM model_registry"):
            mid, status, version = params
            r = rows.get(mid)
            ok = r is not None and r["status"] == status and r["version"] == version
            self._one = (r["domain"],) if ok else None
        elif q.startswith("SELECT model_id FROM model_registry"):
            domain, status, mid = params
            hit = [
                m
                for m, r in rows.items()
                if r["domain"] == domain and r["status"] == status and m != mid
            ]
            self._one = (hit[0],) if hit else None
        elif q.startswith("UPDATE model_registry"):
            to, mid, expected, version = params
            if self.c.db.race is not None:  # the claimant lands between our check and write
                claimant, status = self.c.db.race
                rows[claimant]["status"] = status
            r = rows[mid]
            if r["status"] != expected or r["version"] != version:
                self.rowcount = 0
                return
            clash = to in ("paper_active",) or (
                to == "shadow_production" and r["domain"] == "weather"
            )
            if clash and any(
                x["domain"] == r["domain"] and x["status"] == to
                for m, x in rows.items()
                if m != mid
            ):
                index = (
                    "idx_model_registry_domain_paper_active"
                    if to == "paper_active"
                    else "idx_model_registry_weather_shadow"
                )
                raise _UniqueViolation("duplicate key value violates unique constraint", index)
            r["status"], self.rowcount = to, 1
        elif q.startswith("INSERT INTO model_registry_transitions"):
            self.c.log.append(params)
        elif q.startswith("INSERT INTO promotion_trial_registry"):
            self.c.trials.append(params)
            self._one = (len(self.c.trials),)
        else:
            raise AssertionError(f"unexpected SQL: {q[:80]}")

    def fetchone(self) -> Any:
        return self._one


def _pg(rows: dict[str, dict[str, Any]]) -> tuple[ModelRegistry, _PgDb]:
    db = _PgDb(rows)
    return ModelRegistry(backend="pg", db=db), db


def _rows() -> dict[str, dict[str, Any]]:
    return {
        "weather_v2": {"domain": "weather", "status": "production", "version": 2},
        "theta_a": {"domain": "weather", "status": "shadow_production", "version": 1},
        "theta_b": {"domain": "weather", "status": "experimental", "version": 1},
    }


def test_pg_a_transition_updates_and_logs_in_one_transaction() -> None:
    reg, db = _pg(_rows())
    assert _move(reg, "theta_a", expected="shadow_production", to="paper_active",
                 require_tier_empty=True, reason="look-1 PASS")  # fmt: skip
    assert db.rows["theta_a"]["status"] == "paper_active"
    assert db.log == [("theta_a", 1, "weather", "shadow_production", "paper_active",
                       "auto:canary", "look-1 PASS")]  # fmt: skip


@pytest.mark.parametrize(
    "kw",
    [{"expected": "experimental"}, {"expected": "shadow_production", "version": 2}],
    ids=["status-moved", "version-rewritten"],
)
def test_pg_a_precondition_that_does_not_hold_rolls_back(kw) -> None:  # noqa: ANN001
    reg, db = _pg(_rows())
    assert _move(reg, "theta_a", to="deprecated", **kw) is False
    assert db.rows["theta_a"]["status"] == "shadow_production" and db.log == []


def test_pg_an_occupied_tier_rolls_back(caplog: pytest.LogCaptureFixture) -> None:
    """The holder check refuses, not the index: a tier held BEFORE the check is not a lost
    race, so no concurrent-claimant WARNING."""
    rows = _rows()
    rows["theta_c"] = {"domain": "weather", "status": "paper_active", "version": 1}
    reg, db = _pg(rows)
    with caplog.at_level("INFO", logger="sibyl.models.registry"):
        assert _move(reg, "theta_a", expected="shadow_production", to="paper_active",
                     require_tier_empty=True) is False  # fmt: skip
    assert db.rows["theta_a"]["status"] == "shadow_production" and db.log == []
    assert any("held by theta_c" in r.getMessage() for r in caplog.records)
    assert not any("concurrent claimant" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("holder", "mover", "to"),
    [
        (
            ("crypto_s1", "crypto", "shadow_production"),
            ("crypto_s2", "experimental"),
            "shadow_production",
        ),
        (("weather_v2", "weather", "production"), ("theta_a", "shadow_production"), "production"),
    ],
    ids=["crypto-shadow", "weather-production"],
)
def test_pg_require_tier_empty_guards_a_tier_no_index_backs(holder, mover, to) -> None:  # noqa: ANN001
    """072 indexes only paper_active and the WEATHER shadow tier. On any other tier the
    holder check is the only thing between ``require_tier_empty`` and a second holder."""
    rows = _rows()
    hid, domain, status = holder
    rows[hid] = {"domain": domain, "status": status, "version": rows.get(hid, {}).get("version", 1)}
    mid, expected = mover
    rows[mid] = {"domain": domain, "status": expected, "version": 1}
    reg, db = _pg(rows)
    assert _move(reg, mid, expected=expected, to=to, require_tier_empty=True) is False
    assert (db.rows[mid]["status"], db.rows[hid]["status"]) == (expected, status)
    assert db.log == []


def test_pg_two_writers_one_wins_the_other_is_false(caplog: pytest.LogCaptureFixture) -> None:
    """The two-writer red (F7). The tier was empty when checked, and a concurrent claimant
    commits into it before our UPDATE. FOR UPDATE on an empty tier locks nothing; the
    partial unique index (072) raises unique_violation: False with a WARNING, rolled back,
    never an exception."""
    reg, db = _pg(_rows())
    db.race = ("theta_b", "paper_active")
    with caplog.at_level("WARNING", logger="sibyl.models.registry"):
        assert _move(reg, "theta_a", expected="shadow_production", to="paper_active",
                     require_tier_empty=True) is False  # fmt: skip
    assert db.rows["theta_a"]["status"] == "shadow_production" and db.log == []
    assert any("concurrent claimant" in r.getMessage() for r in caplog.records)


def test_pg_an_outage_raises_it_is_not_a_no() -> None:
    reg, db = _pg(_rows())
    db.down = True
    with pytest.raises(_Outage):
        _move(reg, "theta_a", expected="shadow_production", to="deprecated")


# ── then: a write inside the transition's transaction (RSI S3a-1 (b)) ───────────────


def _trial(cur: Any) -> None:
    cur.execute("INSERT INTO promotion_trial_registry (model_id) VALUES (%s)", ("theta_b",))


def test_pg_then_commits_with_the_transition_on_its_cursor_after_the_log_row() -> None:
    reg, db = _pg(_rows())
    seen: list[int] = []

    def then(cur: Any) -> None:
        seen.append(len(cur.c.log))  # the log row is already written
        _trial(cur)

    assert _move(reg, "theta_b", expected="experimental", to="deprecated",
                 require_tier_empty=False, then=then)  # fmt: skip
    assert seen == [1]
    assert db.rows["theta_b"]["status"] == "deprecated"
    assert len(db.log) == 1 and db.trials == [("theta_b",)]


def test_pg_a_failing_then_rolls_back_the_status_and_the_log_row() -> None:
    from sibyl.models.registry import TransitionSideEffectFailed

    reg, db = _pg(_rows())

    def then(cur: Any) -> None:
        _trial(cur)
        raise RuntimeError("permission denied for table promotion_trial_registry")

    with pytest.raises(TransitionSideEffectFailed) as failed:
        _move(reg, "theta_b", expected="experimental", to="deprecated", then=then)
    assert isinstance(failed.value.__cause__, RuntimeError)
    assert db.rows["theta_b"]["status"] == "experimental"
    assert db.log == [] and db.trials == []


def test_pg_a_unique_violation_inside_then_is_not_a_lost_race(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 23505 raised by ``then`` is ITS failure, never "a concurrent claimant took the
    tier": that would turn a failed pre-registration into a quiet False."""
    from sibyl.models.registry import TransitionSideEffectFailed

    reg, db = _pg(_rows())

    def then(cur: Any) -> None:
        raise _UniqueViolation("duplicate key value violates unique constraint")

    with (
        caplog.at_level("WARNING", logger="sibyl.models.registry"),
        pytest.raises(TransitionSideEffectFailed),
    ):
        _move(reg, "theta_b", expected="experimental", to="deprecated", then=then)
    assert db.rows["theta_b"]["status"] == "experimental" and db.log == []
    assert not any("concurrent claimant" in r.getMessage() for r in caplog.records)


def test_pg_then_never_runs_when_the_transition_is_refused() -> None:
    reg, db = _pg(_rows())
    calls: list[Any] = []
    assert _move(reg, "theta_b", expected="shadow_production", to="deprecated",
                 then=calls.append) is False  # fmt: skip
    assert calls == [] and db.trials == []


def test_the_json_backend_refuses_then(reg: ModelRegistry) -> None:
    """It has no transaction: a caller must never believe a JSON write was atomic."""
    with pytest.raises(ValueError, match="the json registry backend has none"):
        _move(reg, "theta_b", expected="experimental", to="deprecated",
              then=lambda cur: None)  # fmt: skip
    assert reg.get("theta_b").status == "experimental"
    assert reg.transitions("theta_b", 1) == []


# ── the tier lock: require_tier_empty serialises on (domain, to) (panel round 1) ────────


def test_pg_require_tier_empty_takes_the_tier_lock_between_the_source_and_the_check() -> None:
    """FOR UPDATE on an EMPTY tier locks nothing. The advisory lock on (domain, to) is
    taken AFTER the source row's FOR UPDATE (a fixed order: no deadlock) and BEFORE the
    tier check, so a second writer's check runs after the first commits."""
    reg, db = _pg(_rows())
    assert _move(reg, "theta_a", expected="shadow_production", to="paper_active",
                 require_tier_empty=True)  # fmt: skip
    assert db.statements == ["source", "lock", "holder", "update", "log"]
    assert db.locks == ["model_registry_tier:weather:paper_active"]


def test_pg_control_no_tier_lock_without_require_tier_empty() -> None:
    reg, db = _pg(_rows())
    assert _move(reg, "theta_a", expected="shadow_production", to="deprecated")
    assert db.statements == ["source", "update", "log"] and db.locks == []


def test_pg_a_missing_log_table_raises_it_is_not_a_lost_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The code deployed before 072: the log INSERT fails with undefined_table (42P01).
    Only 23505 is "a concurrent claimant, False"; this RAISES, and nothing moved."""

    class _UndefinedTable(Exception):
        pgcode = "42P01"

    reg, db = _pg(_rows())
    real = _PgCursor.execute

    def execute(self: Any, query: str, params: Any = None) -> None:
        if " ".join(query.split()).startswith("INSERT INTO model_registry_transitions"):
            raise _UndefinedTable('relation "model_registry_transitions" does not exist')
        real(self, query, params)

    monkeypatch.setattr(_PgCursor, "execute", execute)
    with pytest.raises(_UndefinedTable):
        _move(reg, "theta_b", expected="experimental", to="deprecated")
    assert db.rows["theta_b"]["status"] == "experimental" and db.log == []


def test_the_json_backend_warns_every_caller_it_is_best_effort(
    reg: ModelRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    """tau's verify: the WARNING was the weather flip's alone; the canary's revoke and
    retire will call transition() too. On JSON, every call says it is best effort."""
    with caplog.at_level("WARNING", logger="sibyl.models.registry"):
        assert _move(reg, "theta_a", expected="shadow_production", to="deprecated")
        assert _move(reg, "theta_a", expected="experimental", to="deprecated") is False
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 2 and all("json backend: BEST EFFORT" in m for m in warnings)


# ── panel round 3 ───────────────────────────────────────────────────────────────────


def test_pg_a_unique_violation_on_another_constraint_is_not_a_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a 23505 on one of 072's TIER indexes is a concurrent claimant (False). A 23505
    on any other constraint (the transition log's key, say) is not a lost race: it
    RAISES, and nothing moved."""
    reg, db = _pg(_rows())
    real = _PgCursor.execute

    def execute(self: Any, query: str, params: Any = None) -> None:
        if " ".join(query.split()).startswith("INSERT INTO model_registry_transitions"):
            raise _UniqueViolation("duplicate key", "model_registry_transitions_pkey")
        real(self, query, params)

    monkeypatch.setattr(_PgCursor, "execute", execute)
    with pytest.raises(_UniqueViolation):
        _move(reg, "theta_b", expected="experimental", to="deprecated")
    assert db.rows["theta_b"]["status"] == "experimental" and db.log == []


def test_json_a_registry_file_that_cannot_be_saved_moves_nothing_and_raises(
    reg: ModelRegistry,
) -> None:
    """The REAL save failing (its temp file's path is a directory): the in-memory snapshot
    is restored, the error raises, and the file still says experimental."""
    tmp = reg._path.with_suffix(".tmp")
    tmp.mkdir()
    with pytest.raises(OSError):
        _move(reg, "theta_b", expected="experimental", to="deprecated")
    assert reg.get("theta_b").status == "experimental"
    tmp.rmdir()
    assert ModelRegistry(path=reg._path, backend="json").get("theta_b").status == "experimental"
    assert reg.transitions("theta_b", 1) == []


def test_json_a_log_that_cannot_be_appended_after_the_save_persisted_the_move(
    reg: ModelRegistry, caplog: pytest.LogCaptureFixture
) -> None:
    """The REAL log append failing (its path is a directory) AFTER the registry file was
    saved: on this backend the file is the truth, so the move PERSISTED. True, with a
    WARNING naming the missing log line; never "nothing moved"."""
    reg._transitions_path().mkdir()
    with caplog.at_level("WARNING", logger="sibyl.models.registry"):
        assert _move(reg, "theta_b", expected="experimental", to="deprecated") is True
    assert ModelRegistry(path=reg._path, backend="json").get("theta_b").status == "deprecated"
    assert any("PERSISTED" in r.getMessage() and "could not be appended" in r.getMessage()
               for r in caplog.records)  # fmt: skip


# ── RSI S3: lock_keys, the family's registration lock BEFORE every row lock ──────────────


def test_pg_lock_keys_are_taken_first_in_register_counteds_form() -> None:
    """Edge A and the tournament flip pass the family's registration lock. It is taken
    FIRST, before the source row's FOR UPDATE, as register_counted takes it (the same
    bigint key), so a tier move and a budgeted registration of the family serialise in ONE
    order: family lock, source row, tier lock, tier rows."""
    from sibyl.models.registry import _advisory_key
    from sibyl.research.weather_predictor import FAMILY_TAG

    reg, db = _pg(_rows())
    assert _move(reg, "theta_a", expected="shadow_production", to="paper_active",
                 require_tier_empty=True, lock_keys=(FAMILY_TAG,))  # fmt: skip
    assert db.statements == ["lock", "source", "lock", "holder", "update", "log"]
    assert db.key_locks == [_advisory_key(FAMILY_TAG)]
    assert db.locks == ["model_registry_tier:weather:paper_active"]


def test_pg_several_lock_keys_are_taken_once_each_in_sorted_order() -> None:
    """One order for every caller, whatever order it lists them in: no two transitions can
    take two keys in opposite orders."""
    from sibyl.models.registry import _advisory_key

    reg, db = _pg(_rows())
    assert _move(reg, "theta_a", expected="shadow_production", to="deprecated",
                 lock_keys=("zeta", "alpha", "zeta"))  # fmt: skip
    assert db.key_locks == [_advisory_key("alpha"), _advisory_key("zeta")]
    assert db.statements == ["lock", "lock", "source", "update", "log"]


def test_pg_register_counted_takes_the_same_key_as_lock_keys() -> None:
    """The point of the key: register_counted's lock name and transition's lock_keys hash
    to ONE advisory lock."""
    import inspect

    from sibyl.models import registry as registry_mod

    src = inspect.getsource(registry_mod.ModelRegistry.register_counted)
    assert "pg_advisory_xact_lock(%s)" in src and "_advisory_key(lock_key)" in src
    src = inspect.getsource(registry_mod.ModelRegistry._pg_transition)
    assert "_advisory_key(key)" in src


def test_pg_a_refused_transition_still_released_its_lock_keys_with_the_rollback() -> None:
    """A refusal is a rollback: the xact lock goes with it, and nothing moved."""
    from sibyl.research.weather_predictor import FAMILY_TAG

    reg, db = _pg(_rows())
    assert _move(reg, "theta_a", expected="experimental", to="paper_active",
                 lock_keys=(FAMILY_TAG,)) is False  # fmt: skip
    assert db.statements == ["lock", "source"]
    assert db.rows["theta_a"]["status"] == "shadow_production" and db.log == []


def test_pg_control_no_key_lock_without_lock_keys() -> None:
    reg, db = _pg(_rows())
    assert _move(reg, "theta_a", expected="shadow_production", to="deprecated")
    assert db.key_locks == []


def test_json_lock_keys_are_accepted_and_the_move_is_best_effort(reg: ModelRegistry) -> None:
    from sibyl.research.weather_predictor import FAMILY_TAG

    assert _move(reg, "theta_a", expected="shadow_production", to="paper_active",
                 require_tier_empty=True, lock_keys=(FAMILY_TAG,))  # fmt: skip
    assert reg.get("theta_a").status == "paper_active"
