"""RSI S3a-1 (b): the weather flip into shadow is CONDITIONAL, and commits WITH its
pre-registration or not at all (S3 design v3.2.1 §7; tau's condition (b)).

Through the REAL ``WeatherTournament`` path (``_v3_tour``: θ that clear G1-G6). The
tournament READS the tier and the θ's status (S3-pre's hook, then the base loop), and
WRITES later. On ``799a7ec99`` that write was ``promote``: unconditional, sweeping the
tier's holder, with the pre-registration after it and fail-soft. #2410's verdict records
the residual: a status change between the read and the flip. Every red here fails there.

``_TxRegistry`` is the real JSON registry dressed as the PG backend for the flip: its
``transition`` takes ``then`` and undoes the JSON write if ``then`` raises. That is the
atomicity PostgreSQL gives, proved on real PG in
``tests/integration/test_live_gate_decisions_pg.py``; here it lets the tournament's side
be driven end to end.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from sibyl.models.registry import TransitionSideEffectFailed
from sibyl.research.tournament import ReasonCode, WeatherTournament

from .test_tournament_live_prereg import FakePreregDb
from .test_weather_paired_gate import _good25, _v3_tour

TWO = {(0.5, 0.5): _good25(), (0.25, 0.25): _good25(shift=0.03)}


class _Cursor:
    def __init__(self, reg: _TxRegistry) -> None:
        self.reg, self._one = reg, None

    def execute(self, query: str, params: Any = None) -> None:
        q = " ".join(query.split())
        assert q.startswith("INSERT INTO promotion_trial_registry"), q[:60]
        if self.reg.fail_prereg:
            # the database's own answer, as psycopg2 raises it: a SQLSTATE on the error
            raise _PgCode("permission denied for table promotion_trial_registry", "42501")
        self.reg.staged.append(params)
        self._one = (len(self.reg.staged),)

    def fetchone(self) -> Any:
        return self._one


class _TxRegistry:
    """The real JSON registry, with the PG backend's ``transition(then=...)``.

    ``before_write`` runs ONCE, at the first write (``promote`` or ``transition``): what
    another writer did between the tournament's reads and its flip."""

    _backend = "pg"

    def __init__(self, reg: Any) -> None:
        self._reg = reg
        self.prereg_rows: list[tuple[Any, ...]] = []
        self.staged: list[tuple[Any, ...]] = []
        self.fail_prereg = False
        self.before_write: Any = None
        self.writes: list[tuple[str, str, str]] = []

    def _race(self) -> None:
        hook, self.before_write = self.before_write, None
        if hook is not None:
            hook(self._reg)

    def promote(self, model_id: str, to_status: str = "production") -> None:
        self._race()
        self.writes.append(("promote", model_id, to_status))
        self._reg.promote(model_id, to_status=to_status)

    def transition(self, model_id: str, *, then: Any = None, **kw: Any) -> bool:
        self._race()
        self.writes.append(("transition", model_id, kw["to"]))
        entries = copy.deepcopy(self._reg._entries)
        log = self._reg._transitions_path()
        log_before = log.read_text() if log.exists() else None
        if not self._reg.transition(model_id, **kw):
            return False
        if then is not None:
            self.staged = []
            try:
                then(_Cursor(self))
            except Exception as exc:
                self._reg._entries = entries  # the rollback PG would do
                self._reg._save_json()
                if log_before is None:
                    log.unlink()
                else:
                    log.write_text(log_before)
                raise TransitionSideEffectFailed(str(exc)) from exc
            self.prereg_rows.extend(self.staged)
        return True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._reg, name)


def _decide(t: Any, registry: Any, **kw: Any) -> dict[str, Any]:
    return {
        d.challenger_name: d
        for d in t.auto_promote_eligible(
            t.compute_leaderboard(), registry, _verdict_db=object(), **kw
        )
    }


def _trial_row(name: str, version: int) -> tuple[Any, ...]:
    """The weather trial (as test_tournament_live_prereg pins it): the bar, and the
    family's parent as the frozen incumbent at its fallback version."""
    return (name, version, "weather", "weather_event_brier_look1", 60, 60, 0.02, 0.02, 0.5,
            "weather_v2", 1)  # fmt: skip


def test_the_flip_and_its_trial_commit_together(tmp_path, monkeypatch):
    """The selection moves through ONE conditional transition, bound to the version the
    loop read, with its trial written inside it. On 799a7ec99 the flip was ``promote``,
    and the trial was never written in the flip's transaction."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    tx = _TxRegistry(reg)
    version = int(reg.get(spec.name).version)
    d = _decide(t, tx)[spec.name]
    assert d.promoted is True, d.reason
    assert tx.writes == [("transition", spec.name, "shadow_production")]
    assert reg.get(spec.name).status == "shadow_production"
    (log,) = reg.transitions(spec.name, version)
    assert (log.from_status, log.to_status, log.written_by) == (
        "experimental", "shadow_production", "auto:tournament",
    )  # fmt: skip
    assert tx.prereg_rows == [_trial_row(spec.name, version)]


@pytest.mark.parametrize("moved", ["paper_active", "deprecated", "reregistered"])
def test_a_status_change_between_the_read_and_the_flip_moves_nothing(
    tmp_path, monkeypatch, moved: str
):
    """tau's red (#2410's verdict residual). The hook and the loop read an experimental θ;
    before the flip another writer moves it (to paper_active, to deprecated) or
    re-registers it at a new version (F7). The flip is refused and nothing moves. On
    799a7ec99, ``promote`` moved it into shadow regardless."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    version = int(reg.get(spec.name).version)

    def other_writer(r: Any) -> None:
        if moved == "reregistered":
            r.register(replace(r.get(spec.name), version=version + 1))
        else:
            r.promote(spec.name, moved)

    tx = _TxRegistry(reg)
    tx.before_write = other_writer
    d = _decide(t, tx)[spec.name]
    assert d.promoted is False and d.reason.code == ReasonCode.TRANSITION_REFUSED, d.reason
    assert WeatherTournament._outcome_for(d) == "INSUFFICIENT"
    want = ("experimental", version + 1) if moved == "reregistered" else (moved, version)
    assert (reg.get(spec.name).status, int(reg.get(spec.name).version)) == want
    assert tx.prereg_rows == [] and reg.transitions(spec.name, version) == []


def test_a_concurrent_writer_that_fills_the_tier_is_never_swept(tmp_path, monkeypatch):
    """The two-writer red. The tier was EMPTY at the hook's read; before the flip another
    writer puts θ_lo into shadow. The flip requires the tier empty, so it is refused and
    θ_lo keeps the tier. On 799a7ec99, ``promote`` swept θ_lo to deprecated: its trial
    abandoned with no recorded decision."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, TWO)
    hi, lo = specs[(0.25, 0.25)], specs[(0.5, 0.5)]
    tx = _TxRegistry(reg)
    tx.before_write = lambda r: r.promote(lo.name, "shadow_production")
    decisions = _decide(t, tx)
    assert reg.get(lo.name).status == "shadow_production"
    assert reg.get(hi.name).status == "experimental"
    assert not any(d.promoted for d in decisions.values())
    assert decisions[hi.name].reason.code == ReasonCode.TRANSITION_REFUSED
    assert tx.prereg_rows == []


def test_a_failed_pre_registration_means_no_flip_and_a_retry(tmp_path, monkeypatch, caplog):
    """The pre-registration write fails inside the flip's transaction: NOTHING moves, with
    a WARNING, and the θ, still experimental, is promoted by the next healthy round. On
    799a7ec99 the flip happened first and the trial's failure was swallowed."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    version = int(reg.get(spec.name).version)
    tx = _TxRegistry(reg)
    tx.fail_prereg = True
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        d = _decide(t, tx)[spec.name]
    assert d.promoted is False and d.reason.code == ReasonCode.PREREGISTRATION_FAILED, d.reason
    assert WeatherTournament._outcome_for(d) == "INSUFFICIENT"
    assert reg.get(spec.name).status == "experimental"
    assert reg.get_shadow_production("weather") is None
    assert reg.transitions(spec.name, version) == [] and tx.prereg_rows == []
    assert any("pre-registration could not be written" in r.getMessage() for r in caplog.records)

    tx.fail_prereg = False
    assert _decide(t, tx)[spec.name].promoted is True
    assert tx.prereg_rows == [_trial_row(spec.name, version)]


def test_a_trial_that_cannot_be_built_means_no_flip(tmp_path, monkeypatch):
    """The trial is built BEFORE the transaction; if it cannot be (the autopilot config
    unreadable, say), there is nothing to freeze and nothing moves."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()

    def unreadable(*a: Any, **kw: Any) -> Any:
        raise OSError("configs/autopilot.toml: no such file")

    monkeypatch.setattr(WeatherTournament, "_live_trial_params", unreadable)
    tx = _TxRegistry(reg)
    d = _decide(t, tx)[spec.name]
    assert d.promoted is False and d.reason.code == ReasonCode.PREREGISTRATION_FAILED
    assert tx.writes == [] and reg.get(spec.name).status == "experimental"


class _PgCode(Exception):
    """A database error carrying its SQLSTATE, as psycopg2's do."""

    def __init__(self, msg: str, pgcode: str) -> None:
        super().__init__(msg)
        self.pgcode = pgcode


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("could not connect to server"),
        _PgCode('relation "model_registry_transitions" does not exist', "42P01"),
    ],
    ids=["outage", "before-072"],
)
def test_a_write_failure_at_the_flip_is_insufficient_never_a_judgement(
    tmp_path, monkeypatch, caplog, error
):
    """tau's ruling. An outage at the flip's write, or the code deployed before 072
    (undefined_table), moved nothing, and is infrastructure, not a verdict on the θ: it
    records REGISTRY_WRITE_FAILED, INSUFFICIENT, with an ERROR. On e5f09f383 it went to the
    base loop's untyped "registry.promote failed", archived FAIL on a θ that PASSED."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    tx = _TxRegistry(reg)

    def down(r: Any) -> None:
        raise error

    tx.before_write = down
    with caplog.at_level(logging.ERROR, logger="sibyl.research.tournament"):
        d = _decide(t, tx)[spec.name]
    assert WeatherTournament._outcome_for(d) == "INSUFFICIENT"
    assert d.promoted is False and d.reason.code == ReasonCode.REGISTRY_WRITE_FAILED, d.reason
    assert reg.get(spec.name).status == "experimental" and tx.prereg_rows == []
    assert any(type(error).__name__ in r.getMessage() and "could not be written" in r.getMessage()
               for r in caplog.records if r.levelno >= logging.ERROR)  # fmt: skip


def test_a_write_failure_on_the_json_backend_is_insufficient_too(tmp_path, monkeypatch):
    """The JSON path's own write (a file that cannot be saved) maps the same way."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()

    def unwritable(*a: Any, **kw: Any) -> bool:
        raise OSError("registry.json: read-only file system")

    monkeypatch.setattr(reg, "transition", unwritable)
    d = _decide(t, reg)[spec.name]
    assert d.promoted is False and d.reason.code == ReasonCode.REGISTRY_WRITE_FAILED, d.reason
    assert WeatherTournament._outcome_for(d) == "INSUFFICIENT"


def test_control_a_non_weather_promote_failure_keeps_its_outcome(tmp_path):
    """CONTROL (no scope creep): crypto's flip is still promote(), and a failure there
    keeps the base loop's "registry.promote failed" reason, as before."""
    from sibyl.research.tournament import ChallengerSpec, CryptoTournament

    from .test_tournament_live_prereg import FakeRegistry, _entry, _registry

    t = CryptoTournament(state_path=tmp_path / "tournament.json")
    t.register_challenger(ChallengerSpec(name="crypto_tft_v17", parent_model_id="crypto_v16b"))

    class _Down(FakeRegistry):
        def promote(self, model_id: str, to_status: str) -> None:
            raise RuntimeError("could not connect to server")

    (d,) = t.auto_promote_eligible([_entry("crypto_tft_v17")], _Down(_registry().entries))
    assert d.promoted is False and str(d.reason).startswith("registry.promote failed")
    assert getattr(d.reason, "code", None) is None
    assert t._outcome_for(d) == "FAIL"  # unchanged: the base loop's reading, as on main


def test_the_json_backend_flips_conditionally_and_warns_it_is_not_atomic(
    tmp_path, monkeypatch, caplog
):
    """Option (i): the JSON registry has no transaction. The flip is still the conditional
    transition; the pre-registration follows it, fail-soft, and a WARNING names the
    backend. Never presented as atomic."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    version = int(reg.get(spec.name).version)
    db = FakePreregDb()
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        d = _decide(t, reg, _prereg_db=db)[spec.name]
    assert d.promoted is True, d.reason
    (log,) = reg.transitions(spec.name, version)
    assert log.written_by == "auto:tournament"
    assert db.rows == [_trial_row(spec.name, version)]
    assert any(
        "the json registry backend has no transaction" in r.getMessage()
        and "NOT atomic" in r.getMessage()
        for r in caplog.records
    )


def test_a_registry_with_no_conditional_transition_is_refused(tmp_path, monkeypatch):
    """Fail closed: a weather θ enters shadow only through a conditional write."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()

    class _NoTransition:
        def __getattr__(self, name: str) -> Any:
            if name == "transition":
                raise AttributeError(name)
            return getattr(reg, name)

    d = _decide(t, _NoTransition())[spec.name]
    assert d.promoted is False and d.reason.code == ReasonCode.TRANSITION_REFUSED
    assert reg.get(spec.name).status == "experimental"


def test_control_every_other_domain_keeps_the_fail_soft_order(tmp_path):
    """CONTROL. Crypto still flips through ``promote``, never ``transition``, and a failing
    pre-registration still never blocks its flip (test_tournament_live_prereg)."""
    from sibyl.research.tournament import ChallengerSpec, CryptoTournament

    from .test_tournament_live_prereg import FakeRegistry, _entry, _registry

    t = CryptoTournament(state_path=tmp_path / "tournament.json")
    t.register_challenger(ChallengerSpec(name="crypto_tft_v17", parent_model_id="crypto_v16b"))

    class _Reg(FakeRegistry):
        def transition(self, *a: Any, **kw: Any) -> bool:
            raise AssertionError("crypto never flips through transition")

    registry = _Reg(_registry().entries)
    decisions = t.auto_promote_eligible(
        [_entry("crypto_tft_v17")], registry, _prereg_db=FakePreregDb(fail=True)
    )
    assert [d.promoted for d in decisions] == [True]
    assert registry.promoted == [("crypto_tft_v17", "shadow_production")]


def test_control_no_other_tournament_overrides_the_flip():
    """CONTROL: only WeatherTournament defines ``_flip_to_shadow`` beside the base."""
    from sibyl.research.tournament import Tournament

    out, stack = set(), list(Tournament.__subclasses__())
    while stack:
        cls = stack.pop()
        if cls.__module__.startswith("sibyl."):
            out.add(cls)
        stack.extend(cls.__subclasses__())
    assert {c for c in out if "_flip_to_shadow" in c.__dict__} == {WeatherTournament}


def test_the_flip_is_bound_to_the_version_the_loop_read(tmp_path, monkeypatch):
    """F7. The loop read the θ at v1 and its decision is about v1. Another writer
    re-registers it at v2 BEFORE the flip is even built. A flip that re-read the version
    there would move v2, a model no gate judged; bound to the loop's read, it is refused."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    version = int(reg.get(spec.name).version)
    tx = _TxRegistry(reg)
    real = t._flip_to_shadow

    def rewritten_first(model_id: str, *a: Any, **kw: Any) -> Any:
        reg.register(replace(reg.get(model_id), version=version + 1))  # after the loop's read
        return real(model_id, *a, **kw)

    monkeypatch.setattr(t, "_flip_to_shadow", rewritten_first)
    d = _decide(t, tx)[spec.name]
    assert (reg.get(spec.name).status, int(reg.get(spec.name).version)) == (
        "experimental", version + 1,
    )  # fmt: skip
    assert d.promoted is False and d.reason.code == ReasonCode.TRANSITION_REFUSED, d.reason
    assert tx.prereg_rows == []


class _MovesAtTheSecondRead:
    """#2410's verdict residual, exactly: S3-pre's hook reads the θ experimental, and by
    the base loop's own read (the second ``get``) another writer has moved it."""

    def __init__(self, tx: _TxRegistry, model_id: str, to: str) -> None:
        self._tx, self._model_id, self._to, self._n = tx, model_id, to, 0

    def get(self, model_id: str) -> Any:
        if model_id == self._model_id:
            self._n += 1
            if self._n == 2:
                self._tx._reg.promote(model_id, self._to)
        return self._tx.get(model_id)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._tx, name)


def test_the_verdict_residual_a_move_between_the_hook_and_the_loop_read(tmp_path, monkeypatch):
    """#2410's verdict (issuecomment-5898289332): "a status change between the hook's read
    and the base loop's read could promote a θ that just left experimental". On 799a7ec99
    the loop promoted it from paper_active into shadow; the conditional flip refuses."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    tx = _TxRegistry(reg)
    d = _decide(t, _MovesAtTheSecondRead(tx, spec.name, "paper_active"))[spec.name]
    assert reg.get(spec.name).status == "paper_active"
    assert d.promoted is False and d.reason.code == ReasonCode.TRANSITION_REFUSED, d.reason
    assert tx.prereg_rows == []


# ── panel round 3 ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", [-1, "1", True, 1.0], ids=["negative", "str", "bool", "float"])
def test_a_version_that_is_not_an_int_ge_0_is_refused_before_anything_moves(
    tmp_path, monkeypatch, bad
):
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    tx = _TxRegistry(reg)
    refused = t._flip_to_shadow(spec.name, {}, tx, current=SimpleNamespace(version=bad),
                                reason="gate passed")  # fmt: skip
    assert refused.code == ReasonCode.TRANSITION_REFUSED and "integer >= 0" in str(refused)
    assert tx.writes == [] and tx.prereg_rows == []


def test_a_v0_theta_flips_with_a_v0_trial_never_v1(tmp_path, monkeypatch):
    """Version 0 is a real version (crypto_v16b and nfl_lf4_20260711 are v0 on gmk). With
    ``or 1`` a v0 flip froze a trial for v1: a flip that never happened."""
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    reg.register(replace(reg.get(spec.name), version=0))
    tx = _TxRegistry(reg)
    d = _decide(t, tx)[spec.name]
    assert d.promoted is True, d.reason
    assert tx.prereg_rows == [_trial_row(spec.name, 0)]
    assert [x.to_status for x in reg.transitions(spec.name, 0)] == ["shadow_production"]


def test_the_trial_builder_keeps_version_0_for_the_challenger_and_the_incumbent(tmp_path):
    """The shared builder (every domain's pre-registration): ``is None``, never ``or``."""
    from sibyl.research.tournament import CryptoTournament

    t = CryptoTournament(state_path=tmp_path / "tournament.json")
    registry = SimpleNamespace(get=lambda m: SimpleNamespace(version=0))
    p = t._live_trial_params("crypto_x", {"parent_model_id": "crypto_v16b"}, registry)
    assert (p["model_version"], p["incumbent_version"]) == (0, 0)


def test_a_write_failure_s_evidence_is_archived(tmp_path, monkeypatch):
    """The archive tells a deploy-order 42P01 (it heals itself) from a 23514 or a bug."""
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    tx = _TxRegistry(reg)

    def down(r: Any) -> None:
        raise _PgCode('relation "model_registry_transitions" does not exist', "42P01")

    tx.before_write = down
    _decide(t, tx)
    (row,) = [r for r in rows if r.get("subject_id") == spec.name]
    assert row["reason_detail"]["write_failure"] == {
        "kind": "registry_write_failed",
        "exc_type": "_PgCode", "pgcode": "42P01", "constraint": None, "errno": None,
        "message": 'relation "model_registry_transitions" does not exist',
    }  # fmt: skip


def test_a_failed_pre_registration_is_logged_at_error(tmp_path, monkeypatch, caplog):
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    tx = _TxRegistry(reg)
    tx.fail_prereg = True
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        _decide(t, tx)
    assert any(r.levelno == logging.ERROR and "pre-registration could not be written"
               in r.getMessage() for r in caplog.records)  # fmt: skip


# ── #2427: one archived row per ROUND for the two infrastructure codes ──────────────────


def _archive_runs(tmp_path, monkeypatch, as_ofs, *, fail="write"):
    """The REAL key path (``_decide`` → ``_record_verdicts`` → ``_verdict_key``): one
    weekly run per ``as_of``, NO new scored round in between, the selected θ's flip
    failing each time. Returns the archived rows (record_verdict captured) and the θ."""
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    for as_of in as_ofs:
        t.run_as_of = as_of
        tx = _TxRegistry(reg)
        if fail == "write":

            def down(r: Any) -> None:
                raise _PgCode('relation "model_registry_transitions" does not exist', "42P01")

            tx.before_write = down
        else:
            tx.fail_prereg = True
        _decide(t, tx)
    return [r for r in rows if r.get("subject_id") == spec.name], spec, t


@pytest.mark.parametrize("fail", ["write", "prereg"])
def test_a_repeated_infrastructure_failure_is_one_row_per_round(tmp_path, monkeypatch, fail):
    """#2427's precondition (measured on 5e9b0f48f): the key's only discriminator was the
    θ's scored-round count, so two rounds' identical failure with no new round in
    between shared ONE key and the second vanished (ON CONFLICT DO NOTHING). A repeat
    must be countable: each round's failed attempt gets its own row."""
    rows, spec, t = _archive_runs(
        tmp_path, monkeypatch,
        ["2026-10-05T06:42:00+00:00", "2026-10-12T06:42:00+00:00"], fail=fail,
    )  # fmt: skip
    keys = [r["idempotency_key"] for r in rows]
    assert len(keys) == 2 and len(set(keys)) == 2, keys
    assert keys[0].endswith("|run:2026-10-05T06:42:00+00:00")
    assert keys[1].endswith("|run:2026-10-12T06:42:00+00:00")


def test_a_re_run_of_the_same_round_still_collapses(tmp_path, monkeypatch):
    """The watch counts ROUNDS: a re-run with the same run_as_of keeps ONE row."""
    rows, spec, t = _archive_runs(
        tmp_path, monkeypatch, ["2026-10-05T06:42:00+00:00", "2026-10-05T06:42:00+00:00"]
    )
    assert len({r["idempotency_key"] for r in rows}) == 1


class _TickingClock(datetime):
    """``tournament.datetime`` whose ``now`` moves one second per call (a restart, a
    re-run): the same UTC date, a different instant every time."""

    t = datetime(2026, 10, 5, 12, 0, 0, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):  # noqa: ANN001, ANN206
        cls.t = cls.t + timedelta(seconds=1)
        return cls.t


def test_with_no_run_as_of_the_key_falls_back_to_the_wall_clock_date(tmp_path, monkeypatch, caplog):
    """No run identity: never swallow an attempt. The wall-clock DATE, with a WARNING
    (#2427 r2, item 5b): two calls a second apart (a restart) are ONE round, where the
    instant made each call a new key, and a streak of 2 on its own."""
    import sibyl.research.tournament as tour

    monkeypatch.setattr(tour, "datetime", _TickingClock)
    with caplog.at_level(logging.WARNING, logger="sibyl.research.tournament"):
        rows, spec, t = _archive_runs(tmp_path, monkeypatch, [None, None])
    keys = {r["idempotency_key"] for r in rows}
    assert len(rows) == 2 and len(keys) == 1, keys
    (key,) = keys
    assert key.endswith("|run:2026-10-05") and "|run:None" not in key
    assert any(
        "no run_as_of" in r.getMessage() and "wall-clock date" in r.getMessage()
        for r in caplog.records
    )


def test_control_a_promotion_s_key_is_byte_identical(tmp_path, monkeypatch):
    """PR-B binds promotions by these rows: a PASS key keeps main's exact format
    (``auto_promote|weather|<θ>|<n_rounds>|<stable reason>|bar:<digest>``), no run."""
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    t.run_as_of = "2026-10-05T06:42:00+00:00"
    board = {e.challenger_name: e for e in t.compute_leaderboard()}
    (d,) = [d for d in t.auto_promote_eligible(list(board.values()), _TxRegistry(reg),
                                               _verdict_db=object()) if d.promoted]  # fmt: skip
    (row,) = [r for r in rows if r.get("subject_id") == spec.name]
    assert row["idempotency_key"] == "|".join(
        ["auto_promote", "weather", spec.name, str(board[spec.name].n_rounds),
         t._stable_reason(d.reason)]
    ) + "|bar:" + t.PROMOTION_BAR.digest()  # fmt: skip
    # ...and a success is never read as a failure by #2427's watch
    assert "write_failure" not in row["reason_detail"]


def test_control_other_codes_keep_their_key(tmp_path, monkeypatch):
    """TRANSITION_REFUSED is an answer about the tier, not an infrastructure event: its
    key has no run segment (every evidence verdict stays deduped as designed)."""
    import sibyl.research.verdicts as V

    rows: list[dict[str, Any]] = []
    monkeypatch.setattr(V, "record_verdict", lambda db, **kw: rows.append(kw) or 1)
    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    t.run_as_of = "2026-10-05T06:42:00+00:00"
    tx = _TxRegistry(reg)
    tx.before_write = lambda r: r.promote(spec.name, "paper_active")
    d = _decide(t, tx)[spec.name]
    assert d.reason.code == ReasonCode.TRANSITION_REFUSED
    (row,) = [r for r in rows if r.get("subject_id") == spec.name]
    assert "|run:" not in row["idempotency_key"]


@pytest.mark.parametrize(
    ("fail", "kind"),
    [("write", "registry_write_failed"), ("prereg", "preregistration_failed")],
)
def test_both_infrastructure_codes_archive_their_evidence_with_its_kind(
    tmp_path, monkeypatch, fail, kind
):
    """reason_code holds the reason's TEXT (gmk, 08:27Z), so the watch cannot select on
    it: it selects ``reason_detail.write_failure.kind``, which names the code."""
    rows, spec, t = _archive_runs(tmp_path, monkeypatch, ["2026-10-05T06:42:00+00:00"],
                                  fail=fail)  # fmt: skip
    (row,) = rows
    evidence = row["reason_detail"]["write_failure"]
    assert evidence["kind"] == kind
    assert evidence["exc_type"] and evidence["message"]


def test_a_preregistration_failure_records_the_database_s_error_not_just_its_wrapper(
    tmp_path, monkeypatch
):
    """#2427 r2 item 12: the flip's side effect fails INSIDE ``transition``, which raises
    ``TransitionSideEffectFailed`` (pgcode None) from the database's error. The evidence
    names the wrapper AND its ``__cause__``: the SQLSTATE that tells a grant from a bug."""
    rows, spec, t = _archive_runs(tmp_path, monkeypatch, ["2026-10-05T06:42:00+00:00"],
                                  fail="prereg")  # fmt: skip
    (row,) = rows
    evidence = row["reason_detail"]["write_failure"]
    assert (evidence["exc_type"], evidence["pgcode"]) == ("TransitionSideEffectFailed", None)
    cause = evidence["cause"]
    assert (cause["exc_type"], cause["pgcode"]) == ("_PgCode", "42501")
    assert "permission denied" in cause["message"]


def test_the_flip_takes_the_familys_registration_lock(tmp_path, monkeypatch):
    """RSI S3: the flip passes the family's registration lock, the key the budgeted
    registration holds, so a flip and a registration of the family serialise; the
    canary's Edge A passes the same key (one lock order, ``registry.transition``)."""
    from sibyl.research.weather_predictor import FAMILY_TAG

    wp, t, reg, specs = _v3_tour(tmp_path, monkeypatch, {(0.5, 0.5): _good25()})
    (spec,) = specs.values()
    seen: list[dict[str, Any]] = []

    class _Recording(_TxRegistry):
        def transition(self, model_id: str, *, then: Any = None, **kw: Any) -> bool:
            seen.append(kw)
            return super().transition(model_id, then=then, **kw)

    d = _decide(t, _Recording(reg))[spec.name]
    assert d.promoted is True, d.reason
    (kw,) = seen
    assert kw["lock_keys"] == (FAMILY_TAG,)
    assert kw["require_tier_empty"] is True
