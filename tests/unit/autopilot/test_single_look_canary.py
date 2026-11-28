"""RSI S3a-2a: the single-look canary (S3 design v3.2.1 §3, §3.1, §3.2, §3.3).

For a SINGLE-LOOK domain (weather), ``canary_check`` dispatches to the single-look
canary. Two lanes run on every run: Lane P (source = the paper_active θ), then Lane S
(source = the shadow θ). Each acts on the FIRST DURABLE look-1 decision,
``F = look1_decisions.read_first(key)``, never on this run's recompute, and moves a tier
only through ``ModelRegistry.transition`` (never ``promote``). Every automatic
serving-tier write requires F == PASS, in advisory and mandatory mode alike, and no
automatic production write exists for a single-look θ.

Driven through the REAL ``canary_check`` with an injected live verdict (the recompute
``R``) and a MODELLED PostgreSQL (the decision store, its archive copy, the
pre-registrations). Each test fails on origin/main ``18373da37`` (where weather runs
S2''s look-1 block), except the ones marked CONTROL.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import sibyl.autopilot.live_confirmation as lc
import sibyl.autopilot.look1_decisions as L
import sibyl.autopilot.retrain_loop as rl
import sibyl.models.registry as registry_mod
import sibyl.research.tournament as tournament_mod
from sibyl.autopilot.retrain_loop import AutopilotConfig, canary_check
from sibyl.models.registry import ModelEntry, ModelRegistry

#: The family registered Mon 09-28 02:42 EDT; the flip (the pre-registration, the look
#: grid's anchor) is the Oct 19 round; look-1 lands ~Nov 2 (design §3.3).
FAMILY_REG = datetime(2026, 9, 28, 6, 42, tzinfo=UTC)
FLIP = datetime(2026, 10, 19, 6, 42, tzinfo=UTC)
LOOK1_AT = datetime(2026, 11, 2, 6, 0, tzinfo=UTC)
PARENT = "weather_v2"
THETA = "weather_logit_blend_v1_aaaa"
THETA2 = "weather_logit_blend_v1_bbbb"
DIGEST = "d" * 64
DIGEST2 = "e" * 64
SHA_A = "a" * 64
SHA_B = "b" * 64
MK = "weather_event_brier_look1"
GRADUATION_WARNING = (
    "{model} v{version} passed look-1 and is served in paper_active; graduation is "
    "operator-only (parent dependency), see the S3 graduation runbook"
)


# ── the modelled PostgreSQL ─────────────────────────────────────────────────────

_STORE_INSERT_COLS = (
    "decision_key",
    "domain",
    "model_id",
    "model_version",
    "metric_kind",
    "outcome",
    "reason_code",
    "event_set_sha256",
    "window_start",
    "window_end",
    "detail",
    "written_by",
)


class _Db:
    """``live_gate_decisions`` (UNIQUE decision_key, ``ON CONFLICT DO NOTHING``,
    ``decided_at`` = the transaction's ``now()``), ``research_verdicts`` (UNIQUE
    idempotency_key), ``promotion_trial_registry`` (read), and a transaction that commits
    on success and rolls back on an exception."""

    def __init__(self, clock: datetime) -> None:
        self.clock = clock
        self.store: dict[str, dict[str, Any]] = {}
        self.archive: dict[str, tuple[Any, ...]] = {}
        self.prereg: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.fail_store_read = False
        self.fail_prereg_read = False
        self.fail_archive = False
        #: every look-1 decision OFFERED to the store, in order (first-wins or not)
        self.attempts: list[str] = []

    @contextmanager
    def transaction(self) -> Any:
        conn = _Conn(self)
        yield conn  # an exception propagates here: nothing staged is applied
        self.store.update(conn.store)
        self.archive.update(conn.archive)

    def fetch_one_dict(self, query: str, params: Any = None) -> Any:
        q = " ".join(query.split())
        if "FROM promotion_trial_registry" in q:
            if self.fail_prereg_read:
                raise ConnectionError("promotion_trial_registry: connection refused")
            domain, model_id, version = params
            row = self.prereg.get((domain, model_id, int(version)))
            return None if row is None else dict(row)
        if "FROM live_gate_decisions" in q:
            if self.fail_store_read:
                raise ConnectionError("live_gate_decisions: connection refused")
            row = self.store.get(params[0])
            return None if row is None else dict(row)
        raise AssertionError(f"unexpected read: {q[:80]}")


class _Conn:
    def __init__(self, db: _Db) -> None:
        self.db = db
        self.store: dict[str, dict[str, Any]] = {}
        self.archive: dict[str, tuple[Any, ...]] = {}

    @contextmanager
    def cursor(self) -> Any:
        yield _Cursor(self)


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn, self.db, self._row = conn, conn.db, None

    def execute(self, query: str, params: Any = None) -> None:
        q = " ".join(query.split())
        if q.startswith("INSERT INTO live_gate_decisions"):
            key = params[0]
            self.db.attempts.append(params[5])
            if key not in self.db.store and key not in self.conn.store:
                row = dict(zip(_STORE_INSERT_COLS, params, strict=True))
                row["detail"] = json.loads(row["detail"])
                row["decided_at"] = self.db.clock
                self.conn.store[key] = row
        elif q.startswith("SELECT") and "FROM live_gate_decisions" in q:
            row = self.conn.store.get(params[0]) or self.db.store.get(params[0])
            self._row = None if row is None else dict(row)
        elif q.startswith("INSERT INTO research_verdicts"):
            if self.db.fail_archive:
                raise RuntimeError("research_verdicts: permission denied")
            key = next(p for p in params if isinstance(p, str) and p.startswith("live_look1:"))
            if key in self.db.archive or key in self.conn.archive:
                self._row = None
            else:
                self.conn.archive[key] = params
                self._row = (len(self.db.archive) + len(self.conn.archive),)
        else:
            raise AssertionError(f"unexpected SQL: {q[:80]}")

    def fetchone(self) -> Any:
        return self._row


def _key(model_id: str = THETA, version: int = 1) -> str:
    return f"live_look1:{MK}:{model_id}:v{version}"


def _seed(
    db: _Db,
    outcome: str,
    *,
    model_id: str = THETA,
    version: int = 1,
    decided_at: datetime = LOOK1_AT,
    sha: str = SHA_A,
) -> None:
    """F: a stored first decision, as ``record_first`` leaves it."""
    db.store[_key(model_id, version)] = {
        "decision_key": _key(model_id, version),
        "domain": "weather",
        "model_id": model_id,
        "model_version": version,
        "metric_kind": MK,
        "outcome": outcome,
        "reason_code": {"PASS": lc.PASS_SUPERIORITY, "FAIL": lc.FAIL_SUPERIORITY}.get(
            outcome, lc.INSUFFICIENT
        ),
        "event_set_sha256": sha,
        "window_start": FLIP,
        "window_end": decided_at,
        "detail": {"bar": {"min_n": 60, "superiority_n": 60}, "n_observations": 60},
        "decided_at": decided_at,
        "written_by": "auto:canary",
    }


def _prereg(db: _Db, model_id: str = THETA, version: int = 1, *, at: datetime = FLIP) -> None:
    db.prereg[("weather", model_id, version)] = {
        "model_id": model_id,
        "model_version": version,
        "domain": "weather",
        "metric_kind": MK,
        "min_n": 60,
        "superiority_n": 60,
        "epsilon_degradation": 0.02,
        "margin": 0.02,
        "max_mismatch_frac": 0.5,
        "incumbent_id": PARENT,
        "incumbent_version": 2,
        "registered_at": at,
    }


# ── the recompute R ─────────────────────────────────────────────────────────────


class _R:
    """A live_confirmation_fn: weather's verdict for every θ asked about, at look-1
    (``look1=True``) or before it. ``by_model`` overrides the verdict per θ."""

    def __init__(
        self,
        verdict: str = lc.INSUFFICIENT,
        *,
        look1: bool = False,
        sha: str = SHA_A,
        ci_low: float | None = None,
        by_model: dict[str, tuple[str, bool]] | None = None,
        window: list[str] | None = None,
    ) -> None:
        self.verdict, self.look1, self.sha, self.ci_low = verdict, look1, sha, ci_low
        self.window = window
        self.by_model = by_model or {}
        self.calls: list[str] = []

    def __call__(self, **kw: Any) -> lc.LiveConfirmation:
        self.calls.append(kw["challenger_id"])
        self.asked_at = kw.get("now")
        verdict, look1 = self.by_model.get(kw["challenger_id"], (self.verdict, self.look1))
        now = kw.get("now") or LOOK1_AT
        passed = verdict in lc._PASSING_VERDICTS
        ci_low = self.ci_low
        if ci_low is None and look1 and verdict != lc.INSUFFICIENT:
            ci_low = 0.03 if passed else -0.02
        return lc.LiveConfirmation(
            domain=kw["domain"],
            challenger_id=kw["challenger_id"],
            challenger_version=kw["challenger_version"],
            incumbent_id=PARENT,
            incumbent_version=2,
            metric_kind=MK,
            verdict=verdict,
            stage="superiority",
            passed=passed,
            pre_registered=True,
            n_matched=60 if look1 else 20,
            n_dropped_universe_mismatch=0,
            mismatch_frac=0.0,
            mean_delta=0.01,
            delta_ci_low=ci_low,
            delta_ci_high=None,
            low_sample=not look1,
            min_n=60,
            superiority_n=60,
            reason=f"stub {verdict}",
            paired={
                "verdict_inputs": {
                    "look1_reached": look1,
                    "window": self.window or [FLIP.isoformat(), now.isoformat()],
                    "event_set_sha256": self.sha,
                    "n_dates": 14,
                    "seed": 424242,
                    "spec": "paired_gate_v1",
                    "spec_digest": "s" * 64,
                    "predictor_digest": DIGEST,
                }
            },
        )


def _pre_look1() -> _R:
    return _R(lc.INSUFFICIENT, look1=False)


# ── registry, config, Layer-0 state ─────────────────────────────────────────────


def _entry(
    model_id: str,
    version: int,
    status: str,
    root: Path,
    *,
    registered_at: datetime = FAMILY_REG,
    digest: str | None = None,
) -> ModelEntry:
    path = root / "models" / model_id
    path.mkdir(parents=True, exist_ok=True)
    return ModelEntry(
        model_id=model_id,
        domain="weather",
        version=version,
        path=str(path),
        status=status,
        trained_at=registered_at.isoformat(),
        registered_at=registered_at.isoformat(),
        n_features=0,
        metrics={"config_hash": digest} if digest else {},
    )


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    return ModelRegistry(path=tmp_path / "registry.json", backend="json")


def _world(
    registry: ModelRegistry,
    root: Path,
    *,
    production: str | None = PARENT,
    shadow: str | None = THETA,
    paper_active: str | None = None,
    shadow_registered_at: datetime = FAMILY_REG,
) -> None:
    if production is not None:
        registry.register(_entry(production, 2, "production", root))
    if shadow is not None:
        registry.register(
            _entry(
                shadow,
                1,
                "shadow_production",
                root,
                registered_at=shadow_registered_at,
                digest=DIGEST if shadow == THETA else DIGEST2,
            )
        )
    if paper_active is not None:
        registry.register(
            _entry(
                paper_active,
                1,
                "paper_active",
                root,
                digest=DIGEST if paper_active == THETA else DIGEST2,
            )
        )


def _status(registry: ModelRegistry, model_id: str) -> str:
    return registry.get(model_id).status  # type: ignore[union-attr]


def _cfg(tmp_path: Path, mode: str = "mandatory", *, dry_run: bool = False) -> AutopilotConfig:
    return AutopilotConfig(
        min_shadow_weeks=3,
        canary_metric="ic",
        audit_path=str(tmp_path / "audit.jsonl"),
        live_gate_mode=mode,
        dry_run=dry_run,
    )


def _round(
    at: datetime,
    *,
    name: str = THETA,
    ic: float | None = 0.81,
    digest: str | None = DIGEST,
    baseline_brier: float | None = 0.2,
    events: int = 3,
) -> dict[str, Any]:
    paired = (
        None
        if baseline_brier is None
        else {
            "baseline_brier": baseline_brier,
            "events": [[f"KXHIGH-{i}", 0.2, 0.19, 6] for i in range(events)],
        }
    )
    return {
        "challenger_name": name,
        "round_at": at.isoformat(),
        "ic": ic,
        "n_observations": events,
        "n_tickers": events,
        "predictor_digest": digest if ic is not None else None,
        "paired": paired if ic is not None else None,
    }


def _write_state(path: Path, rounds: list[dict[str, Any]]) -> None:
    challengers = {
        name: {
            "name": name,
            "active": True,
            "tags": ["weather_theta"],
            "predictor": {"family": "weather_logit_blend", "theta": {"a": 1.0, "b": 0.1}},
            "predictor_digest": digest,
            "registered_at": FAMILY_REG.isoformat(),
        }
        for name, digest in ((THETA, DIGEST), (THETA2, DIGEST2))
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"challengers": challengers, "rounds": rounds}))


@pytest.fixture
def state_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The weather venue tournament state, in tmp_path. It holds, by default, one scored
    round of each θ, 7 days before look-1 (Layer 0 PRESENT for Edge A)."""
    path = tmp_path / "tournament_state_weather_venue_v3.json"
    monkeypatch.setattr(tournament_mod, "WEATHER_VENUE_STATE_PATH", path)
    _write_state(
        path,
        [
            _round(LOOK1_AT - timedelta(days=7) + timedelta(minutes=42)),
            _round(
                LOOK1_AT - timedelta(days=7) + timedelta(minutes=42), name=THETA2, digest=DIGEST2
            ),
        ],
    )
    return path


@pytest.fixture(autouse=True)
def _audit_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No audit write outside tmp_path (#2328)."""
    real = rl._append_audit

    def guarded(path, event):  # noqa: ANN001, ANN202
        assert tmp_path.resolve() in Path(path).resolve().parents, path
        return real(path, event)

    monkeypatch.setattr(rl, "_append_audit", guarded)


@pytest.fixture
def serves(monkeypatch: pytest.MonkeyPatch) -> None:
    """S3d's world, stated: the weather book serves paper_active (the shipped
    ``SERVED_TIERS`` since RSI S3), so the serving interlock does not refuse Edge A."""
    from sibyl.domains.weather import serving

    monkeypatch.setattr(serving, "SERVED_TIERS", frozenset({"paper_active"}))


@pytest.fixture
def serves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The world before S3d: the weather book serves no registry tier."""
    from sibyl.domains.weather import serving

    monkeypatch.setattr(serving, "SERVED_TIERS", frozenset())


def _run(
    registry: ModelRegistry,
    tmp_path: Path,
    db: _Db,
    fn: Any,
    *,
    now: datetime = LOOK1_AT,
    mode: str = "mandatory",
    dry_run: bool = False,
) -> dict[str, Any]:
    db.clock = now
    return canary_check(
        "weather",
        _cfg(tmp_path, mode, dry_run=dry_run),
        registry,
        now=now,
        db=db,
        live_confirmation_fn=fn,
        # Never consulted for weather (§4: the Layer-0 snapshot); a lookup that would
        # let the generic flow promote proves it.
        metric_lookup=lambda domain, model_id, metric: 0.9 if model_id != PARENT else 0.1,
    )


def _audit(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _transitions(registry: ModelRegistry, model_id: str, version: int = 1) -> list[tuple]:
    return [
        (t.from_status, t.to_status, t.written_by) for t in registry.transitions(model_id, version)
    ]


def _no_production_write(registry: ModelRegistry) -> None:
    assert registry.get_production("weather").model_id == PARENT  # type: ignore[union-attr]
    for model_id in (THETA, THETA2):
        if registry.get(model_id) is not None:
            assert all(to != "production" for _, to, _ in _transitions(registry, model_id))


# ═══ Lane S: source = the shadow θ (§3.2) ══════════════════════════════════════


def test_s_unreadable_store_holds_even_on_a_look1_fail_recompute(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    """F UNREADABLE → HOLD. The recompute is never acted on, even a FAIL."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    db.fail_store_read = True
    result = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True))
    assert _status(registry, THETA) == "shadow_production"
    assert _transitions(registry, THETA) == []
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("hold", "look1_record_unreadable"), s


@pytest.mark.parametrize("days", [1, 14, 27])
def test_s_absent_before_look1_holds_pre_look1(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, days: int
) -> None:
    """F ABSENT and look-1 not reached → an explicit HOLD ``pre_look1``: the generic flow
    (the soak floor, the canary metric, a production write) is never entered."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    result = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=days))
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("hold", "pre_look1"), s
    assert db.store == {}  # nothing to record before look-1
    assert _status(registry, THETA) == "shadow_production"
    _no_production_write(registry)


@pytest.mark.parametrize(
    ("elapsed", "retired"),
    [
        (timedelta(days=28) - timedelta(seconds=1), False),
        (timedelta(days=28), True),
        (timedelta(days=40), True),
    ],
)
def test_s_look1_never_arrived_retires_at_28_days_from_the_flip(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    caplog: pytest.LogCaptureFixture,
    elapsed: timedelta,
    retired: bool,
) -> None:
    """F1's ESCAPE: ``now − flip ≥ LOOK1_MAX_WAIT = 28 d`` → deprecated, named
    ``look1_never_arrived``, with a WARNING and an audit event. The flip is the
    pre-registration's ``registered_at``, not the θ's (older) family registration."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db, at=FLIP)
    with caplog.at_level(logging.WARNING):
        result = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + elapsed)
    assert _status(registry, THETA) == ("deprecated" if retired else "shadow_production")
    s = result["shadow"]
    if not retired:
        assert (s["decision"], s["code"]) == ("hold", "pre_look1"), s
        return
    assert (s["decision"], s["code"], s["why"]) == (
        "retired",
        "look1_never_arrived",
        "look1_max_wait",
    ), s
    assert _status(registry, THETA) == "deprecated"
    assert _transitions(registry, THETA) == [("shadow_production", "deprecated", "auto:canary")]
    assert any(
        r.levelno == logging.WARNING and "look1_never_arrived" in r.getMessage()
        for r in caplog.records
    )
    events = [e for e in _audit(tmp_path) if e.get("lane") == "shadow"]
    assert events and events[-1]["code"] == "look1_never_arrived"


def test_s_a_confirmed_missing_preregistration_retires_at_once_at_error(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The pre-registration read SUCCEEDS and finds no row: the θ can never reach look-1
    (a pipeline defect), so it is retired at once, logged at ERROR."""
    _world(registry, tmp_path)
    db = _Db(FLIP + timedelta(days=1))
    with caplog.at_level(logging.WARNING):
        result = _run(
            registry,
            tmp_path,
            db,
            _R(lc.NO_PRE_REGISTRATION, look1=False),
            now=FLIP + timedelta(days=1),
        )
    assert _status(registry, THETA) == "deprecated"
    s = result["shadow"]
    assert (s["decision"], s["code"], s["why"]) == (
        "retired",
        "look1_never_arrived",
        "no_pre_registration",
    ), s
    assert any(
        r.levelno == logging.ERROR and "no_pre_registration" in r.getMessage()
        for r in caplog.records
    )


def test_s_an_unreadable_preregistration_holds_and_never_retires(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """A transient read failure never deprecates a θ that passed its gate, however late."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    db.fail_prereg_read = True
    result = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=60))
    assert _status(registry, THETA) == "shadow_production"
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("hold", "preregistration_unreadable"), s
    # A stuck hold: it pages (ruling (b)), the cause in the details.
    ((event, _m, details, severity),) = pages.sent
    assert (event, severity, details["cause"]) == (
        "single_look_stuck",
        "critical",
        "preregistration_unreadable",
    )


@pytest.mark.parametrize("verdict", [lc.PASS_SUPERIORITY, lc.FAIL_SUPERIORITY])
def test_s_absent_with_a_look1_recompute_holds_look1_record_absent(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, verdict: str, pages: _Pages
) -> None:
    """The record did not land (the archive write failed, so the transaction rolled back):
    F is ABSENT while R is a look-1 decision → HOLD, retried next run. Even a FAIL waits
    for its record: the canary acts on F only (§2, N13)."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    db.fail_archive = True
    result = _run(registry, tmp_path, db, _R(verdict, look1=True))
    assert _status(registry, THETA) == "shadow_production"
    assert db.store == {} and db.archive == {}
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("hold", "look1_record_absent"), s
    # A write that keeps failing is a stuck hold: it pages (ruling (b)).
    assert [(e, d["cause"]) for e, _m, d, _s in pages.sent] == [
        ("single_look_stuck", "look1_record_absent")
    ]


@pytest.mark.parametrize("verdict", [lc.FAIL_SUPERIORITY, lc.FAIL_DEGRADATION])
@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_s_a_look1_fail_is_recorded_then_revoked(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, mode: str, verdict: str
) -> None:
    """R is a look-1 FAIL (superiority, or non-inferiority): it is recorded (store +
    archive, one transaction), F reads it back, and the shadow is revoked through a
    CONDITIONAL transition. In either mode, and BEFORE the soak floor (registered a week
    ago): look-1 is final, so neither holds a revoke back."""
    _world(registry, tmp_path, shadow_registered_at=LOOK1_AT - timedelta(weeks=1))
    db = _Db(LOOK1_AT)
    _prereg(db)
    result = _run(registry, tmp_path, db, _R(verdict, look1=True), mode=mode)
    assert _transitions(registry, THETA) == [("shadow_production", "deprecated", "auto:canary")]
    assert db.store[_key()]["outcome"] == "FAIL"
    assert _key() in db.archive
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("revoked", "look1_fail"), s


def test_s_a_later_run_acts_on_the_first_record_not_the_recompute(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """DRIFT: F is a PASS (event set A); this run's recompute is a FAIL on event set B (a
    retroactive ledger edit). The first record stands: no revoke, the drift is REPORTED
    at WARNING, and the store is unchanged."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT + timedelta(days=1))
    _prereg(db)
    _seed(db, "PASS", sha=SHA_A)
    before = dict(db.store[_key()])
    with caplog.at_level(logging.WARNING):
        result = _run(
            registry,
            tmp_path,
            db,
            _R(lc.FAIL_SUPERIORITY, look1=True, sha=SHA_B),
            now=LOOK1_AT + timedelta(days=1),
        )
    s = result["shadow"]
    # The first record (PASS) is what is acted on: the PASS ladder runs to Edge A.
    assert (s["decision"], s["code"]) == ("advanced", "edge_a"), s
    assert s["look1_drift"] == {
        "first": {
            "outcome": "PASS",
            "event_set_sha256": SHA_A,
            "window": [FLIP.isoformat(), LOOK1_AT.isoformat()],
        },
        "recompute": {
            "outcome": "FAIL",
            "event_set_sha256": SHA_B,
            "window": [FLIP.isoformat(), (LOOK1_AT + timedelta(days=1)).isoformat()],
        },
    }
    assert db.store[_key()] == before
    assert _status(registry, THETA) == "paper_active"  # never revoked on the recompute
    assert any(
        r.levelno == logging.WARNING and "look1_drift" in r.getMessage() for r in caplog.records
    )


@pytest.mark.parametrize(
    ("since_first", "retired"),
    [(timedelta(hours=24) - timedelta(seconds=1), False), (timedelta(hours=24), True)],
)
def test_s_final_insufficient_holds_then_retires_after_one_canary_period(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    caplog: pytest.LogCaptureFixture,
    since_first: timedelta,
    retired: bool,
) -> None:
    """F INSUFFICIENT → HOLD ``look1_final_insufficient`` (WARNING), then deprecated once
    ``now − F.decided_at ≥ INSUFFICIENT_RETIRE_AFTER = 24 h`` (ruling 3, §8 Q2)."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "INSUFFICIENT", decided_at=LOOK1_AT)
    with caplog.at_level(logging.WARNING):
        result = _run(registry, tmp_path, db, _pre_look1(), now=LOOK1_AT + since_first)
    assert _status(registry, THETA) == ("deprecated" if retired else "shadow_production")
    s = result["shadow"]
    if retired:
        assert (s["decision"], s["code"]) == ("retired", "look1_insufficient_retired"), s
        assert _status(registry, THETA) == "deprecated"
        assert _transitions(registry, THETA) == [("shadow_production", "deprecated", "auto:canary")]
    else:
        assert (s["decision"], s["code"]) == ("hold", "look1_final_insufficient"), s
        assert _status(registry, THETA) == "shadow_production"
        assert any(
            r.levelno == logging.WARNING and "look1_final_insufficient" in r.getMessage()
            for r in caplog.records
        )


# ── Edge A: the PASS ladder, the first failing step named ───────────────────────


def _edge_a_world(registry: ModelRegistry, root: Path, step: str) -> None:
    if step == "no_production":
        _world(registry, root, production=None)
    elif step == "parent_rollover":
        _world(registry, root, production="weather_logit_blend_v1_cccc")
    elif step == "soak_floor":
        _world(registry, root, shadow_registered_at=LOOK1_AT - timedelta(weeks=2))
    elif step == "paper_active_occupied":
        _world(registry, root, paper_active=THETA2)
    else:
        _world(registry, root)


@pytest.mark.parametrize(
    "step",
    [
        "no_production",
        "parent_rollover",
        "soak_floor",
        "layer0_no_round",
        "paper_active_occupied",
        "edge_a",
    ],
)
@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_s_edge_a_ladder_names_the_first_failing_step(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    serves: None,
    step: str,
    mode: str,
) -> None:
    """F == PASS → (0) no_production, (1) parent_rollover, (2) the soak floor, (3) Layer 0
    PRESENCE, (4) paper_active_occupied, (5) the serving interlock (lifted here, as S3d
    will), (6) ``transition(shadow_production → paper_active, require_tier_empty)``.
    Whatever the mode. No production write, ever."""
    _edge_a_world(registry, tmp_path, step)
    if step == "layer0_no_round":
        _write_state(state_path, [])
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "PASS")
    if step == "paper_active_occupied":
        _seed(db, "PASS", model_id=THETA2)
    result = _run(registry, tmp_path, db, _pre_look1(), mode=mode)
    assert registry.get(THETA).status != "production"  # type: ignore[union-attr]
    assert _status(registry, THETA) == ("paper_active" if step == "edge_a" else "shadow_production")
    s = result["shadow"]
    if step == "edge_a":
        assert (s["decision"], s["code"]) == ("advanced", "edge_a"), s
        assert _status(registry, THETA) == "paper_active"
        assert _transitions(registry, THETA) == [
            ("shadow_production", "paper_active", "auto:canary")
        ]
    else:
        assert (s["decision"], s["code"]) == ("hold", step), s
        assert _status(registry, THETA) == "shadow_production"
        assert _transitions(registry, THETA) == []
    if registry.get_production("weather") is not None:
        assert all(to != "production" for _, to, _ in _transitions(registry, THETA))
    assert registry.get(THETA).status != "production"  # type: ignore[union-attr]


def test_s_edge_a_is_held_when_the_book_does_not_serve_paper_active(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, serves_nothing: None
) -> None:
    """Step (5), the capability: a book that does not serve paper_active (the world before
    S3d) holds a PASS with every other step met."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "PASS")
    result = _run(registry, tmp_path, db, _pre_look1())
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("hold", "serving_interlock"), s
    assert "paper_active not served" in s["reason"]
    assert _status(registry, THETA) == "shadow_production"


def test_s_edge_a_advances_only_under_the_familys_registration_lock(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RSI S3 (the shipped capability): Edge A's one conditional transition carries the
    family's registration lock, taken before the row locks (``transition(lock_keys=)``).
    A registry that writes only under that lock advances; the PG statement order is
    pinned in tests/unit/models/test_registry_transition.py and on real PG."""
    from sibyl.research.weather_predictor import FAMILY_TAG

    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "PASS")
    real = registry.transition
    calls: list[dict[str, Any]] = []

    def locked_only(model_id: str, **kw: Any) -> bool:
        calls.append(kw)
        if FAMILY_TAG not in kw.get("lock_keys", ()):
            return False  # no family lock: never written
        return bool(real(model_id, **kw))

    monkeypatch.setattr(registry, "transition", locked_only)
    result = _run(registry, tmp_path, db, _pre_look1())
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("advanced", "edge_a"), s
    assert _status(registry, THETA) == "paper_active"
    (kw,) = calls
    assert (kw["expected"], kw["to"], kw["require_tier_empty"]) == (
        "shadow_production",
        "paper_active",
        True,
    )
    assert kw["lock_keys"] == (FAMILY_TAG,)


def test_s_edge_a_transition_refused_is_a_named_hold(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    serves: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``transition`` answers False (a concurrent claimant took the tier, the source
    moved): a HOLD named ``transition_refused``, never a claimed advance."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "PASS")
    monkeypatch.setattr(registry, "transition", lambda *a, **kw: False)
    result = _run(registry, tmp_path, db, _pre_look1())
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("hold", "transition_refused"), s


@pytest.mark.parametrize("mode", ["advisory", "mandatory"])
def test_edge_a_requires_f_pass_whatever_the_mode(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, serves: None, mode: str
) -> None:
    """Every automatic serving-tier write needs F == PASS. Under ``advisory``, with the
    canary metric beating production, the soak floor met, an EMPTY paper_active and the
    serving capability present, a θ with no recorded look-1 moves NOWHERE: neither to
    paper_active nor to production."""
    _world(registry, tmp_path)
    db = _Db(FLIP + timedelta(days=10))
    _prereg(db)
    result = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=10), mode=mode)
    assert _status(registry, THETA) == "shadow_production"
    _no_production_write(registry)
    assert result["shadow"]["code"] == "pre_look1", result


@pytest.mark.parametrize("f_outcome", ["FAIL", "INSUFFICIENT", "ABSENT_28D"])
def test_s_cleanup_runs_when_production_is_not_the_parent(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, f_outcome: str
) -> None:
    """F5: only Edge A depends on the incumbent. The revoke, the INSUFFICIENT retire and
    ``look1_never_arrived`` run whatever production holds, so a refuted θ is always
    cleaned up."""
    _world(registry, tmp_path, production="weather_logit_blend_v1_cccc")
    db = _Db(LOOK1_AT)
    _prereg(db)
    now = LOOK1_AT + timedelta(days=2)
    if f_outcome == "ABSENT_28D":
        now = FLIP + timedelta(days=29)
    else:
        _seed(db, f_outcome)
    result = _run(registry, tmp_path, db, _pre_look1(), now=now)
    assert _status(registry, THETA) == "deprecated"
    assert result["shadow"]["decision"] in ("revoked", "retired"), result


# ═══ Lane P: source = the paper_active θ (§3.1) ════════════════════════════════


def test_p_unreadable_store_holds(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    _world(registry, tmp_path, shadow=None, paper_active=THETA)
    db = _Db(LOOK1_AT)
    db.fail_store_read = True
    result = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True))
    assert _status(registry, THETA) == "paper_active"
    p = result["paper_active"]
    assert (p["decision"], p["code"]) == ("hold", "look1_record_unreadable"), p


def test_p_absent_holds_no_look1_record_and_warns(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An operator-placed θ with no recorded look-1 is never demoted on a recompute, even a
    FAIL one (known limit 4): HOLD with a WARNING each run (ruling Q3)."""
    _world(registry, tmp_path, shadow=None, paper_active=THETA)
    db = _Db(LOOK1_AT)
    with caplog.at_level(logging.WARNING):
        result = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True))
    assert _status(registry, THETA) == "paper_active"
    p = result["paper_active"]
    assert (p["decision"], p["code"]) == ("hold", "no_look1_record"), p
    assert db.store == {}  # Lane P never records: its source's look-1 is Lane S's
    assert any(
        r.levelno == logging.WARNING and "no_look1_record" in r.getMessage() for r in caplog.records
    )


def test_p_a_recorded_fail_demotes_through_a_conditional_transition(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    _world(registry, tmp_path, shadow=None, paper_active=THETA)
    db = _Db(LOOK1_AT)
    _seed(db, "FAIL")
    result = _run(registry, tmp_path, db, _R(lc.PASS_SUPERIORITY, look1=True))
    assert _transitions(registry, THETA) == [("paper_active", "deprecated", "auto:canary")]
    p = result["paper_active"]
    assert (p["decision"], p["code"]) == ("demoted", "look1_fail"), p


@pytest.mark.parametrize(
    ("since_first", "retired"),
    [(timedelta(hours=23, minutes=59), False), (timedelta(hours=24), True)],
)
def test_p_a_recorded_insufficient_retires_after_one_canary_period(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, since_first: timedelta, retired: bool
) -> None:
    _world(registry, tmp_path, shadow=None, paper_active=THETA)
    db = _Db(LOOK1_AT)
    _seed(db, "INSUFFICIENT", decided_at=LOOK1_AT)
    result = _run(registry, tmp_path, db, _pre_look1(), now=LOOK1_AT + since_first)
    assert _status(registry, THETA) == ("deprecated" if retired else "paper_active")
    p = result["paper_active"]
    if retired:
        assert (p["decision"], p["code"]) == ("retired", "look1_insufficient_retired"), p
        assert _transitions(registry, THETA) == [("paper_active", "deprecated", "auto:canary")]
    else:
        assert (p["decision"], p["code"]) == ("hold", "look1_final_insufficient"), p


@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_p_a_recorded_pass_holds_graduation_operator_only_and_writes_nothing(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    serves: None,
    caplog: pytest.LogCaptureFixture,
    mode: str,
) -> None:
    """Q1: no automatic production write for a single-look θ, ever. With the recompute
    PASSING, the canary metric beating production and the serving capability present,
    the registry file is byte-identical after the run, the daily WARNING names the θ and
    the runbook, and the READ-ONLY readiness report is attached."""
    _world(registry, tmp_path, shadow=None, paper_active=THETA)
    db = _Db(LOOK1_AT)
    _seed(db, "PASS")
    before = (tmp_path / "registry.json").read_bytes()
    with caplog.at_level(logging.WARNING):
        result = _run(
            registry,
            tmp_path,
            db,
            _R(lc.PASS_SUPERIORITY, look1=True),
            now=LOOK1_AT + timedelta(days=3),
            mode=mode,
        )
    assert (tmp_path / "registry.json").read_bytes() == before
    assert _transitions(registry, THETA) == []
    p = result["paper_active"]
    assert (p["decision"], p["code"]) == ("hold", "graduation_operator_only"), p
    warning = GRADUATION_WARNING.format(model=THETA, version=1)
    assert any(
        r.levelno == logging.WARNING and r.getMessage() == warning for r in caplog.records
    ), [r.getMessage() for r in caplog.records]
    readiness = p["readiness"]
    assert set(readiness) >= {
        "entry_at",
        "round",
        "layer0",
        "served",
        "production_is_parent",
        "ready",
    }, readiness
    assert readiness["ready"] is False
    assert readiness["production_is_parent"] is True


# ═══ Both lanes in one run (ruling 6, F6, F20, N3) and Q1's cost ════════════════


def test_both_lanes_run_a_fail_first_shadow_is_revoked_while_a_paper_active_holds(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    """N3: under S2''s ``elif`` a paper_active hid the shadow completely."""
    _world(registry, tmp_path, shadow=THETA2, paper_active=THETA)
    db = _Db(LOOK1_AT)
    _prereg(db, THETA2)
    _seed(db, "PASS", model_id=THETA)
    result = _run(
        registry,
        tmp_path,
        db,
        _R(by_model={THETA2: (lc.FAIL_SUPERIORITY, True), THETA: (lc.PASS_SUPERIORITY, True)}),
        now=LOOK1_AT + timedelta(days=1),
    )
    assert _status(registry, THETA2) == "deprecated"
    assert _status(registry, THETA) == "paper_active"
    assert result["paper_active"]["code"] == "graduation_operator_only", result
    assert (result["shadow"]["decision"], result["shadow"]["code"]) == ("revoked", "look1_fail")
    lanes = [e["lane"] for e in _audit(tmp_path) if e.get("event") == "autopilot_canary"]
    assert lanes == ["paper_active", "shadow"]  # one audit event per lane, P first


def test_one_run_may_make_two_mutations_a_p_demote_then_an_s_edge_a(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, serves: None
) -> None:
    """F20: at most one mutation per LANE. P runs first, so its demote vacates
    paper_active and S's Edge A uses the slot in the same run."""
    _world(registry, tmp_path, shadow=THETA, paper_active=THETA2)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "FAIL", model_id=THETA2)
    _seed(db, "PASS", model_id=THETA)
    result = _run(registry, tmp_path, db, _pre_look1())
    assert _status(registry, THETA2) == "deprecated"
    assert _status(registry, THETA) == "paper_active"
    assert result["paper_active"]["decision"] == "demoted", result
    assert result["shadow"]["decision"] == "advanced", result


def test_the_error_boundary_a_raising_lane_p_does_not_stop_lane_s(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F6: each lane in its own try/except, logged at ERROR; the other lane still runs."""
    _world(registry, tmp_path, shadow=THETA)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "FAIL")

    def boom(domain: str) -> Any:
        raise RuntimeError("paper_active tier unreadable")

    monkeypatch.setattr(registry, "get_paper_active", boom)
    with caplog.at_level(logging.ERROR):
        result = _run(registry, tmp_path, db, _pre_look1())
    assert _status(registry, THETA) == "deprecated"
    assert result["paper_active"]["decision"] == "lane_error", result
    assert "paper_active tier unreadable" in result["paper_active"]["error"]
    assert (result["shadow"]["decision"], result["shadow"]["code"]) == ("revoked", "look1_fail")
    assert _status(registry, THETA) == "deprecated"
    assert any(r.levelno == logging.ERROR and "lane" in r.getMessage() for r in caplog.records)


def test_a_lane_with_no_source_is_named_and_mutates_nothing(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    _world(registry, tmp_path, shadow=None)
    db = _Db(LOOK1_AT)
    before = (tmp_path / "registry.json").read_bytes()
    result = _run(registry, tmp_path, db, _pre_look1())
    assert result["paper_active"]["decision"] == "no_paper_active", result
    assert result["shadow"]["decision"] == "no_shadow", result
    assert (tmp_path / "registry.json").read_bytes() == before


@pytest.mark.parametrize("second", ["PASS", "FAIL", "INSUFFICIENT"])
def test_q1_cost_a_served_theta_blocks_only_the_next_edge_a(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, serves: None, second: str
) -> None:
    """While a served θ holds paper_active, the next θ's PASS holds
    ``paper_active_occupied``; its FAIL is still revoked and its INSUFFICIENT still
    retired, in the same runs."""
    _world(registry, tmp_path, shadow=THETA2, paper_active=THETA)
    db = _Db(LOOK1_AT)
    _prereg(db, THETA2)
    _seed(db, "PASS", model_id=THETA)
    _seed(db, second, model_id=THETA2, decided_at=LOOK1_AT)
    result = _run(registry, tmp_path, db, _pre_look1(), now=LOOK1_AT + timedelta(days=1))
    expected = {
        "PASS": ("hold", "paper_active_occupied", "shadow_production"),
        "FAIL": ("revoked", "look1_fail", "deprecated"),
        "INSUFFICIENT": ("retired", "look1_insufficient_retired", "deprecated"),
    }[second]
    assert _status(registry, THETA2) == expected[2]
    s = result["shadow"]
    assert (s["decision"], s["code"], _status(registry, THETA2)) == expected, s
    assert result["paper_active"]["code"] == "graduation_operator_only"
    assert _status(registry, THETA) == "paper_active"


# ═══ M4's contract: the store record Lane S writes (the S3a-1 panel, round 1) ══


@pytest.mark.parametrize(
    ("verdict", "reason_code"),
    [
        (lc.FAIL_SUPERIORITY, lc.FAIL_SUPERIORITY),
        (lc.PASS_SUPERIORITY, lc.PASS_SUPERIORITY),
        (lc.INSUFFICIENT_DATA_QUALITY_HALT, "halted_in_look1_window"),
        (lc.INSUFFICIENT, lc.INSUFFICIENT),  # look-1's undefined bound: FINAL
    ],
)
def test_m4_contract_the_store_record_and_its_archive_copy(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    verdict: str,
    reason_code: str,
) -> None:
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    copies: list[dict[str, Any]] = []
    real = L.insert_verdict_on

    def spy(cur: Any, **fields: Any) -> Any:
        copies.append(fields)
        return real(cur, **fields)

    monkeypatch.setattr(L, "insert_verdict_on", spy)
    _run(registry, tmp_path, db, _R(verdict, look1=True))
    row = db.store[_key()]
    assert row["written_by"] == "auto:canary"
    assert row["reason_code"] == reason_code
    assert row["event_set_sha256"] == SHA_A
    assert (row["window_start"], row["window_end"]) == (FLIP.isoformat(), LOOK1_AT.isoformat())
    assert row["metric_kind"] == MK and row["model_version"] == 1
    detail = row["detail"]
    assert set(detail) >= {
        "reason",
        "event_set_sha256",
        "window",
        "n_dates",
        "mean_delta",
        "delta_ci_low",
        "seed",
        "predictor_digest",
        "spec",
        "spec_digest",
        "incumbent",
        "bar",
        "n_observations",
    }, sorted(detail)
    assert detail["bar"] == {"min_n": 60, "superiority_n": 60}
    assert detail["n_observations"] == 60
    (copy,) = copies
    assert copy["written_by"] == "auto:canary"
    assert copy["reason_code"] == reason_code
    assert copy["idempotency_key"] == _key()
    assert copy["reason_detail"]["event_set_sha256"] == SHA_A
    assert (copy["evidence_start"], copy["evidence_end"]) == (
        FLIP.isoformat(),
        LOOK1_AT.isoformat(),
    )


def test_a_look1_recompute_is_recorded_once_and_the_first_record_stands(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    """Two runs, the second on a drifted recompute: the store keeps the FIRST."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _run(registry, tmp_path, db, _R(lc.PASS_SUPERIORITY, look1=True, sha=SHA_A))
    _run(
        registry,
        tmp_path,
        db,
        _R(lc.FAIL_SUPERIORITY, look1=True, sha=SHA_B),
        now=LOOK1_AT + timedelta(days=1),
    )
    row = db.store[_key()]
    assert (row["outcome"], row["event_set_sha256"]) == ("PASS", SHA_A)
    # The first run's PASS took Edge A (RSI S3 serves paper_active); the drifted FAIL
    # recompute never revokes it: Lane P acts on the first record and holds.
    assert _status(registry, THETA) == "paper_active"


# ═══ Dry run (PENDING tau's answer, S3a2_PLAN Q3) ══════════════════════════════


def test_a_dry_run_recomputes_but_records_and_moves_nothing(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    """S2''s dry-run semantics: the recompute runs and is reported; nothing is written
    (no store record, no registry move); a would-be move is labelled as a dry run, so no
    reader takes it for a real one. The audit line is still appended."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "FAIL")
    result = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True), dry_run=True)
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("dry_run_revoked", "look1_fail"), s
    assert _status(registry, THETA) == "shadow_production"
    assert _transitions(registry, THETA) == []
    assert [e["decision"] for e in _audit(tmp_path) if e.get("lane") == "shadow"] == [
        "dry_run_revoked"
    ]


def test_a_dry_run_does_not_record_a_look1_decision(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    result = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True), dry_run=True)
    assert db.store == {} and db.archive == {}
    assert result["shadow"]["code"] == "look1_record_absent", result


# ═══ The §3.3 timeline, day by day (and S2''s B1) ══════════════════════════════


class _Clock(datetime):
    """``datetime`` for the registry module, whose JSON transition log stamps ``now``:
    the entry record then carries the canary's clock, as PG's ``now()`` would."""

    current = LOOK1_AT

    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return cls.current if tz is not None else cls.current.replace(tzinfo=None)


def test_the_s33_timeline_edge_a_on_nov_2_and_never_a_production_write(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    serves: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The canary runs daily at 02:00 EDT (06:00Z here); the weekly round Mondays 06:42Z.
    Oct 20 … Nov 1: ``pre_look1``. Nov 2: look-1 PASS recorded, Edge A (the latest
    counted round is Oct 26, 7 days old: Layer 0 PRESENT). Nov 3 onward: Lane P holds
    ``graduation_operator_only`` and warns; its readiness report has no round
    ≥ entry + 7 d until Nov 10 (the Nov 9 06:42Z round). Production is weather_v2 on
    every day. Under S2''s code the Nov 2 run held (the metricless hold) and every later
    run was a DUPLICATE hold (B1)."""
    monkeypatch.setattr(registry_mod, "datetime", _Clock)
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    rounds_at = [FLIP + timedelta(weeks=w) for w in range(0, 4)]  # Oct 19 … Nov 9, 06:42Z
    fn = _R(lc.PASS_SUPERIORITY, look1=True)

    days = [datetime(2026, 10, 20, 6, 0, tzinfo=UTC) + timedelta(days=i) for i in range(22)]
    seen: dict[str, dict[str, Any]] = {}
    for day in days:
        _Clock.current = day
        _write_state(state_path, [_round(at) for at in rounds_at if at <= day])
        fn.look1 = day >= LOOK1_AT
        fn.verdict = lc.PASS_SUPERIORITY if fn.look1 else lc.INSUFFICIENT
        with caplog.at_level(logging.WARNING):
            seen[day.date().isoformat()] = _run(registry, tmp_path, db, fn, now=day)
        _no_production_write(registry)

    assert _transitions(registry, THETA) == [("shadow_production", "paper_active", "auto:canary")]
    for iso, result in seen.items():
        if iso < "2026-11-02":
            assert result["shadow"]["code"] == "pre_look1", (iso, result)
    nov2 = seen["2026-11-02"]
    assert (nov2["shadow"]["decision"], nov2["shadow"]["code"]) == ("advanced", "edge_a"), nov2
    assert _transitions(registry, THETA) == [("shadow_production", "paper_active", "auto:canary")]
    (entry,) = registry.transitions(THETA, 1)
    assert entry.at == LOOK1_AT.isoformat()
    for iso in [f"2026-11-{d:02d}" for d in range(3, 11)]:
        p = seen[iso]["paper_active"]
        assert (p["decision"], p["code"]) == ("hold", "graduation_operator_only"), (iso, p)
        assert seen[iso]["shadow"]["decision"] == "no_shadow"
        if iso < "2026-11-10":
            assert p["readiness"]["round"] is None, (iso, p["readiness"])
            assert p["readiness"]["layer0"]["code"] == "layer0_no_round_after_entry"
        else:
            assert p["readiness"]["round"]["round_at"] == (FLIP + timedelta(weeks=3)).isoformat()
            # served is the book's S3c capability file; there is none here: not ready
            assert p["readiness"]["ready"] is False
    assert _status(registry, THETA) == "paper_active"


# ═══ CONTROL: the six other domains are untouched ═══════════════════════════════


@pytest.mark.parametrize("domain", ["equities", "crypto", "economics", "mlb", "nfl", "nhl"])
def test_control_other_domains_never_reach_the_single_look_canary(
    tmp_path: Path, domain: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CONTROL (passes on main too): driven with a single-look-SHAPED verdict (a look-1
    FAIL), another domain gets today's generic decision, one dict with no lanes, and no
    conditional transition is ever made for it."""
    reg = ModelRegistry(path=tmp_path / "registry.json", backend="json")
    for model_id, version, status in (
        (f"{domain}_prod", 1, "production"),
        (f"{domain}_x", 2, "shadow_production"),
    ):
        path = tmp_path / "models" / model_id
        path.mkdir(parents=True, exist_ok=True)
        ts = (datetime.now(UTC) - timedelta(weeks=10)).isoformat()
        reg.register(
            ModelEntry(
                model_id=model_id,
                domain=domain,
                version=version,
                path=str(path),
                status=status,
                trained_at=ts,
                registered_at=ts,
                n_features=1,
            )
        )
    calls: list[Any] = []
    monkeypatch.setattr(reg, "transition", lambda *a, **kw: calls.append((a, kw)) or True)
    result = canary_check(
        domain,
        _cfg(tmp_path, "advisory"),
        reg,
        live_confirmation_fn=_R(lc.FAIL_SUPERIORITY, look1=True),
        metric_lookup=lambda d, m, metric: 0.1,
    )
    assert "shadow" not in result and "paper_active" not in result, result
    assert result["decision"] in {"hold", "promoted", "no_shadow"}, result
    assert calls == []


def test_control_the_single_look_domains_are_weather_only() -> None:
    """CONTROL. The dispatch set is ``live_confirmation.SINGLE_LOOK_DOMAINS``: weather, only."""
    assert lc.SINGLE_LOOK_DOMAINS == frozenset({"weather"})


def test_the_audit_events_carry_each_lane(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    _world(registry, tmp_path, paper_active=THETA2)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=3))
    events = [e for e in _audit(tmp_path) if e.get("event") == "autopilot_canary"]
    assert [(e["lane"], e["code"]) for e in events] == [
        ("paper_active", "no_look1_record"),
        ("shadow", "pre_look1"),
    ]
    assert all(e["domain"] == "weather" for e in events)


# ═══ Ruling (b), F1's escape: a READ FAULT is never a verdict (tau, 2026-09-30) ══
#
# Only a CLEAN "not reached yet" escapes at LOOK1_MAX_WAIT: no daily look can exist yet
# (now < flip + 1 day), or R carries a comparison with ``look1_reached`` False. Anything
# else with F ABSENT and no look-1 (R None: the gate raised; an INSUFFICIENT with no
# comparison: a read fault, a frozen-metric mismatch, superiority_n != min_n; look-1
# reached but undecided) HOLDS ``look1_unreadable`` at ERROR on every run and PAGES
# (critical ``single_look_stuck``, one incident per θ) on entry and on new evidence; it is
# never retired. A run whose Lane S is anything else sends ``single_look_unstuck`` until
# the incident's close is scheduled. The incident store is the truth of both.


class _Pages:
    """The canary's pager (``single_look_canary._notify``) over the REAL
    ``incident_delivery.deliver`` and ``IncidentIngress`` (incidents on, no Slack
    configured), with #2427's modelled store as the truth; each send recorded.
    ``deliver = False``: the send raises before reaching anything. ``slack = False``: Slack
    refuses it (the ingress still takes it)."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.sent: list[tuple[str, str, dict[str, Any], str]] = []
        self.deliver = True
        self.slack = True

    def __call__(
        self, event_type: str, message: str, details: dict[str, Any], severity: str
    ) -> Any:
        from sibyl.monitoring import incident_delivery

        self.sent.append((event_type, message, dict(details), severity))
        if not self.deliver:
            raise ConnectionError("pager: connection reset")
        got = incident_delivery.deliver(event_type, message, details, severity)
        return incident_delivery.Delivery(slack=got.slack and self.slack, incident=got.incident)

    def events(self) -> list[str]:
        return [e for e, *_ in self.sent]


@pytest.fixture(autouse=True)
def pages(monkeypatch: pytest.MonkeyPatch) -> _Pages:
    """No test pages for real: the REAL delivery and ingress over a modelled store. On a
    tree without the canary module (origin/main) the recorder simply sees nothing, so a
    test asserting a page fails on its assertion."""
    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import IncidentIngress
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector
    from unit.scripts.test_flip_write_watch_script import _Store

    store = _Store()
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    for var in ("SIBYL_WEBHOOK_URLS", "SLACK_WEBHOOK_URL", "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    ingress = IncidentIngress(store, DryRunProjector())
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: ingress)
    recorder = _Pages(store)
    try:
        import sibyl.autopilot.single_look_canary as slc_mod
    except ModuleNotFoundError:
        return recorder
    monkeypatch.setattr(slc_mod, "_notify", recorder)
    return recorder


def _fault(reason: str = "INSUFFICIENT: halt history unreadable: RuntimeError: timeout") -> Any:
    """R as the gate returns a read fault or a refusal: an INSUFFICIENT with NO comparison."""

    def fn(**kw: Any) -> lc.LiveConfirmation:
        return lc.LiveConfirmation(
            domain=kw["domain"],
            challenger_id=kw["challenger_id"],
            challenger_version=kw["challenger_version"],
            incumbent_id=PARENT,
            incumbent_version=2,
            metric_kind=MK,
            verdict=lc.INSUFFICIENT,
            stage="insufficient",
            passed=False,
            pre_registered=True,
            n_matched=0,
            n_dropped_universe_mismatch=0,
            mismatch_frac=0.0,
            mean_delta=None,
            delta_ci_low=None,
            delta_ci_high=None,
            low_sample=True,
            min_n=60,
            superiority_n=60,
            reason=reason,
            paired={},
        )

    return fn


def _raises(**kw: Any) -> Any:
    raise RuntimeError("weather live read exploded")


@pytest.mark.parametrize(
    "fn",
    [_fault(), _raises, lambda **kw: None],
    ids=["no-comparison", "gate-raised", "no-verdict"],
)
def test_b_a_read_fault_past_28_days_holds_look1_unreadable_and_pages(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    pages: _Pages,
    caplog: pytest.LogCaptureFixture,
    fn: Any,
) -> None:
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    with caplog.at_level(logging.WARNING):
        result = _run(registry, tmp_path, db, fn, now=FLIP + timedelta(days=29))
    assert _status(registry, THETA) == "shadow_production"  # never retired on a fault
    assert _transitions(registry, THETA) == []
    s = result["shadow"]
    assert (s["decision"], s["code"]) == ("hold", "look1_unreadable"), s
    ((event, _msg, details, severity),) = pages.sent
    assert (event, severity) == ("single_look_stuck", "critical")
    assert (details["domain"], details["model"], details["cause"]) == (
        "weather",
        THETA,
        "look1_unreadable",
    )
    assert any(
        r.levelno == logging.ERROR and "look1_unreadable" in r.getMessage() for r in caplog.records
    )


def test_b_a_clean_not_reached_past_28_days_still_escapes(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """The escape as designed: R carries a comparison, look-1 not reached (too few events)."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    result = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=29))
    assert _status(registry, THETA) == "deprecated"
    assert result["shadow"]["code"] == "look1_never_arrived"
    assert pages.sent == []


@pytest.mark.parametrize(
    "reason",
    [
        "INSUFFICIENT: weather pre-registration frozen with metric_kind='brier' != "
        "'weather_event_brier_look1' -- unconfirmable via the weather live read",
        "INSUFFICIENT: a single-look weather trial must be frozen with superiority_n == min_n",
    ],
    ids=["frozen-metric", "superiority-n"],
)
def test_b_a_config_mismatch_holds_and_pages_on_the_first_run(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages, reason: str
) -> None:
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    result = _run(registry, tmp_path, db, _fault(reason), now=FLIP + timedelta(days=2))
    assert _status(registry, THETA) == "shadow_production"
    assert result["shadow"]["code"] == "look1_unreadable", result
    assert pages.events() == ["single_look_stuck"]


def test_b_look1_reached_but_undecided_is_unreadable_not_pre_look1(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """An INSUFFICIENT at look-1 with a FINITE bound is no decision (S2''s
    ``test_a_look1_insufficient_with_a_finite_bound_is_not_a_decision``), so nothing is
    recorded; it is not a clean "not reached" either, so it holds and pages, and never
    escapes."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    result = _run(
        registry,
        tmp_path,
        db,
        _R(lc.INSUFFICIENT, look1=True, ci_low=0.01),
        now=FLIP + timedelta(days=30),
    )
    assert _status(registry, THETA) == "shadow_production"
    assert db.store == {}
    assert result["shadow"]["code"] == "look1_unreadable", result
    assert pages.events() == ["single_look_stuck"]


def test_b_control_day_0_is_a_clean_not_reached_and_never_pages(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """The first canary after a flip (02:00, the round at 02:42 the day before): no daily
    look exists yet, and the gate says so as a STRING (no comparison). That is a clean
    "not reached", measured by the canary from the flip, never a page."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    result = _run(
        registry,
        tmp_path,
        db,
        _fault(
            "INSUFFICIENT: look-1 not reached: the first daily look is at "
            f"{(FLIP + timedelta(days=1)).isoformat()}, after as_of "
            f"{(FLIP + timedelta(hours=23, minutes=18)).isoformat()}"
        ),
        now=FLIP + timedelta(hours=23, minutes=18),
    )
    assert result["shadow"]["code"] == "pre_look1", result
    assert pages.sent == []


def test_b_control_a_transient_fault_clears_and_recovers_once(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    first = _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=5))
    second = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=6))
    third = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=7))
    assert [first["shadow"]["code"], second["shadow"]["code"], third["shadow"]["code"]] == [
        "look1_unreadable",
        "pre_look1",
        "pre_look1",
    ]
    assert pages.events() == ["single_look_stuck", "single_look_unstuck"]
    assert pages.sent[1][3] == "info"


def test_b_a_new_cause_pages_again_under_one_stable_signature(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """One incident per θ: the cause and the fault's text (volatile) travel in the
    details, never in the signed message. A new cause is new evidence: it pages again."""
    from sibyl.monitoring.incident_ingress import _extract_entity
    from sibyl.monitoring.incident_signature import compute_signature

    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    _run(
        registry,
        tmp_path,
        db,
        _fault("INSUFFICIENT: cohort unreadable: t1"),
        now=FLIP + timedelta(days=3),
    )
    db.fail_prereg_read = True  # a new cause: the pre-registration cannot be read
    _run(registry, tmp_path, db, _raises, now=FLIP + timedelta(days=4))
    assert pages.events() == ["single_look_stuck", "single_look_stuck"]
    assert [d["cause"] for _e, _m, d, _s in pages.sent] == [
        "look1_unreadable",
        "preregistration_unreadable",
    ]
    sigs = {
        compute_signature(e, d.get("domain"), _extract_entity(d), m)[0] for e, m, d, _ in pages.sent
    }
    assert len(sigs) == 1


def test_b_recovery_when_the_operator_retires_the_theta(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    registry.deprecate(THETA)  # the operator's manual retire
    result = _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=4))
    assert result["shadow"]["decision"] == "no_shadow"
    assert pages.events() == ["single_look_stuck", "single_look_unstuck"]


def test_b_a_failed_recovery_is_retried_until_delivered(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """Recovery-paired faults are TTL-excluded: a lost recovery would orphan the incident."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    pages.deliver = False
    _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=4))
    pages.deliver = True
    _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=5))
    _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=6))
    assert pages.events() == ["single_look_stuck", "single_look_unstuck", "single_look_unstuck"]


def test_b_a_dry_run_neither_pages_nor_keeps_state(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    result = _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3), dry_run=True)
    assert result["shadow"]["code"] == "look1_unreadable", result
    assert result["shadow"]["page"] == "would_page"
    assert pages.sent == []
    assert pages.store.rows == {}


def test_b_the_events_are_registered_severed_and_paired() -> None:
    import sibyl.autopilot.single_look_canary as slc_mod
    from sibyl.monitoring import incident_policy, webhooks

    assert (slc_mod.EVENT_STUCK, slc_mod.EVENT_UNSTUCK) == (
        "single_look_stuck",
        "single_look_unstuck",
    )
    assert {"single_look_stuck", "single_look_unstuck"} <= webhooks.ALL_EVENT_TYPES
    assert webhooks.DEFAULT_SEVERITY["single_look_stuck"] == webhooks.SEVERITY_CRITICAL
    assert webhooks.DEFAULT_SEVERITY["single_look_unstuck"] == webhooks.SEVERITY_INFO
    assert "single_look_stuck" in incident_policy.INCIDENT_EVENT_TYPES
    assert incident_policy.RECOVERY_PAIRS["single_look_stuck"] == "single_look_unstuck"
    assert slc_mod.STUCK_CODES == {
        "look1_unreadable",
        "preregistration_unreadable",
        "look1_record_absent",
        "look1_record_unreadable",
        "look1_outcome_unknown",
    }
    assert slc_mod.PAPER_STUCK_CODES == {"look1_record_unreadable", "look1_outcome_unknown"}
    assert (slc_mod.EVENT_PAPER_STUCK, slc_mod.EVENT_PAPER_UNSTUCK) == (
        "single_look_paper_stuck",
        "single_look_paper_unstuck",
    )
    assert {"single_look_paper_stuck", "single_look_paper_unstuck"} <= webhooks.ALL_EVENT_TYPES
    assert webhooks.DEFAULT_SEVERITY["single_look_paper_stuck"] == webhooks.SEVERITY_CRITICAL
    assert webhooks.DEFAULT_SEVERITY["single_look_paper_unstuck"] == webhooks.SEVERITY_INFO
    assert "single_look_paper_stuck" in incident_policy.INCIDENT_EVENT_TYPES
    assert incident_policy.RECOVERY_PAIRS["single_look_paper_stuck"] == "single_look_paper_unstuck"


def test_every_single_look_domain_is_live_gated() -> None:
    """The dispatch is ``SINGLE_LOOK_DOMAINS ∩ LIVE_GATE_DOMAINS``: a single-look domain
    outside the live gate would fall through to the generic canary silently."""
    from sibyl.autopilot.live_confirmation import LIVE_GATE_DOMAINS, SINGLE_LOOK_DOMAINS

    assert SINGLE_LOOK_DOMAINS
    assert SINGLE_LOOK_DOMAINS <= LIVE_GATE_DOMAINS


def test_a_fail_before_look1_never_revokes_or_records(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """Ported from S2' (``test_a_fail_before_look1_never_revokes_or_archives``): a FAIL
    verdict before look-1 is no decision; a clean "not reached"."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    result = _run(
        registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=False), now=FLIP + timedelta(days=5)
    )
    assert _status(registry, THETA) == "shadow_production"
    assert db.store == {} and pages.sent == []
    assert result["shadow"]["code"] == "pre_look1", result


# ═══ #2427's lessons, applied to the stuck page: THE INCIDENT STORE IS THE TRUTH ════
#
# Every run reads the domain's latest ``single_look_stuck`` incident (``_Pages.store``, the
# modelled store behind the REAL ingress); nothing local is remembered.


def test_r2_a_standing_stuck_hold_is_not_re_sent_daily(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """Cadence: the page goes out on ENTRY; a day repeating the same stuck state (same θ,
    same cause) sends nothing. It is still reported, and still held."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    results = [
        _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=d)) for d in (3, 4, 5)
    ]
    assert pages.events() == ["single_look_stuck"]
    assert [r["shadow"]["page"] for r in results] == ["sent", "standing", "standing"]
    assert results[0]["shadow"]["page_why"] == "entry"
    assert all(r["shadow"]["code"] == "look1_unreadable" for r in results)
    (row,) = pages.store.open_rows()
    assert row["payload"]["details"]["cause"] == "look1_unreadable"


def test_r2_an_undelivered_page_is_retried_until_it_is_in_the_store(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    pages: _Pages,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Nothing reached the store, so the next run still sees no incident: it pages again."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    pages.deliver = False
    with caplog.at_level(logging.WARNING):
        r1 = _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    assert r1["shadow"]["page"] == "send_failed"
    assert any("not in the incident store" in r.getMessage() for r in caplog.records)
    pages.deliver = True
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=4))
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=5))
    assert pages.events() == ["single_look_stuck", "single_look_stuck"]


def test_r3_a_page_the_ingress_refused_is_warned_and_re_paged(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    pages: _Pages,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Slack took it, the store did not (the ingress raised): the next run pages again."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    pages.store.fail_record = True
    with caplog.at_level(logging.WARNING):
        r1 = _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    assert r1["shadow"]["page"] == "sent"  # Slack took it
    assert any("not in the incident store" in r.getMessage() for r in caplog.records)
    pages.store.fail_record = False
    r2 = _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=4))
    assert (r2["shadow"]["page"], r2["shadow"]["page_why"]) == ("sent", "entry")
    assert len(pages.store.open_rows()) == 1


def test_r3_a_page_slack_refused_but_the_store_took_is_warned_not_re_sent(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    pages: _Pages,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    pages.slack = False
    with caplog.at_level(logging.WARNING):
        _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    assert [r.getMessage() for r in caplog.records if "Slack did not take it" in r.getMessage()]
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=4))
    assert pages.events() == ["single_look_stuck"]  # the store is the truth: not re-sent


def test_r3_an_incident_the_operator_closed_gets_no_recovery(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """A recovery is for an ACTIVE incident only: after the operator's close, the clear
    sends nothing (there is nothing left to close)."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    (incident,) = pages.store.active_incidents("single_look_stuck", "weather")
    pages.store.operator_close(incident)
    r = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=4))
    assert pages.events() == ["single_look_stuck"]
    assert "recovery" not in r["shadow"]


def test_r3_the_operator_s_close_stands_until_the_evidence_changes(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    (incident,) = pages.store.active_incidents("single_look_stuck", "weather")
    pages.store.operator_close(incident)
    r = _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=4))
    assert r["shadow"]["page"] == "operator_closed"
    assert pages.events() == ["single_look_stuck"]
    db.fail_prereg_read = True  # new evidence: another cause
    r = _run(registry, tmp_path, db, _raises, now=FLIP + timedelta(days=5))
    assert (r["shadow"]["page"], r["shadow"]["page_why"]) == ("sent", "new_evidence")
    assert pages.events() == ["single_look_stuck", "single_look_stuck"]
    (row,) = pages.store.open_rows()  # a new incident; the operator's close stands
    assert row["payload"]["details"]["cause"] == "preregistration_unreadable"


@pytest.mark.parametrize("swept", [False, True], ids=["close-scheduled", "swept-closed"])
def test_r3_the_same_hold_returning_after_a_recovery_pages_again(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages, swept: bool
) -> None:
    """Same θ, same cause, a NEW episode: after the recovery the close was scheduled (the
    re-fire cancels it) or the sweep closed it (``auto_resolved``: a new incident)."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=4))
    (incident,) = pages.store.active_incidents("single_look_stuck", "weather")
    assert pages.store.rows[incident]["closing"] is True
    if swept:
        pages.store.sweep_close(incident)
    r = _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=5))
    assert (r["shadow"]["page"], r["shadow"]["page_why"]) == ("sent", "returned")
    assert pages.events() == ["single_look_stuck", "single_look_unstuck", "single_look_stuck"]
    (row,) = pages.store.open_rows()
    assert row["closing"] is False  # the re-fire cancelled the scheduled close
    assert (row is pages.store.rows[incident]) is (not swept)


def test_r3_an_unreadable_store_pages_anyway_every_run(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    pages: _Pages,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FAIL-OPEN: with no truth, a stuck hold is paged rather than kept silent."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    pages.store.fail_read = True
    with caplog.at_level(logging.WARNING):
        results = [
            _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=d)) for d in (3, 4)
        ]
    assert [r["shadow"]["page_why"] for r in results] == ["truth_unreadable"] * 2
    assert pages.events() == ["single_look_stuck", "single_look_stuck"]
    assert any("could not be read" in r.getMessage() for r in caplog.records)


def test_r3_an_unreadable_store_refuses_the_recovery(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    pages: _Pages,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """FAIL-CLOSED: a recovery never goes out on an unknown truth; it goes once readable."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    pages.store.fail_read = True
    with caplog.at_level(logging.WARNING):
        r = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=4))
    assert r["shadow"]["recovery"] == "truth_unreadable"
    assert pages.events() == ["single_look_stuck"]
    assert any("REFUSED" in r.getMessage() for r in caplog.records)
    pages.store.fail_read = False
    r = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=5))
    assert r["shadow"]["recovery"] == "scheduled"
    assert pages.events() == ["single_look_stuck", "single_look_unstuck"]


def test_r2_the_recovery_is_re_sent_until_the_store_shows_the_close_scheduled(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    pages: _Pages,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A delivered recovery is not the incident's close: pending, re-sent, WARNED, until the
    store shows the close scheduled; then nothing more."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    pages.store.ignore_close = True
    with caplog.at_level(logging.WARNING):
        r1 = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=4))
    assert r1["shadow"]["recovery"] == "pending"
    assert any("has not scheduled" in r.getMessage() for r in caplog.records)
    _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=5))
    pages.store.ignore_close = False
    r3 = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=6))
    assert r3["shadow"]["recovery"] == "scheduled"
    r4 = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=7))
    assert "recovery" not in r4["shadow"]
    assert pages.events() == [
        "single_look_stuck",
        "single_look_unstuck",
        "single_look_unstuck",
        "single_look_unstuck",
    ]


def test_r2_a_recovery_goes_out_for_an_open_incident_and_never_for_none(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """Nothing local: a clear with no incident sends nothing; an open stuck incident this
    process never paged (a previous one did) gets its recovery."""
    from sibyl.monitoring import incident_delivery

    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=3))
    assert pages.sent == []
    incident_delivery.deliver(
        "single_look_stuck",
        f"weather shadow {THETA}: stuck",
        {"domain": "weather", "model": THETA, "model_version": 1, "cause": "look1_unreadable"},
        "critical",
    )
    r = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=4))
    assert pages.events() == ["single_look_unstuck"]
    assert r["shadow"]["recovery"] == "scheduled"


def test_r3_with_incidents_disabled_a_stuck_hold_pages_slack_every_run_and_nothing_recovers(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    pages: _Pages,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A known state, not a fault: no store remembers a page (Slack only, fail-open), and
    no incident exists to recover, so a clear sends nothing and warns nothing."""
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "0")
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    results = [_run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=d)) for d in (3, 4)]
    assert [r["shadow"]["page_why"] for r in results] == ["incidents_disabled"] * 2
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        r = _run(registry, tmp_path, db, _pre_look1(), now=FLIP + timedelta(days=5))
    assert pages.events() == ["single_look_stuck", "single_look_stuck"]
    assert "recovery" not in r["shadow"]
    assert not [x for x in caplog.records if "single-look canary" in x.getMessage()]
    assert pages.store.rows == {}


def test_r3_a_lane_error_neither_pages_nor_recovers(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    import sibyl.autopilot.single_look_canary as slc_mod

    pages.store.fail_read = True  # would page (fail-open) if a lane_error were read as stuck
    for tier in (slc_mod.LANE_S, slc_mod.LANE_P):
        lane = {"decision": "lane_error", "code": "lane_error"}
        slc_mod._page("weather", lane, tier=tier, now=FLIP, dry_run=False)
        assert pages.sent == [] and "page" not in lane and "recovery" not in lane


_EV = ("weather_blend_x", 3, "look1_unreadable")


def _inc(details: Any = None, **kw: Any) -> dict[str, Any]:
    d = {"model": _EV[0], "model_version": _EV[1], "cause": _EV[2]} if details is None else details
    return {"active": True, "closing": False, "close_reason": None, "payload": {"details": d},
            **kw}  # fmt: skip


@pytest.mark.parametrize(
    ("truth", "latest", "why"),
    [
        ("unreadable", None, "truth_unreadable"),
        ("disabled", None, "incidents_disabled"),
        ("ok", None, "entry"),
        ("ok", _inc({"cause": "look1_unreadable"}), "watermark_unreadable"),
        ("ok", _inc("not an object"), "watermark_unreadable"),
        ("ok", _inc({**_inc()["payload"]["details"], "model": "weather_blend_y"}), "new_evidence"),
        ("ok", _inc({**_inc()["payload"]["details"], "model_version": 4}), "new_evidence"),
        (
            "ok",
            _inc({**_inc()["payload"]["details"], "cause": "look1_record_absent"}),
            "new_evidence",
        ),  # fmt: skip
        ("ok", _inc(), None),  # standing
        ("ok", _inc(closing=True), "returned"),
        ("ok", _inc(active=False, close_reason="auto_resolved"), "returned"),
        ("ok", _inc(active=False, close_reason="ttl_expired"), "returned"),
        ("ok", _inc(active=False, close_reason=None), "returned"),
        ("ok", _inc(active=False, close_reason="operator_resolved"), None),
    ],
    ids=[
        "unreadable",
        "disabled",
        "entry",
        "watermark-no-model",
        "watermark-not-an-object",
        "new-theta",
        "new-version",
        "new-cause",
        "standing",
        "closing",
        "auto-resolved",
        "ttl-expired",
        "closed-no-reason",
        "operator-closed",
    ],
)
def test_r3_the_page_reason_table(truth: str, latest: Any, why: str | None) -> None:
    import sibyl.autopilot.single_look_canary as slc_mod

    assert slc_mod._page_reason(_EV, truth, latest) == why


def test_r3_a_missing_version_on_both_sides_is_the_same_evidence() -> None:
    import sibyl.autopilot.single_look_canary as slc_mod

    stored = _inc({"model": _EV[0], "model_version": None, "cause": _EV[2]})
    assert slc_mod._page_reason((_EV[0], None, _EV[2]), "ok", stored) is None


# ═══ The S3a-2a panel's round-1 fold (tau, 2026-09-30) ═══════════════════════════


def test_f1_an_unreadable_record_in_lane_s_pages_with_no_incident(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """OpenAI (HIGH): look1_record_unreadable was not a stuck code, so a read fault was
    read as a CLEAR: no page with no incident."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    db.fail_store_read = True
    r = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True))
    assert (r["shadow"]["code"], r["shadow"]["page_why"]) == ("look1_record_unreadable", "entry")
    assert pages.events() == ["single_look_stuck"]


def test_f1_an_unreadable_record_in_lane_s_is_never_a_recovery(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """... and with an open stuck incident, the read fault was a RECOVERY (it closed it)."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    _run(registry, tmp_path, db, _fault(), now=FLIP + timedelta(days=3))
    db.fail_store_read = True
    r = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True), now=LOOK1_AT)
    assert (r["shadow"]["code"], r["shadow"]["page_why"]) == (
        "look1_record_unreadable",
        "new_evidence",
    )
    assert "single_look_unstuck" not in pages.events()
    (row,) = pages.store.open_rows()
    assert row["closing"] is False


def test_f1_an_unreadable_record_in_lane_p_pages_its_own_event_and_recovers_it(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """GLM: the paper_active θ's unreadable record was a SILENT forever-hold. It pages its
    own event, stands on a repeat, and recovers (its own event) once the read succeeds."""
    _world(registry, tmp_path, shadow=None, paper_active=THETA)
    db = _Db(LOOK1_AT)
    db.fail_store_read = True
    r1 = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True))
    r2 = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True))
    assert [r["paper_active"]["page"] for r in (r1, r2)] == ["sent", "standing"]
    db.fail_store_read = False  # readable again: ABSENT, no_look1_record (not stuck)
    r3 = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True))
    assert r3["paper_active"]["code"] == "no_look1_record"
    assert r3["paper_active"]["recovery"] == "scheduled"
    assert pages.events() == ["single_look_paper_stuck", "single_look_paper_unstuck"]


def test_f1_both_lanes_stuck_page_once_each_and_never_touch_each_other(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, pages: _Pages
) -> None:
    """One pair PER LANE: a shared event would read one latest incident per domain for
    both lanes and ping-pong "new evidence" every run, and one lane's recovery would
    schedule the close of the other's incident."""
    _world(registry, tmp_path, shadow=THETA, paper_active=THETA2)
    db = _Db(LOOK1_AT)
    _prereg(db)
    db.fail_store_read = True
    for _ in range(3):
        _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True))
    assert sorted(pages.events()) == ["single_look_paper_stuck", "single_look_stuck"]
    registry.deprecate(THETA)  # the operator retires the shadow θ: Lane S clears
    _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True))
    assert pages.events()[-1] == "single_look_unstuck"
    paper = [r for r in pages.store.rows.values() if r["type"] == "single_look_paper_stuck"]
    (p,) = paper
    assert (p["state"], p["closing"]) == ("open", False)  # Lane S's clear left it alone


def _unknown_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    """``read_first`` answering a record whose outcome is none of the three (Look1Record
    refuses one today; the guard must not read it as a PASS)."""
    import dataclasses

    real = L.read_first

    def read_first(store: Any, key: str) -> Any:
        f = real(store, key)
        if isinstance(f, L.Look1Record):
            f = dataclasses.replace(f)
            object.__setattr__(f, "outcome", "MAYBE")
        return f

    monkeypatch.setattr(L, "read_first", read_first)


@pytest.mark.parametrize("tier", ["shadow", "paper_active"])
def test_f3_an_unknown_first_outcome_holds_and_pages_never_a_pass(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    pages: _Pages,
    monkeypatch: pytest.MonkeyPatch,
    tier: str,
) -> None:
    """GLM: anything not FAIL/INSUFFICIENT was routed as a PASS (Edge A / graduation)."""
    if tier == "shadow":
        _world(registry, tmp_path)
    else:
        _world(registry, tmp_path, shadow=None, paper_active=THETA)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "PASS")
    _unknown_outcome(monkeypatch)
    r = _run(registry, tmp_path, db, _R(lc.PASS_SUPERIORITY, look1=True))
    lane = r[tier]
    assert (lane["decision"], lane["code"]) == ("hold", "look1_outcome_unknown"), lane
    assert _transitions(registry, THETA) == []
    assert "readiness" not in lane  # never graduation's PASS path
    assert pages.events() == [
        "single_look_stuck" if tier == "shadow" else "single_look_paper_stuck"
    ]


def test_f2_a_later_window_with_the_same_outcome_and_events_is_drift(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    """OpenAI (MEDIUM): drift returned early on the same outcome and event set, blind to
    look-1 SLIDING to a later look with the same events."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT + timedelta(days=1))
    _prereg(db)
    _seed(db, "PASS", sha=SHA_A)
    later = [FLIP.isoformat(), (LOOK1_AT + timedelta(days=1)).isoformat()]
    r = _run(
        registry,
        tmp_path,
        db,
        _R(lc.PASS_SUPERIORITY, look1=True, sha=SHA_A, window=later),
        now=LOOK1_AT + timedelta(days=1),
    )
    drift = r["shadow"]["look1_drift"]
    assert drift["first"]["window"] == [FLIP.isoformat(), LOOK1_AT.isoformat()]
    assert drift["recompute"]["window"] == later
    assert drift["first"]["outcome"] == drift["recompute"]["outcome"] == "PASS"


def test_f2_control_the_same_window_in_another_offset_is_no_drift(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    from datetime import timezone

    eastern = timezone(timedelta(hours=-4))
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT + timedelta(days=1))
    _prereg(db)
    _seed(db, "PASS", sha=SHA_A)
    same = [FLIP.astimezone(eastern).isoformat(), LOOK1_AT.astimezone(eastern).isoformat()]
    r = _run(
        registry,
        tmp_path,
        db,
        _R(lc.PASS_SUPERIORITY, look1=True, sha=SHA_A, window=same),
        now=LOOK1_AT + timedelta(days=1),
    )
    assert "look1_drift" not in r["shadow"], r["shadow"]


# ═══ The soak clock: §3.3's DELIBERATE choice, now explicit (tau, 2026-09-30) ══════


@pytest.mark.parametrize(
    ("registered_before_flip", "at", "held"),
    [
        (timedelta(weeks=3), timedelta(0), False),  # the PIN: met AT the flip
        (timedelta(weeks=1), timedelta(weeks=2) - timedelta(seconds=1), True),  # control
        (timedelta(weeks=1), timedelta(weeks=2), False),  # 3 weeks after registration
    ],
    ids=["3wk-before-flip-meets-at-flip", "1wk-before-holds", "1wk-before-met-at-3wk"],
)
def test_the_soak_counts_from_the_family_registration_not_the_flip(
    registry: ModelRegistry,
    tmp_path: Path,
    state_path: Path,
    serves: None,
    registered_before_flip: timedelta,
    at: timedelta,
    held: bool,
) -> None:
    """The rehearsal flagged it; it is §3.3's choice (look-1 is the evidence, a post-flip
    dwell adds calendar time and none). A θ registered 3 weeks before its flip reads 3
    weeks old AT the flip; one registered 1 week before holds until 3 weeks after its
    registration."""
    now = FLIP + at
    _world(registry, tmp_path, shadow_registered_at=FLIP - registered_before_flip)
    _write_state(state_path, [_round(now - timedelta(days=1))])
    db = _Db(now)
    _prereg(db)
    _seed(db, "PASS", decided_at=now)
    result = _run(registry, tmp_path, db, _pre_look1(), now=now)
    s = result["shadow"]
    if held:
        assert (s["decision"], s["code"]) == ("hold", "soak_floor"), s
    else:
        assert s["code"] != "soak_floor", s


def test_an_unreadable_registration_holds_the_soak_floor(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, serves: None
) -> None:
    """Fail-closed: neither registered_at nor trained_at parses → HOLD."""
    _world(registry, tmp_path)
    theta = registry.get(THETA)
    theta.registered_at = "not a time"  # type: ignore[union-attr]
    theta.trained_at = ""  # type: ignore[union-attr]
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "PASS")
    s = _run(registry, tmp_path, db, _pre_look1())["shadow"]
    assert (s["decision"], s["code"]) == ("hold", "soak_floor"), s
    assert "unreadable" in s["reason"]


# ═══ Ported from S2''s test_weather_look1_canary.py (retired with S2''s block) ═══════


@pytest.mark.parametrize("verdict", [lc.INSUFFICIENT, lc.INSUFFICIENT_DATA_QUALITY_HALT])
def test_before_look1_nothing_is_recorded_even_a_halt(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, verdict: str
) -> None:
    """``test_no_decision_no_record``: a verdict before look-1, a halt included, is no
    decision: nothing recorded, a clean ``pre_look1``."""
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    result = _run(registry, tmp_path, db, _R(verdict, look1=False), now=FLIP + timedelta(days=5))
    assert db.store == {} and db.attempts == []
    assert result["shadow"]["code"] == "pre_look1", result


def test_dropping_the_halt_later_cannot_become_a_second_look(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    """A halted look-1 is recorded as the FINAL INSUFFICIENT; the halt evidence then
    disappears and the recompute reads PASS: the first record stands, drift reported."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _run(registry, tmp_path, db, _R(lc.INSUFFICIENT_DATA_QUALITY_HALT, look1=True))
    r2 = _run(
        registry,
        tmp_path,
        db,
        _R(lc.PASS_SUPERIORITY, look1=True),
        now=LOOK1_AT + timedelta(hours=1),
    )
    row = db.store[_key()]
    assert (row["outcome"], row["reason_code"]) == ("INSUFFICIENT", "halted_in_look1_window")
    assert r2["shadow"]["look1_drift"]["recompute"]["outcome"] == "PASS"
    assert r2["shadow"]["code"] == "look1_final_insufficient"


def test_the_canary_clock_is_the_live_reads_clock(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    _world(registry, tmp_path)
    db = _Db(FLIP)
    _prereg(db)
    fn = _pre_look1()
    now = FLIP + timedelta(days=9, hours=3)
    _run(registry, tmp_path, db, fn, now=now)
    assert fn.asked_at == now


def test_the_first_look1_fail_revokes_and_a_later_pass_changes_nothing(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    first = _run(registry, tmp_path, db, _R(lc.FAIL_SUPERIORITY, look1=True))
    later = _run(
        registry,
        tmp_path,
        db,
        _R(lc.PASS_SUPERIORITY, look1=True),
        now=LOOK1_AT + timedelta(days=1),
    )
    assert first["shadow"]["decision"] == "revoked"
    assert later["shadow"]["decision"] == "no_shadow"  # a deprecated θ is not a source
    assert db.store[_key()]["outcome"] == "FAIL" and db.attempts == ["FAIL"]
    assert _status(registry, THETA) == "deprecated"


def test_the_store_is_the_registrys_resolved_db(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no explicit ``db``, the lanes use the registry's own database (PG in
    production), resolved once, as S2''s archive write did."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    asked: list[Any] = []

    def resolve(reg: Any, explicit: Any) -> Any:
        asked.append((reg, explicit))
        return db

    monkeypatch.setattr(rl, "_resolve_registry_db", resolve)
    canary_check(
        "weather",
        _cfg(tmp_path),
        registry,
        now=LOOK1_AT,
        live_confirmation_fn=_R(lc.FAIL_SUPERIORITY, look1=True),
    )
    assert asked and asked[0] == (registry, None)
    assert db.store[_key()]["outcome"] == "FAIL"


def test_a_recompute_that_cannot_be_recorded_never_stops_the_lane(
    registry: ModelRegistry, tmp_path: Path, state_path: Path
) -> None:
    """``test_any_fault_in_the_archive_step_is_failed``: a malformed look-1 (a window bound
    with no zone) cannot be built into a record. Nothing is written, the lane continues
    and holds (``look1_record_absent``), and a FAIL never revokes without its record."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    bad = _R(lc.FAIL_SUPERIORITY, look1=True)
    real = bad.__call__

    def naive_window(**kw: Any) -> lc.LiveConfirmation:
        out = real(**kw)
        out.paired["verdict_inputs"]["window"] = ["2026-10-19T06:42:00", "2026-11-02T06:00:00"]
        return out

    result = _run(registry, tmp_path, db, naive_window)
    assert db.store == {}
    assert result["shadow"]["code"] == "look1_record_absent", result
    assert _status(registry, THETA) == "shadow_production"


def test_a_revoke_whose_transition_failed_is_retried_next_run(
    registry: ModelRegistry, tmp_path: Path, state_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``test_a_revoke_that_fails_after_its_record_commits_is_never_retried`` is REVERSED
    by design: the lanes act on F on every run, so a FAIL whose transition raised is
    revoked on the next run (idempotent: a deprecated θ is no source)."""
    _world(registry, tmp_path)
    db = _Db(LOOK1_AT)
    _prereg(db)
    _seed(db, "FAIL")
    real = registry.transition

    def down(*a: Any, **kw: Any) -> bool:
        raise ConnectionError("registry: connection reset")

    monkeypatch.setattr(registry, "transition", down)
    first = _run(registry, tmp_path, db, _pre_look1())
    assert first["shadow"]["decision"] == "lane_error"
    monkeypatch.setattr(registry, "transition", real)
    second = _run(registry, tmp_path, db, _pre_look1(), now=LOOK1_AT + timedelta(days=1))
    assert second["shadow"]["decision"] == "revoked"
    assert _status(registry, THETA) == "deprecated"
