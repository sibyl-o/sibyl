"""RSI page (PR-1): ``GET /api/portal/rsi/weather`` reads the gate's own judgement.

Every crit, bound and pass on the page is ``weather_paired_gate.paired_streak``'s ``judged``,
never a statistic the route computes. The pins run on round 1's real matrices
(``tests/fixtures/weather_g2``): the pre-fix matrix gmk persisted (crit 699.28), the G2a matrix
(crit 1.997284) and the same matrix under #2498's identity-baseline rule (crit 1.949333, 9 of 12
pass, 11 θ in the max). Each pin is checked three ways: the route's value, the gate's own
``paired_streak``, and the re-score runbook's independent ``matrix_crit``.
"""

from __future__ import annotations

import asyncio
import copy
import dataclasses
import hashlib
import importlib.util
import json
import math
import os
import re
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sibyl.doctor.probes.units import CommandResult
from sibyl.monitoring import portal_routes_rsi as rsi
from sibyl.research import tournament as T
from sibyl.research import weather_paired_gate as pg
from sibyl.research import weather_predictor as wp

REPO = Path(__file__).resolve().parents[3]
FIX = REPO / "tests" / "fixtures" / "weather_g2"
ROUND1_AT = "2026-10-05T06:44:27.793532+00:00"
ROUND2_AT = "2026-10-12T06:49:40+00:00"
REGISTERED = "2026-09-28T06:51:13.433403+00:00"
BASE = "weather_v2_baseline"
PRE_FIX = json.loads((FIX / "round1_persisted_matrix_20261005.json").read_text())["matrix"]
G2A = json.loads((FIX / "round1_g2a_matrix_20261005.json").read_text())["matrix"]
IDENTITY = wp.predictor_digest(wp.canonical_predictor(1.0, 0.0))
#: The pins, from tests/fixtures/weather_g2/PROVENANCE.md and #2498's own test.
PRE_FIX_CRIT = 699.2811873443421
G2A_CRIT = 1.997284281371891
IDENTITY_RULE_CRIT = 1.949333
IDENTITY_RULE_PASS = [
    "1cdc8ba5c14a",
    "1e314a4d55f0",
    "459dd56fdedc",
    "506eda588ff6",
    "58e1b99e8a07",
    "74a3c473293a",
    "9027e61fbd8b",
    "9890e3719f61",
    "e25364df4aa4",
]


def _load_script(name: str, alias: str | None = None) -> Any:
    alias = alias or name
    spec = importlib.util.spec_from_file_location(alias, REPO / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[alias] = module
    spec.loader.exec_module(module)
    return module


RESCORE = _load_script("weather_rescore_round")
PROBE = _load_script("check_v111_weather")
R3 = _load_script("check_r3", "_test_rsi_check_r3")
#: Each weather book's checkpoint, as its repo config names it (configs/paper_weather*.toml).
CHECKPOINTS = {
    "paper-weather": "data/paper_state_weather_v2.json",
    "paper-weather-ensemble": "data/paper_weather_ensemble_state.json",
}


def _book_cfg(checkpoint: str, **risk: Any) -> Any:
    """A real ``SibylConfig`` with a weather book's [risk] and checkpoint (the repo configs:
    bankroll 100_000, daily 0.10, drawdown 0.15, errors 10)."""
    from sibyl.config.schema import SibylConfig

    cfg = SibylConfig()
    cfg.risk.bankroll_cents = 100_000
    cfg.risk.max_daily_loss_pct = 0.10
    cfg.risk.max_drawdown_pct = 0.15
    cfg.risk.max_consecutive_errors = 10
    for key, value in risk.items():
        setattr(cfg.risk, key, value)
    cfg.trader.checkpoint_path = checkpoint
    return cfg


def _identity_rule(matrix: dict[str, Any]) -> dict[str, Any]:
    """#2498's rule on round 1: b_base := the identity θ's row; every θ row and cell unchanged."""
    out = copy.deepcopy(matrix)
    row = out["b_ch"][IDENTITY]
    out["events"] = [[k, row[i], n] for i, (k, _b, n) in enumerate(out["events"])]
    assert RESCORE._rule_problem(out, IDENTITY) is None  # the runbook's own rule check
    return out


IDENTITY_RULE = _identity_rule(G2A)
IDENTITY_RULE_PASS_DIGESTS = sorted(
    d for d in IDENTITY_RULE["b_ch"] if d[:12] in IDENTITY_RULE_PASS
)


def _family() -> dict[str, dict[str, Any]]:
    return {
        wp.predictor_digest(wp.canonical_predictor(a, b)): wp.canonical_predictor(a, b)
        for a, b in wp.FAMILY_THETAS_V1
    }


def _name(digest: str) -> str:
    return f"weather_blend_{digest[:12]}"


def _state(
    rounds: dict[str, dict[str, Any]],
    *,
    matrices: bool = True,
    copies: int = 1,
    baseline_notes: str | None = None,
) -> dict[str, Any]:
    """gmk's state shape: 12 θ + the baseline, ``copies`` records per θ per round (a re-run
    APPENDS), the matrices, and optionally the baseline record's notes."""
    family = _family()
    digests = sorted(next(iter(rounds.values()))["b_ch"])
    challengers: dict[str, Any] = {BASE: {"name": BASE, "parent_model_id": "weather_v2"}}
    for d in digests:
        challengers[_name(d)] = {
            "name": _name(d),
            "parent_model_id": "weather_v2",
            "predictor": family.get(d),
            "predictor_digest": d,
            "registered_at": REGISTERED,
        }
    records = []
    for _ in range(copies):
        for at, m in rounds.items():
            for d in digests:
                if d not in m["b_ch"]:
                    continue
                paired = [
                    [k, b, bc, n] for (k, b, n), bc in zip(m["events"], m["b_ch"][d], strict=True)
                ]
                # The writer's own record (weather_fitness.score_round_for_weather_challenger):
                # ic = 1 - the event-mean Brier, and the paired baseline's event-mean Brier.
                records.append(
                    {
                        "challenger_name": _name(d),
                        "round_at": at,
                        "ic": 1.0 - sum(e[2] for e in paired) / len(paired),
                        "n_observations": len(m["events"]),
                        "n_tickers": 0,
                        "predictor_digest": d,
                        "paired": {
                            "baseline_brier": sum(e[1] for e in paired) / len(paired),
                            "events": paired,
                        },
                    }
                )
            base = {
                "challenger_name": BASE,
                "round_at": at,
                "ic": 0.8,
                "n_observations": len(m["events"]),
                "n_tickers": 0,
            }
            if baseline_notes is not None:
                base["notes"] = baseline_notes
            records.append(base)
    return {
        "challengers": challengers,
        "rounds": records,
        "family_matrices": {at: copy.deepcopy(m) for at, m in rounds.items()} if matrices else {},
    }


class _Registry:
    def __init__(
        self, digests: list[str], *, broken: bool = False, statuses: dict[str, str] | None = None
    ) -> None:
        self.digests, self.broken = sorted(digests), broken
        self.statuses = dict(statuses or {})
        self.reads = 0

    def list_all(self, domain: str | None = None) -> list[Any]:
        self.reads += 1
        if self.broken:
            raise RuntimeError("the registry is unreachable")
        return [
            SimpleNamespace(
                model_id=_name(d),
                domain="weather",
                version=1,
                tags=[wp.FAMILY_TAG],
                metrics={"config_hash": d},
                status=self.statuses.get(d, "experimental"),
            )
            for d in self.digests
        ]

    def transitions(self, model_id: str, model_version: int) -> list[Any]:
        return list(self.entered.get(model_id, []))

    entered: dict[str, list[Any]] = {}  # noqa: RUF012 — a per-test override, set on the instance


def _usec(ts: datetime) -> int:
    return int(ts.timestamp() * 1_000_000)


#: What ``systemctl --user show`` answers for a unit the manager does not have.
_NOT_FOUND = {"LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead"}
#: The straddle service after a clean run (``SuccessExitStatus=0 42`` makes 0 and 42 success).
_STRADDLE_CLEAN = {
    "LoadState": "loaded",
    "Result": "success",
    "ExecMainStatus": "0",
    "ExecMainStartTimestamp": "Sun 2026-10-11 19:50:00 EDT",
}


def _runner(
    *,
    next_fire: datetime,
    service: str | None = "inactive",
    units: dict[str, dict[str, str]] | None = None,
) -> Any:
    """``service`` None: the round service's state cannot be read (the clock is unknown)."""
    answers = {rsi.STRADDLE_SERVICE: _STRADDLE_CLEAN, **(units or {})}
    timer = [
        {
            "next": _usec(next_fire),
            "left": 0,
            "last": _usec(next_fire - timedelta(days=7)),
            "passed": 0,
            "unit": "sibyl-tournament-round@weather.timer",
            "activates": "sibyl-tournament-round@weather.service",
        }
    ]
    straddle = [
        {
            "next": _usec(next_fire - timedelta(hours=11)),
            "left": 0,
            "last": _usec(next_fire - timedelta(days=7)),
            "passed": 0,
            "unit": rsi.STRADDLE_TIMER,
            "activates": rsi.STRADDLE_SERVICE,
        }
    ]

    def run(argv: list[str], timeout: float) -> CommandResult:
        if "list-timers" in argv:
            return CommandResult(0, json.dumps(straddle if rsi.STRADDLE_TIMER in argv else timer))
        prop = next((a for a in argv if a.startswith("--property=")), None)
        if prop is not None:  # show_unit: one user unit, Key=Value lines
            unit = answers.get(argv[3], _NOT_FOUND)
            wanted = prop.removeprefix("--property=").split(",")
            return CommandResult(0, "".join(f"{p}={unit[p]}\n" for p in wanted if p in unit))
        if "ActiveState" in argv:
            if service is None:
                return CommandResult(1, "", "Failed to connect to bus")
            return CommandResult(0, f"{service}\n")
        return CommandResult(1, "", f"unexpected {argv}")

    return run


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn, self.db, self.sql = conn, conn.db, ""

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.sql = " ".join(sql.split())
        with self.db.lock:
            self.db.log.append(self.sql)
        self.conn.log.append(self.sql)
        self.conn.params.append(params)

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self.db.answer(self.sql))

    def fetchone(self) -> tuple[Any, ...] | None:
        rows = self.fetchall()
        return rows[0] if rows else None


class _Conn:
    """One connection (one transaction): its own statement log, in order."""

    def __init__(self, db: _Db) -> None:
        self.db, self.autocommit = db, db.autocommit
        self.log: list[str] = []
        self.params: list[Any] = []

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def cursor(self) -> _Cursor:
        return _Cursor(self)


class _Db:
    """A PG fake: every statement is logged, per connection too. The archive's newest-verdict
    probe is answered from ``rows``; any other SELECT by the first scripted needle it
    contains, else by ``rows`` (the family_run rows)."""

    def __init__(
        self,
        rows: list[tuple[Any, ...]] | None = None,
        scripted: list[tuple[str, list[tuple[Any, ...]]]] | None = None,
        *,
        autocommit: bool = False,
    ) -> None:
        self.rows, self.scripted = list(rows or []), list(scripted or [])
        self.autocommit = autocommit
        self.log: list[str] = []
        self.connections: list[_Conn] = []
        self.lock = threading.Lock()

    def answer(self, sql: str) -> list[tuple[Any, ...]]:
        if sql.startswith("SET "):
            return []
        if sql.startswith("SELECT max(verdict_id), count(*) FROM ("):
            return [(max((r[0] for r in self.rows), default=None), len(self.rows))]
        return next((rows for needle, rows in self.scripted if needle in sql), self.rows)

    def get_connection(self) -> _Conn:
        conn = _Conn(self)
        with self.lock:
            self.connections.append(conn)
        return conn

    def connection_running(self, prefix: str) -> _Conn:
        """The one connection with a statement starting with ``prefix``."""
        (conn,) = [c for c in self.connections if any(s.startswith(prefix) for s in c.log)]
        return conn


def _run_row(
    verdict_id: int,
    as_of: str,
    judged_by_digest: dict[str, dict[str, Any] | None],
    *,
    reason_code: str = "no_promotion",
    extra: dict[str, Any] | None = None,
) -> tuple:
    family = [
        {
            "name": _name(d),
            "challenger": _name(d),
            "digest": d,
            "status": "experimental",
            "on_leaderboard": True,
            "decision": "no_mean_ic" if j is None else "streak_below_required",
            "judged": j,
            "n_scored_rounds": 1,
            "registered_at": REGISTERED,
            "deactivated_at": None,
            "eligible_runs": 1,
        }
        for d, j in sorted(judged_by_digest.items())
    ]
    detail = {"as_of": as_of, "k": 12, "selected": None, "family": family, **(extra or {})}
    assert PROBE._shape_problem(detail) is None  # the probe's own validator accepts it
    return (
        verdict_id,
        reason_code,
        "object",
        detail,
        {"bar_digest": PROBE.PINNED_BAR_DIGEST},
        "2026-10-05 06:44:31+00",
        f"weekly_run:weather:x:{as_of}:y",
    )


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    for sub in ("data/research", "data/kill_switches", "models"):
        (tmp_path / sub).mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def seams(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The route's seams: the systemctl runner, the registry, the archive PG, the ops PG
    (trips, incidents, look-1) and each book's config (by the path its unit runs)."""
    box: dict[str, Any] = {
        "runner": _runner(next_fire=datetime(2026, 10, 12, 6, 49, 40, tzinfo=UTC)),
        "registry": _Registry(PRE_FIX["b_ch"]),
        "db": None,
        "ops_db": None,
        "configs": {b.config: _book_cfg(CHECKPOINTS[b.name]) for b in R3.BOOKS},
    }
    monkeypatch.setattr(rsi, "_clock_runner", lambda: box["runner"])
    monkeypatch.setattr(rsi, "_registry", lambda root: box["registry"])
    monkeypatch.setattr(rsi, "_archive_db", lambda: box["db"])
    monkeypatch.setattr(rsi, "_ops_db", lambda: box["ops_db"])
    monkeypatch.setattr(rsi, "_book_config", lambda path: box["configs"][path])
    return box


@pytest.fixture()
def client(project_root: Path, seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Any:
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    from sibyl.monitoring.auth import reload_keys
    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import reset_event_bus

    reload_keys()
    reset_event_bus()
    # Every GET acquires afresh here; the single-flight TTL has its own test.
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    return TestClient(create_app(project_root))


def _write(project_root: Path, state: dict[str, Any]) -> Path:
    path = project_root / T.WEATHER_VENUE_STATE_PATH
    path.write_text(json.dumps(state))
    return path


def _get(client: Any) -> dict[str, Any]:
    res = client.get("/api/portal/rsi/weather")
    assert res.status_code == 200, res.text
    return res.json()


def _gate_judged(project_root: Path, registry: Any, digest: str, round_at: str) -> Any:
    """The gate's own judgement of one θ at one round, read straight from paired_streak."""
    t = T.WeatherTournament(state_path=project_root / T.WEATHER_VENUE_STATE_PATH)
    t.trials_registry = registry
    spec = T.paired_gate_spec(t.PROMOTION_BAR)
    k, family = t._family_evidence()
    matrices = {(T._utc_round_at(at) or at): m for at, m in t.state.family_matrices.items()}
    inputs = [
        pg.RoundInput(r.round_at, r.ic, r.paired, matrices.get(r.round_at))
        for r in t.rounds_for(_name(digest))
        if r.round_at <= round_at
    ]
    return pg.paired_streak(
        inputs,
        digest=digest,
        k=k,
        spec=spec,
        family_tag=wp.FAMILY_TAG,
        streak_required=t.PROMOTION_BAR.streak_required,
        spaced=t._rounds_are_spaced,
        family_digests=family,
    )[3]


# ---------------------------------------------------------------- registration


def test_the_route_is_registered() -> None:
    from sibyl.monitoring.portal_routes import PAGES, build_router

    paths = {route.path for route in build_router(project_root=Path(".")).routes}
    assert "/api/portal/rsi/weather" in paths
    assert PAGES["rsi"] == "rsi.html"


# ---------------------------------------------------------------- the three round-1 pins


@pytest.mark.parametrize(
    ("matrix", "crit", "n_pass", "n_live"),
    [(PRE_FIX, PRE_FIX_CRIT, 0, 12), (G2A, G2A_CRIT, 7, 12)],
    ids=["pre-fix", "g2a"],
)
def test_round_1_crit_is_the_gates_own(
    client, project_root, seams, matrix, crit, n_pass, n_live
) -> None:
    """route == paired_streak's judged == the runbook's matrix_crit == the fixture's pin."""
    _write(project_root, _state({ROUND1_AT: matrix}))
    seams["registry"] = _Registry(matrix["b_ch"])
    (r,) = _get(client)["rounds"]
    judged = _gate_judged(project_root, seams["registry"], IDENTITY, ROUND1_AT)
    assert r["crit"] == pytest.approx(crit, abs=1e-9)
    assert r["crit"] == judged.bound.crit == RESCORE.matrix_crit(matrix, ROUND1_AT)[0]
    assert (r["n_events"], r["k"], r["method"], r["n_pass"], r["n_judged"], r["n_live"]) == (
        30,
        12,
        "maxstat",
        n_pass,
        12,
        n_live,
    )
    assert {t["current"]["coverage"][0] for t in r["thetas"]} == {12}
    assert r["n_live"] == pg.maxstat_bounds(*_bounds_args(matrix))[2]
    delta = pg.PAIRED_GATE_V1.delta
    gaps, control = [], []
    for t in r["thetas"]:
        c = t["current"]
        if c["lb"] is not None:
            assert c["lb_minus_delta"] == pytest.approx(c["lb"] - delta, abs=1e-12)
            (control if t["control"] else gaps).append(c["lb_minus_delta"])
    # LIVE-2: the incumbent's identity copy is the control, never the "best" challenger.
    assert [t["digest"] for t in r["thetas"] if t["control"]] == [IDENTITY]
    assert len(set(gaps)) > 1 and r["best_lb_minus_delta"] == max(gaps)
    if control and control[0] > max(gaps):  # the control would have been "best"
        assert r["best_lb_minus_delta"] != control[0]


#: DESIGN §3e.2's per-θ pin: the pure-market θ's LB on the pre-fix matrix (F10).
PRE_FIX_MARKET_LB = -10.533415699798283


def test_one_thetas_lb_is_pinned_exactly(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    (r,) = _get(client)["rounds"]
    (market,) = [t for t in r["thetas"] if t["digest12"] == "1cdc8ba5c14a"]
    assert market["current"]["lb"] == pytest.approx(PRE_FIX_MARKET_LB, abs=1e-12)
    judged = _gate_judged(project_root, seams["registry"], market["digest"], ROUND1_AT)
    assert market["current"]["lb"] == judged.bound.lb


@pytest.mark.parametrize("matrix", [PRE_FIX, G2A, IDENTITY_RULE], ids=["pre-fix", "g2a", "rule"])
def test_the_newest_round_equals_the_paired_verdict_snapshot(
    client, project_root, seams, matrix
) -> None:
    """F10: per θ, the newest round's {lb, method, passed, crit} is the snapshot
    ``_paired_verdict`` itself returns (the θ-now column's source)."""
    _write(project_root, _state({ROUND1_AT: matrix}))
    seams["registry"] = _Registry(matrix["b_ch"])
    (r,) = _get(client)["rounds"]
    t = T.WeatherTournament(state_path=project_root / T.WEATHER_VENUE_STATE_PATH)
    t.trials_registry = seams["registry"]
    spec = T.paired_gate_spec(t.PROMOTION_BAR)
    for row in r["thetas"]:
        snap = t._paired_verdict(row["name"], spec).snapshot["judged"]
        c = row["current"]
        assert (c["lb"], c["method"], c["passed"], c["crit"]) == (
            snap["lb"],
            snap["method"],
            snap["passed"],
            snap["crit"],
        ), row["digest12"]


def _bounds_args(matrix: dict[str, Any]) -> tuple[Any, Any, Any]:
    fm = pg._dated_matrix(pg.parse_matrix(matrix))
    keys = [e[0] for e in fm.events]
    spec = pg.PAIRED_GATE_V1
    idx = pg.bootstrap_indices(
        pg.bootstrap_seed(wp.FAMILY_TAG, ROUND1_AT, keys, spec), len(keys), spec.n_boot
    )
    return fm, idx, spec


def test_round_1_under_the_identity_rule(client, project_root, seams) -> None:
    """#2498's rule: crit 1.949333, 9 of 12 pass, the identity out of the max (11 live θ)."""
    _write(project_root, _state({ROUND1_AT: IDENTITY_RULE}))
    seams["registry"] = _Registry(IDENTITY_RULE["b_ch"])
    (r,) = _get(client)["rounds"]
    other = next(d for d in IDENTITY_RULE["b_ch"] if d != IDENTITY)
    assert r["crit"] == pytest.approx(IDENTITY_RULE_CRIT, abs=5e-6)
    assert r["crit"] == _gate_judged(project_root, seams["registry"], other, ROUND1_AT).bound.crit
    assert r["crit"] == RESCORE.matrix_crit(IDENTITY_RULE, ROUND1_AT)[0]
    passing = sorted(t["digest12"] for t in r["thetas"] if t["current"]["passed"])
    assert passing == IDENTITY_RULE_PASS
    assert r["n_live"] == 11 == pg.maxstat_bounds(*_bounds_args(IDENTITY_RULE))[2]
    ident = next(t for t in r["thetas"] if t["digest"] == IDENTITY)
    assert ident["current"]["lb"] is None and "zero se" in ident["current"]["lb_reason"]


@pytest.mark.parametrize(
    ("matrix", "pin", "digest", "event"),
    # The pre-fix crit is set by its artifact; a value of the identity θ moves it (measured: to
    # 1437.997). G2a's crit moves on almost any value (θ 0, event 0: to 2.0047).
    [(PRE_FIX, PRE_FIX_CRIT, IDENTITY, 3), (G2A, G2A_CRIT, sorted(G2A["b_ch"])[0], 0)],
    ids=["pre-fix", "g2a"],
)
def test_a_perturbed_matrix_moves_the_crit(
    client, project_root, seams, matrix, pin, digest, event
) -> None:
    """Must-fail control: one θ value changed (matrix and record alike) moves the crit off the
    pin, so the pins above can fail."""
    bumped = copy.deepcopy(matrix)
    bumped["b_ch"][digest][event] = min(1.0, bumped["b_ch"][digest][event] + 0.05)
    _write(project_root, _state({ROUND1_AT: bumped}))
    seams["registry"] = _Registry(bumped["b_ch"])
    (r,) = _get(client)["rounds"]
    assert r["method"] == "maxstat"
    assert abs(r["crit"] - pin) > 1e-3
    assert r["crit"] == RESCORE.matrix_crit(bumped, ROUND1_AT)[0]


# ---------------------------------------------------------------- what the gate falls back to


def test_a_bonferroni_fallback_shows_no_crit(client, project_root, seams) -> None:
    """No matrix for the round: the gate judges by Bonferroni, which has no crit."""
    _write(project_root, _state({ROUND1_AT: PRE_FIX}, matrices=False))
    (r,) = _get(client)["rounds"]
    assert r["method"] == "bonferroni" and r["has_matrix"] is False
    assert r["crit"] is None and "Bonferroni" in r["crit_reason"]
    assert {t["current"]["method"] for t in r["thetas"]} == {"bonferroni"}
    assert all(t["current"]["crit"] is None for t in r["thetas"])


def test_a_degenerate_round_reports_a_null_crit_with_its_reason(
    client, project_root, seams
) -> None:
    """A θ whose gains are one value but for a single event gives bootstrap replicates with zero
    se: the max-stat crit is +inf, which the route shows as null plus the reason, never a 500."""
    keys = [f"WX:DAILY_HIGH:2026-10-0{1 + i % 7}:C{i}" for i in range(10)]
    lumpy = [0.1] * 10
    lumpy[0] = 0.3
    other = [0.3 - 0.01 * (i % 3) for i in range(10)]
    family = sorted(_family())[:2]
    matrix = {"events": [[k, 0.3, 5] for k in keys], "b_ch": {family[0]: lumpy, family[1]: other}}
    _write(project_root, _state({ROUND1_AT: matrix}))
    seams["registry"] = _Registry(family)
    (r,) = _get(client)["rounds"]
    assert r["method"] == "maxstat"
    assert r["crit"] is None and r["crit_reason"] == "non-finite (+inf)"
    assert all(t["current"]["lb"] is None for t in r["thetas"])
    assert {t["current"]["lb_reason"] for t in r["thetas"]} == {"non-finite (-inf)"}


def test_a_round_whose_thetas_disagree_on_the_crit_shows_none() -> None:
    """Every θ of a round is judged on one matrix, so they share one crit; if they ever do
    not, the round shows no crit and names the disagreement rather than picking one."""
    view = {"method": "maxstat", "detail": "bootstrap-t max-stat over 12 of 12 θ (K=12)"}
    split = rsi._round_summary([view, view], [1.5, 2.5])
    assert split["crit"] is None and split["crit_reason"].startswith("θ disagree on the crit")
    agree = rsi._round_summary([view, view], [1.5, 1.5])  # control
    assert (agree["crit"], agree["crit_reason"], agree["n_live"]) == (1.5, None, 12)


def test_theta_now_is_the_paired_verdicts_snapshot_and_its_floor(
    client, project_root, seams
) -> None:
    _write(project_root, _state({ROUND1_AT: IDENTITY_RULE}))
    seams["registry"] = _Registry(IDENTITY_RULE["b_ch"])
    rows = _get(client)["thetas"]
    t = T.WeatherTournament(state_path=project_root / T.WEATHER_VENUE_STATE_PATH)
    t.trials_registry = seams["registry"]
    spec = T.paired_gate_spec(t.PROMOTION_BAR)
    floors = set()
    for row in rows:
        v = t._paired_verdict(row["name"], spec)
        j = v.snapshot["judged"]
        assert row["code"] == v.code
        assert (row["judged"]["method"], row["judged"]["passed"], row["judged"]["lb"]) == (
            j["method"],
            j["passed"],
            j["lb"],
        )
        floor_code = pg.evidence_floor(v.streak, spec)[1]
        assert row["g4"]["code"] == floor_code
        floors.add(floor_code)
    assert floors - {None}, "no θ has a G4 floor code: this check could not fail"


def test_the_registry_unreadable_is_k_unreadable_not_an_error_page(
    client, project_root, seams
) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    seams["registry"] = _Registry(PRE_FIX["b_ch"], broken=True)
    d = _get(client)
    assert d["provenance"]["k"] is None and d["provenance"]["registry_error"]
    assert {t["code"] for t in d["thetas"]} == {"family_count_unreadable"}


# ---------------------------------------------------------------- read-only, and honest absence


def test_a_missing_state_is_an_error_never_an_empty_list(client, project_root) -> None:
    d = _get(client)
    for section in ("rounds", "thetas", "timeline"):
        assert d[section] == {"error": "weather_v3_state: state file missing"}
    assert d["provenance"]["state"] == {
        "source": "weather_v3_state",
        "path": str(T.WEATHER_VENUE_STATE_PATH),
        "exists": False,
    }


def test_the_state_file_is_never_written(client, project_root) -> None:
    path = _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    before = (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    first = _get(client)
    second = _get(client)
    assert (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns) == before
    assert (
        first["provenance"]["state"]["sha256"]
        == before[0]
        == second["provenance"]["state"]["sha256"]
    )
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name]  # no tmp/backup written


# ---------------------------------------------------------------- the archived column


def _judged_as_current(round_view: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """An archived ``judged`` per θ equal to the route's current column for the round."""
    return {
        t["digest"]: {
            "round_at": ROUND1_AT,
            "event_set_sha256": round_view["event_set_sha256"],
            "n_events": 30,
            "method": t["current"]["method"],
            "coverage": t["current"]["coverage"],
            "lb": t["current"]["lb"],
            "crit": t["current"]["crit"],
            "passed": t["current"]["passed"],
            "code": t["current"]["code"],
            "mean": t["current"]["mean"],
        }
        for t in round_view["thetas"]
    }


def test_the_archive_is_read_read_only_and_a_difference_is_flagged(
    client, project_root, seams
) -> None:
    _write(project_root, _state({ROUND1_AT: G2A}))
    seams["registry"] = _Registry(G2A["b_ch"])
    first = _get(client)["rounds"][0]
    judged = _judged_as_current(first)
    moved = sorted(judged)[0]
    judged[moved] = {**judged[moved], "lb": judged[moved]["lb"] - 0.5}
    seams["db"] = _Db([_run_row(781, ROUND1_AT, judged)])
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    (r,) = _get(client)["rounds"]
    states = {t["digest"]: t["archive_state"] for t in r["thetas"]}
    assert states[moved] == "differs"
    assert {s for d, s in states.items() if d != moved} == {"same"}
    assert r["differs_from_state"] is True
    assert r["archived"] == {
        "verdict_id": 781,
        "reason_code": "no_promotion",
        "decided_at": "2026-10-05 06:44:31+00",
        "state": "archived",
    }
    # Two transactions, each READ ONLY: the cheap key probe at acquisition, and the full
    # archive read only on the recompute.
    for needle in ("SELECT max(verdict_id), count(*) FROM (", "SELECT verdict_id"):
        conn = seams["db"].connection_running(needle)
        assert conn.log[:2] == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = 10000"]
        assert conn.log[2].startswith(needle)
        assert conn.params[2] == (PROBE.PINNED_BAR_DIGEST,)


def _g2a_round(client: Any, project_root: Path, seams: dict[str, Any]) -> dict[str, Any]:
    _write(project_root, _state({ROUND1_AT: G2A}))
    seams["registry"] = _Registry(G2A["b_ch"])
    return _get(client)["rounds"][0]


@pytest.mark.parametrize("ascending", [False, True], ids=["sql-order", "reversed"])
def test_the_newest_verdict_of_a_round_wins_in_any_row_order(
    client, project_root, seams, ascending
) -> None:
    """Two writes of round 1: the newer (782) agrees with the current column, the older (781)
    does not. 782 is shown, whichever order the driver returns the rows in."""
    first = _g2a_round(client, project_root, seams)
    same = _judged_as_current(first)
    moved = sorted(same)[0]
    older = {**same, moved: {**same[moved], "lb": same[moved]["lb"] - 0.5}}
    rows = [_run_row(782, ROUND1_AT, same), _run_row(781, ROUND1_AT, older)]
    seams["db"] = _Db(rows[::-1] if ascending else rows)
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    (r,) = _get(client)["rounds"]
    assert r["archived"]["verdict_id"] == 782
    assert {t["archive_state"] for t in r["thetas"]} == {"same"}


@pytest.mark.parametrize(
    ("reason_code", "extra"),
    [("refused:no_baseline_round", None), ("no_promotion", {"refused": None})],
    ids=["by-reason-code", "by-null-key"],
)
def test_a_refused_run_is_never_read_as_a_run(
    client, project_root, seams, reason_code, extra
) -> None:
    """The probe's tombstone rule (``_refusal``): a ``refused:`` reason_code, or a ``refused``
    key of any value, beside a PASS-shaped family is a refusal, checked before the shape."""
    first = _g2a_round(client, project_root, seams)
    row = _run_row(781, ROUND1_AT, _judged_as_current(first), reason_code=reason_code, extra=extra)
    seams["db"] = _Db([row])
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    (r,) = _get(client)["rounds"]
    assert r["archived"]["state"] == "refused"
    assert r["archived"]["reason_code"] == reason_code  # a bounded identifier: shown
    assert {t["archive_state"] for t in r["thetas"]} == {"refused"}


def _bad_row(verdict_id: int, detail_type: str, detail: Any) -> tuple:
    return (verdict_id, "no_promotion", detail_type, detail, {}, "2026-10-05 06:44:31+00", "k")


@pytest.mark.parametrize(
    ("bad", "code"),
    [
        (_bad_row(783, "string", "{}"), "detail_not_object"),
        (
            _bad_row(783, "object", {"as_of": "2026-10-05 06:44:27", "family": []}),
            "as_of_not_canonical",
        ),
    ],
    ids=["jsonb-string", "non-canonical-as-of"],
)
def test_an_unreadable_newest_write_is_listed_never_dropped(
    client, project_root, seams, bad, code
) -> None:
    first = _g2a_round(client, project_root, seams)
    seams["db"] = _Db([bad, _run_row(781, ROUND1_AT, _judged_as_current(first))])
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    d = _get(client)
    assert d["provenance"]["archive_unattributed"] == [{"verdict_id": 783, "code": code}]
    # The probe's own pick_run: a malformed row written after the chosen one is its corrupt row.
    assert PROBE.pick_run(seams["db"].rows)["corrupt_row"]["verdict_id"] == 783
    assert d["provenance"]["archive_newest_unreadable"] == {"verdict_id": 783, "code": code}
    assert d["rounds"][0]["archived"]["verdict_id"] == 781  # history stays readable


def test_an_unreadable_older_write_is_listed_but_not_newest(client, project_root, seams) -> None:
    """Control: the same bad row written BEFORE the readable one is history, not the newest."""
    first = _g2a_round(client, project_root, seams)
    rows = [_run_row(781, ROUND1_AT, _judged_as_current(first)), _bad_row(779, "string", "{}")]
    seams["db"] = _Db(rows)
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    p = _get(client)["provenance"]
    assert [u["verdict_id"] for u in p["archive_unattributed"]] == [779]
    assert PROBE.pick_run(rows)["corrupt_row"] is None
    assert p["archive_newest_unreadable"] is None


def test_a_new_archived_verdict_invalidates_the_cache(client, project_root, seams) -> None:
    """No cache reset between the reads: the newest verdict id is part of the cache key."""
    first = _g2a_round(client, project_root, seams)
    judged = _judged_as_current(first)
    seams["db"] = _Db([_run_row(780, ROUND1_AT, dict.fromkeys(judged))])
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    assert _get(client)["rounds"][0]["archived"]["verdict_id"] == 780
    seams["db"] = _Db(
        [_run_row(781, ROUND1_AT, judged), _run_row(780, ROUND1_AT, dict.fromkeys(judged))]
    )
    (r,) = _get(client)["rounds"]
    assert r["archived"]["verdict_id"] == 781
    assert {t["archive_state"] for t in r["thetas"]} == {"same"}


def test_a_newer_verdict_at_the_same_row_count_invalidates_the_cache(
    client, project_root, seams
) -> None:
    """The key carries the newest verdict id, not only the row count: one row replaced by a
    newer one (same count) is still a new key."""
    first = _g2a_round(client, project_root, seams)
    judged = _judged_as_current(first)
    seams["db"] = _Db([_run_row(780, ROUND1_AT, dict.fromkeys(judged))])
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    assert _get(client)["rounds"][0]["archived"]["verdict_id"] == 780
    seams["db"] = _Db([_run_row(781, ROUND1_AT, judged)])
    assert _get(client)["rounds"][0]["archived"]["verdict_id"] == 781


def test_a_run_that_judged_nothing_reads_not_judged(client, project_root, seams) -> None:
    """Row 780's shape: the run's members carry judged null (decision no_mean_ic)."""
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    seams["db"] = _Db([_run_row(780, ROUND1_AT, dict.fromkeys(PRE_FIX["b_ch"]))])
    (r,) = _get(client)["rounds"]
    assert {t["archive_state"] for t in r["thetas"]} == {"not_judged"}
    assert {t["archived"]["decision"] for t in r["thetas"]} == {"no_mean_ic"}
    assert r["differs_from_state"] is True


def test_pg_unreachable_keeps_the_current_column(client, project_root) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    (r,) = _get(client)["rounds"]
    assert r["archived"]["state"] == "error" and "PG unreachable" in r["archived"]["error"]
    assert r["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)


# ---------------------------------------------------------------- the clock, the freeze, the ETA


def test_the_numbers_freeze_while_the_round_runs(client, project_root, seams) -> None:
    path = _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    first = _get(client)
    assert first["frozen"] is False and first["clock"]["running"] is False
    path.write_text(json.dumps(_state({ROUND1_AT: G2A})))  # the round rewrites the state mid-run
    seams["registry"] = _Registry(G2A["b_ch"])
    seams["runner"] = _runner(
        next_fire=datetime(2026, 10, 19, 6, 50, tzinfo=UTC), service="activating"
    )
    mid = _get(client)
    assert mid["frozen"] is True and mid["clock"]["running"] is True
    assert mid["rounds"][0]["crit"] == first["rounds"][0]["crit"]
    seams["runner"] = _runner(next_fire=datetime(2026, 10, 19, 6, 50, tzinfo=UTC))
    after = _get(client)
    assert after["frozen"] is False
    assert after["rounds"][0]["crit"] == pytest.approx(G2A_CRIT, abs=1e-9)


@pytest.mark.parametrize(
    ("service", "error"),
    [
        ("activating", "round running; no stable snapshot"),
        (None, "round clock unknown; no stable snapshot"),
    ],
    ids=["running", "clock-unknown"],
)
def test_a_cold_start_while_frozen_computes_nothing(
    client, project_root, seams, monkeypatch, service, error
) -> None:
    """F1: the freeze fails CLOSED. With the round running, or its clock unreadable, and no
    stable snapshot yet, the route serves an error and never computes."""
    calls: list[str] = []
    monkeypatch.setattr(rsi, "compute_gate", lambda *a, **k: calls.append("compute"))
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    seams["runner"] = _runner(
        next_fire=datetime(2026, 10, 12, 6, 49, 40, tzinfo=UTC), service=service
    )
    d = _get(client)
    assert d["frozen"] is True
    assert d["rounds"] == d["thetas"] == {"error": error}
    assert calls == []


def test_the_frozen_page_is_the_snapshot_with_its_own_provenance_and_clock(
    client, project_root, seams
) -> None:
    """F1: frozen numbers carry the provenance they were computed from, and the flip
    projection uses the clock of that snapshot, not the running round's."""
    path = _write(project_root, _state({ROUND1_AT: IDENTITY_RULE}))
    seams["registry"] = _Registry(IDENTITY_RULE["b_ch"])
    stable = _get(client)
    path.write_text(json.dumps(_state({ROUND1_AT: PRE_FIX})))
    seams["runner"] = _runner(next_fire=datetime(2026, 10, 19, 6, 50, tzinfo=UTC), service=None)
    frozen = _get(client)
    assert (
        frozen["frozen"] is True and frozen["frozen_reason"] == "the round clock could not be read"
    )
    for key in ("state", "cache_key", "computed_at", "acquired_at"):
        assert frozen["provenance"][key] == stable["provenance"][key], key
    assert frozen["provenance"]["state"]["sha256"] != hashlib.sha256(path.read_bytes()).hexdigest()
    flips = {t["digest12"]: t["earliest_flip"]["at"] for t in frozen["thetas"]}
    assert {flips[d] for d in IDENTITY_RULE_PASS} == {"2026-10-19T06:30:00+00:00"}  # the 10-12 draw


def test_the_numbers_are_parsed_from_the_bytes_they_are_hashed_from(
    client, project_root, seams, monkeypatch
) -> None:
    """F2: one read. The state on disk changes after acquisition read it; the numbers and the
    sha256 shown are both the acquired bytes'."""
    acquired = json.dumps(_state({ROUND1_AT: G2A})).encode()
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))  # what a second read would see
    monkeypatch.setattr(rsi, "_read_state_bytes", lambda path: acquired)
    seams["registry"] = _Registry(G2A["b_ch"])
    d = _get(client)
    assert d["rounds"][0]["crit"] == pytest.approx(G2A_CRIT, abs=1e-9)
    assert d["provenance"]["state"]["sha256"] == hashlib.sha256(acquired).hexdigest()


def test_one_acquisition_serves_repeated_and_concurrent_reads(
    project_root, seams, monkeypatch
) -> None:
    """F3: the clock, state, registry and newest-verdict reads run once per TTL, however many
    callers ask, sequentially or at the same time."""
    calls: list[str] = []
    real = rsi.acquire

    def counting(*args: Any, **kwargs: Any) -> Any:
        calls.append("acquire")
        return real(*args, **kwargs)

    monkeypatch.setattr(rsi, "acquire", counting)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    rsi._reset_rsi_cache()  # the real TTL

    async def many() -> list[dict[str, Any]]:
        first = await asyncio.gather(*(rsi.build_rsi_weather(project_root) for _ in range(4)))
        again = await rsi.build_rsi_weather(project_root)
        return [*first, again]

    reads = asyncio.run(many())
    assert calls == ["acquire"]
    assert {r["provenance"]["cache_key"] for r in reads} == {reads[0]["provenance"]["cache_key"]}
    rsi._reset_rsi_cache(acquire_ttl_s=-1)


def test_a_slow_gate_read_times_out_and_its_result_serves_the_next_read(
    project_root, seams, monkeypatch
) -> None:
    """F4: the compute is bounded; the timed-out computation keeps running and is awaited by
    the next read instead of being started twice."""
    calls: list[str] = []
    done = threading.Event()
    real = rsi._gate_sections

    def slow(*args: Any) -> Any:
        calls.append("compute")
        time.sleep(0.4)
        try:
            return real(*args)
        finally:
            done.set()

    monkeypatch.setattr(rsi, "_gate_sections", slow)
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.05)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    rsi._reset_rsi_cache(acquire_ttl_s=-1)

    async def twice() -> tuple[dict[str, Any], dict[str, Any]]:
        first = await rsi.build_rsi_weather(project_root)
        assert not done.is_set()  # it timed out while still running
        while not done.is_set():
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.05)  # let the worker's result reach its future
        return first, await rsi.build_rsi_weather(project_root)

    first, second = asyncio.run(twice())
    assert first["rounds"] == {"error": "timeout: the gate read did not finish in 0 s"}
    assert second["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)
    assert calls == ["compute"]


# ---------------------------------------------------------------- #2576: compute lifecycle
#
# Through the real route on one event loop (httpx's ASGI transport), so a computation that
# outlives one request is seen by the next one, as in the dashboard process.

#: Room for one real gate read on a loaded two-worker runner.
_REAL_READ_S = 30.0


@pytest.fixture()
def app(project_root: Path, seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> Any:
    try:
        import httpx  # noqa: F401
        from fastapi import FastAPI  # noqa: F401
    except ImportError:
        pytest.skip("fastapi/httpx not installed")
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    from sibyl.monitoring.auth import reload_keys
    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import reset_event_bus

    reload_keys()
    reset_event_bus()
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    yield create_app(project_root)
    rsi._reset_rsi_cache(acquire_ttl_s=-1)


async def _aget(app: Any) -> dict[str, Any]:
    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        res = await c.get("/api/portal/rsi/weather")
    assert res.status_code == 200, res.text
    out: dict[str, Any] = res.json()
    return out


class _GateReads:
    """The gate read, call by call: call ``n`` (from 1) blocks on ``gates[n]`` when one is
    set up, then raises ``raises[n]`` or returns the real sections. A blocked call gives up
    after 60 s so a failing test cannot leave a thread behind for long."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.real = rsi._gate_sections
        self.calls = 0
        self.gates: dict[int, threading.Event] = {}
        self.raises: dict[int, BaseException] = {}
        self._lock = threading.Lock()
        monkeypatch.setattr(rsi, "_gate_sections", self)

    def hang(self, *calls: int) -> threading.Event:
        ev = threading.Event()
        for n in calls:
            self.gates[n] = ev
        return ev

    def __call__(self, *args: Any) -> Any:
        with self._lock:
            self.calls += 1
            n = self.calls
        if n in self.gates:
            self.gates[n].wait(60.0)
        if n in self.raises:
            raise self.raises[n]
        return self.real(*args)


async def _until(pred: Callable[[], bool]) -> None:
    """Wait for ``pred``, up to 30 s: a released call runs the real gate read, which takes
    seconds on a loaded runner."""
    for _ in range(3000):
        if pred():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition never held")


async def _settled() -> None:
    """Every gate computation has finished and its future holds the outcome (a future leaves
    ``_RUNNING`` in its own done-callback)."""
    await _until(lambda: not rsi._RUNNING)


_TIMEOUT_ERROR = {"error": "timeout: the gate read did not finish in 0 s"}


def test_a_hung_gate_read_does_not_hold_its_key(project_root, app, monkeypatch) -> None:
    """#2576 (2): a computation still running past its timeout no longer holds its key. The
    next read starts another generation, and the one that finishes serves it."""
    reads = _GateReads(monkeypatch)
    hung = reads.hang(1)
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.05)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> tuple[dict[str, Any], dict[str, Any], int]:
        first = await _aget(app)
        monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", _REAL_READ_S)
        second = await _aget(app)
        records = len(rsi._COMPUTES)
        hung.set()
        await _settled()
        return first, second, records

    first, second, records = asyncio.run(go())
    assert first["rounds"] == _TIMEOUT_ERROR
    assert first["thetas"] == _TIMEOUT_ERROR
    assert second["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)
    assert records == 0  # served: the key's record is retired, the hung thread let go
    assert reads.calls == 2


def test_a_slow_gate_read_serves_the_read_it_finishes_in(project_root, app, monkeypatch) -> None:
    """#2576: a computation that outlived one read and finishes while the next read waits
    serves that read, even though the next read started another generation that is still
    running. (Waiting only on the newest would time out every read of a key whose compute
    takes longer than the timeout but less than the gap between reads.)"""
    reads = _GateReads(monkeypatch)
    slow = reads.hang(1)
    newest = reads.hang(2)
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.05)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> tuple[dict[str, Any], dict[str, Any]]:
        first = await _aget(app)
        monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", _REAL_READ_S)
        second = asyncio.ensure_future(_aget(app))
        await _until(lambda: reads.calls == 2)
        slow.set()  # the first generation finishes during the second read's wait
        served = await second
        newest.set()
        await _settled()
        return first, served

    first, second = asyncio.run(go())
    assert first["rounds"] == _TIMEOUT_ERROR
    assert second["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)
    assert reads.calls == 2


def test_hung_gate_reads_are_capped_and_never_served_as_clean(
    project_root, app, monkeypatch
) -> None:
    """#2576: gate threads are bounded. While ``_MAX_GATE_THREADS`` run, a read of the same
    key waits on them again and a read of a key with none starts nothing: each reports
    unavailable, never rounds. When the threads finish, the next read computes again."""
    reads = _GateReads(monkeypatch)
    hung = reads.hang(1, 2, 3, 4, 5, 6)
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.05)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> tuple[list[dict[str, Any]], dict[str, Any], int, dict[str, Any]]:
        same = [await _aget(app) for _ in range(4)]
        _write(project_root, _state({ROUND1_AT: G2A}))
        other = await _aget(app)
        calls_while_capped = reads.calls
        hung.set()
        await _settled()
        monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", _REAL_READ_S)
        after = await _aget(app)
        return same, other, calls_while_capped, after

    same, other, calls_while_capped, after = asyncio.run(go())
    assert calls_while_capped == 2 == rsi._MAX_GATE_THREADS
    for read in same:
        assert read["rounds"] == _TIMEOUT_ERROR
        assert read["frozen"] is False
    assert other["rounds"] == {"error": "unavailable: 2 gate reads are already running"}
    assert other["thetas"] == other["rounds"]
    assert other["provenance"]["cache_key"] != same[0]["provenance"]["cache_key"]
    assert after["rounds"][0]["crit"] == pytest.approx(G2A_CRIT, abs=1e-9)
    assert reads.calls == 3


def test_the_cap_counts_fresh_gate_threads_too(project_root, app, monkeypatch) -> None:
    """A computation inside its first timeout is a running thread like any other: two keys
    each starting one fill the cap, and a third key is refused."""
    reads = _GateReads(monkeypatch)
    hung = reads.hang(1, 2, 3)
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", _REAL_READ_S)

    async def go() -> dict[str, Any]:
        _write(project_root, _state({ROUND1_AT: PRE_FIX}))
        a = asyncio.ensure_future(_aget(app))
        await _until(lambda: reads.calls == 1)
        _write(project_root, _state({ROUND1_AT: G2A}))
        b = asyncio.ensure_future(_aget(app))
        await _until(lambda: reads.calls == 2)
        _write(project_root, _state({ROUND1_AT: IDENTITY_RULE}))
        third = await _aget(app)
        hung.set()
        await asyncio.gather(a, b)
        await _settled()
        return third

    third = asyncio.run(go())
    assert third["rounds"] == {"error": "unavailable: 2 gate reads are already running"}
    assert reads.calls == 2


def test_a_timed_out_read_is_never_the_last_stable_snapshot(project_root, app, monkeypatch) -> None:
    """With a stable snapshot on record, a read whose new key times out reports the timeout
    for that key: never the snapshot's rounds, and the snapshot stays the earlier one."""
    reads = _GateReads(monkeypatch)
    hung = reads.hang(2)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> tuple[dict[str, Any], dict[str, Any]]:
        good = await _aget(app)
        _write(project_root, _state({ROUND1_AT: G2A}))
        monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.05)
        timed_out = await _aget(app)
        hung.set()
        await _settled()
        return good, timed_out

    good, timed_out = asyncio.run(go())
    assert good["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)
    assert timed_out["rounds"] == _TIMEOUT_ERROR
    assert timed_out["thetas"] == _TIMEOUT_ERROR
    assert timed_out["frozen"] is False
    assert rsi._LAST_STABLE is not None
    assert rsi._LAST_STABLE["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)


@pytest.mark.parametrize("finished_first", [True, False], ids=["finished", "still-hung"])
def test_a_disconnected_read_whose_compute_outlives_the_timeout(
    project_root, app, monkeypatch, finished_first
) -> None:
    """#2576 (3): the client leaves while the gate read runs, and the read outlives its
    timeout. If it has finished by the next read, its result serves that read with no second
    computation (F4); if it is still hung, the next read computes afresh."""
    reads = _GateReads(monkeypatch)
    hung = reads.hang(1)
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.1)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> dict[str, Any]:
        request = asyncio.ensure_future(_aget(app))
        await _until(lambda: reads.calls == 1)
        request.cancel()  # the client disconnects
        with pytest.raises(asyncio.CancelledError):
            await request
        await _until(lambda: not rsi._GATE_CACHE._flights)  # its timeout passed, unawaited
        if finished_first:
            hung.set()
            await _settled()
        monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", _REAL_READ_S)
        nxt = await _aget(app)
        hung.set()
        await _settled()
        return nxt

    nxt = asyncio.run(go())
    assert nxt["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)
    assert reads.calls == (1 if finished_first else 2)


def test_the_reset_drops_a_gate_load_still_in_flight(project_root, app, monkeypatch) -> None:
    """#2576 (1): a gate load pending at ``_reset_rsi_cache`` cannot land in the cache the
    next test reads, nor retire a computation that test started for the same key."""
    reads = _GateReads(monkeypatch)
    old = reads.hang(1)
    new = reads.hang(2)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> tuple[int, int, bool]:
        pending = asyncio.ensure_future(_aget(app))
        await _until(lambda: reads.calls == 1)
        rsi._RUNNING.add(asyncio.get_running_loop().create_future())
        rsi._reset_rsi_cache(acquire_ttl_s=-1)
        running = len(rsi._RUNNING)
        fresh = asyncio.ensure_future(_aget(app))
        await _until(lambda: reads.calls == 2)
        old.set()
        stale = await pending  # the pre-reset load finishes, after the reset
        landed = rsi._GATE_CACHE._cache.get(stale["provenance"]["cache_key"]) is not None
        still_tracked = len(rsi._COMPUTES)
        new.set()
        await fresh
        await _aget(app)
        return running, still_tracked, landed

    running, still_tracked, landed = asyncio.run(go())
    assert running == 0  # nothing a test left running counts against the next one
    assert landed is False  # the pre-reset load did not land in the rebuilt cache
    assert still_tracked == 1  # the post-reset computation was not retired by the old one
    assert reads.calls == 2  # the old load cached nothing; the fresh one served the last read


def test_an_outliving_compute_that_fails_later_logs_nothing(project_root, app, monkeypatch) -> None:
    """A timed-out computation nobody awaits again may fail later and then be let go when
    another key's read sweeps its record; its exception was retrieved, so asyncio never logs
    "Task exception was never retrieved"."""
    import gc

    reads = _GateReads(monkeypatch)
    hung = reads.hang(1)
    reads.raises[1] = RuntimeError("late failure")
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.05)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    logged: list[dict[str, Any]] = []

    async def go() -> tuple[dict[str, Any], int]:
        asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: logged.append(ctx))
        await _aget(app)
        hung.set()
        await _settled()
        _write(project_root, _state({ROUND1_AT: G2A}))
        monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", _REAL_READ_S)
        served = await _aget(app)  # sweeps the other key's finished, failed record
        records = len(rsi._COMPUTES)
        gc.collect()
        await asyncio.sleep(0)
        return served, records

    served, records = asyncio.run(go())
    assert served["rounds"][0]["crit"] == pytest.approx(G2A_CRIT, abs=1e-9)
    assert records == 0
    assert reads.calls == 2
    assert [c.get("message") for c in logged] == []


def test_a_generation_that_failed_after_its_timeout_is_not_served(
    project_root, app, monkeypatch
) -> None:
    """A generation that timed out and then failed is still on its key's record; the next
    read of that key drops it and computes afresh rather than failing with it."""
    reads = _GateReads(monkeypatch)
    hung = reads.hang(1)
    reads.raises[1] = RuntimeError("late failure")
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.05)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> dict[str, Any]:
        await _aget(app)
        hung.set()
        await _settled()
        monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", _REAL_READ_S)
        return await _aget(app)

    served = asyncio.run(go())
    assert served["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)
    assert reads.calls == 2


def test_a_read_keeps_one_deadline_when_a_generation_fails(project_root, app, monkeypatch) -> None:
    """A read waits ``COMPUTE_TIMEOUT_S`` in all: a generation failing part-way through does
    not restart the clock for the ones still running. (Margins: the right answer ends near
    1.0 s, a restarted clock near 1.8 s.)"""
    reads = _GateReads(monkeypatch)
    older = reads.hang(1)
    reads.raises[1] = RuntimeError("late failure")
    newer = reads.hang(2)
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.05)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> tuple[dict[str, Any], float]:
        await _aget(app)
        monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 1.0)
        asyncio.get_running_loop().call_later(0.8, older.set)
        started = time.monotonic()
        read = await _aget(app)
        elapsed = time.monotonic() - started
        newer.set()
        await _settled()
        return read, elapsed

    read, elapsed = asyncio.run(go())
    assert read["rounds"] == {"error": "timeout: the gate read did not finish in 1 s"}
    assert elapsed < 1.5
    assert reads.calls == 2


def test_another_keys_finished_record_is_swept(project_root, app, monkeypatch) -> None:
    """A key's computation that timed out and then finished, unclaimed, is dropped by the
    next read of any other key: records do not pile up as the state moves on."""
    reads = _GateReads(monkeypatch)
    hung = reads.hang(1)
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.05)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> tuple[str, list[str]]:
        first = await _aget(app)
        hung.set()
        await _settled()
        _write(project_root, _state({ROUND1_AT: G2A}))
        monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", _REAL_READ_S)
        # the other key's gate read is held open so its own record is still on file
        other_hung = reads.hang(2)
        pending = asyncio.ensure_future(_aget(app))
        await _until(lambda: reads.calls == 2)
        keys = list(rsi._COMPUTES)
        other_hung.set()
        await pending
        return first["provenance"]["cache_key"], keys

    old_key, keys = asyncio.run(go())
    assert old_key not in keys
    assert len(keys) == 1


def test_a_cancelled_gate_load_leaves_its_running_compute_counted(
    project_root, app, monkeypatch
) -> None:
    """The gate load itself is cancelled (the loop shutting down, say) while its worker runs:
    the worker still counts against ``_MAX_GATE_THREADS``, and the next read starts another
    generation instead of waiting only on it."""
    reads = _GateReads(monkeypatch)
    hung = reads.hang(1)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> tuple[int, dict[str, Any]]:
        pending = asyncio.ensure_future(_aget(app))
        await _until(lambda: reads.calls == 1)
        await _until(lambda: bool(rsi._GATE_CACHE._flights))
        flights = list(rsi._GATE_CACHE._flights.values())
        assert len(flights) == 1
        flights[0].cancel()
        await asyncio.gather(pending, return_exceptions=True)
        running = len(rsi._RUNNING)
        nxt = await _aget(app)
        hung.set()
        await _settled()
        return running, nxt

    running, nxt = asyncio.run(go())
    assert running == 1
    assert nxt["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)
    assert reads.calls == 2


def test_a_computation_from_another_event_loop_is_never_reused(
    project_root, app, monkeypatch
) -> None:
    """A computation is reused only in the event loop that started it: one that timed out and
    then finished in an earlier loop is left alone, and the new loop computes for itself."""
    reads = _GateReads(monkeypatch)
    hung = reads.hang(1)
    monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", 0.05)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def first_loop() -> dict[str, Any]:
        read = await _aget(app)
        hung.set()
        await _settled()
        return read

    async def second_loop() -> dict[str, Any]:
        monkeypatch.setattr(rsi, "COMPUTE_TIMEOUT_S", _REAL_READ_S)
        return await _aget(app)

    first = asyncio.run(first_loop())
    assert len(rsi._COMPUTES) == 1  # the finished computation is still on record
    second = asyncio.run(second_loop())
    assert first["rounds"] == _TIMEOUT_ERROR
    assert second["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)
    assert reads.calls == 2


def test_a_failed_gate_read_is_not_served_again(project_root, app, monkeypatch, caplog) -> None:
    """A computation that raised fails its read with its own exception (the route logs it),
    and is dropped, never re-read: the next read computes afresh."""
    reads = _GateReads(monkeypatch)
    boom = RuntimeError("boom")
    reads.raises[1] = boom
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))

    async def go() -> tuple[dict[str, Any], dict[str, Any]]:
        return await _aget(app), await _aget(app)

    with caplog.at_level("ERROR", logger=rsi.logger.name):
        first, second = asyncio.run(go())
    assert "rounds" not in first
    assert first["error"]
    logged = [r.exc_info[1] for r in caplog.records if r.exc_info]
    assert logged == [boom]
    assert second["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)
    assert reads.calls == 2


def test_a_registry_status_move_invalidates_the_cache(client, project_root, seams) -> None:
    """F6: a flip moves a θ's status, not its digest."""
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    flipped = sorted(PRE_FIX["b_ch"])[0]
    first = {t["digest"]: t["registry_status"] for t in _get(client)["thetas"]}
    assert first[flipped] == "experimental"
    seams["registry"] = _Registry(PRE_FIX["b_ch"], statuses={flipped: "shadow_production"})
    after = {t["digest"]: t["registry_status"] for t in _get(client)["thetas"]}
    assert after[flipped] == "shadow_production"
    assert {s for d, s in after.items() if d != flipped} == {"experimental"}


def test_the_gate_reads_the_registry_rows_the_key_hashed(
    client, project_root, seams, monkeypatch
) -> None:
    """F2: one registry read per acquisition. K, the digests and the statuses come from the
    rows the cache key hashed, never from a second read at compute time. (§9 reads the
    registry in its own section; it is stubbed here so the count is the gate's alone.)"""
    monkeypatch.setattr(rsi, "read_postflip_section", lambda *a: {"state": "stubbed"})
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    d = _get(client)
    assert seams["registry"].reads == 1
    assert d["provenance"]["k"] == 12 and d["provenance"]["n_registry_rows"] == 12


def test_a_digest_less_family_row_invalidates_the_cache(client, project_root, seams) -> None:
    """F6: K counts a family row without a digest on its own; the key covers it."""
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    assert _get(client)["provenance"]["k"] == 12
    registry = _Registry(PRE_FIX["b_ch"])
    plain = registry.list_all
    extra = SimpleNamespace(
        model_id="weather_blend_nodigest",
        domain="weather",
        version=1,
        tags=[wp.FAMILY_TAG],
        metrics={},
        status="experimental",
    )
    registry.list_all = lambda domain=None: [*plain(domain), extra]  # type: ignore[method-assign]
    seams["registry"] = registry
    assert _get(client)["provenance"]["k"] == 13


def test_computed_at_changes_iff_the_gate_sections_were_recomputed(
    client, project_root, seams
) -> None:
    """The page redraws the rounds table on a new ``computed_at``: a cached or frozen read
    keeps it, a new state changes it (the end of a freeze then redraws)."""
    path = _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    first = _get(client)["provenance"]["computed_at"]
    assert _get(client)["provenance"]["computed_at"] == first  # cached
    path.write_text(json.dumps(_state({ROUND1_AT: G2A})))
    seams["runner"] = _runner(
        next_fire=datetime(2026, 10, 19, 6, 50, tzinfo=UTC), service="activating"
    )
    assert _get(client)["provenance"]["computed_at"] == first  # frozen
    seams["runner"] = _runner(next_fire=datetime(2026, 10, 19, 6, 50, tzinfo=UTC))
    assert _get(client)["provenance"]["computed_at"] != first  # recomputed


def test_the_clock_reads_the_timer_draw(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    c = _get(client)["clock"]
    assert c["source"] == "timer" and c["next_round_source"] == "timer draw"
    assert c["next_round"] == "2026-10-12T06:49:40+00:00"
    assert c["straddle"]["last_exit"] == 0 and c["straddle"]["last_exit_meaning"] == "clean"


@pytest.mark.parametrize(
    ("streak", "next_round", "start", "end"),
    [
        # Across the 2026-11-01 DST end: Mon 11-02 02:30-03:00 EST is 07:30-08:00Z.
        (
            0,
            datetime(2026, 10, 19, 6, 50, tzinfo=UTC),
            "2026-11-02T07:30:00+00:00",
            "2026-11-02T08:00:00+00:00",
        ),
        # Still EDT: 02:30-03:00 local is 06:30-07:00Z.
        (
            1,
            datetime(2026, 10, 12, 6, 49, tzinfo=UTC),
            "2026-10-19T06:30:00+00:00",
            "2026-10-19T07:00:00+00:00",
        ),
        (
            0,
            datetime(2026, 10, 12, 6, 49, tzinfo=UTC),
            "2026-10-26T06:30:00+00:00",
            "2026-10-26T07:00:00+00:00",
        ),
        # One round to go: the timer's own draw, no window.
        (2, datetime(2026, 10, 19, 6, 50, tzinfo=UTC), "2026-10-19T06:50:00+00:00", None),
    ],
    ids=["round-2-failed-across-dst", "round-1-passed", "persisted-zero", "one-to-go"],
)
def test_earliest_flip_is_the_timers_window_in_new_york(
    streak: int, next_round: datetime, start: str, end: str | None
) -> None:
    flip = rsi.earliest_flip(streak, 3, next_round)
    assert (flip["status"], flip["at"], flip["window_end"]) == ("projection", start, end)
    assert flip["rounds_needed"] == 3 - streak


def test_earliest_flip_edges() -> None:
    assert rsi.earliest_flip(3, 3, None)["status"] == "streak_complete"
    assert rsi.earliest_flip(0, 3, None) == {
        "at": None,
        "window_end": None,
        "status": "unknown",
        "rounds_needed": 3,
        "detail": "the next round's time is unknown",
    }


def _failing_round_2() -> dict[str, Any]:
    """A round-2 matrix every θ fails: each θ is worse than the incumbent on every event."""
    events, b_ch = [], {d: [] for d in IDENTITY_RULE["b_ch"]}
    for i, (key, b, n) in enumerate(IDENTITY_RULE["events"]):
        day = (datetime.fromisoformat(key.split(":")[2]) + timedelta(days=7)).date().isoformat()
        events.append([f"WX:DAILY_HIGH:{day}:{key.split(':')[3]}", b, n])
        for d in b_ch:
            b_ch[d].append(min(1.0, b + 0.01 * (1 + i % 3)))
    return {"events": events, "b_ch": b_ch}


def test_round_2_failing_resets_every_streak_and_the_flip_moves_to_11_02(
    client, project_root, seams
) -> None:
    """The identity rule passes 9 θ in round 1 (streak 1 → flip 10-19); a round 2 that fails
    every θ resets every streak, so with the next round on 10-19 the earliest flip is the
    11-02 round (07:30-08:00Z, past the DST end). The control is never projected."""
    _write(project_root, _state({ROUND1_AT: IDENTITY_RULE}))
    seams["registry"] = _Registry(IDENTITY_RULE["b_ch"])
    before = {t["digest12"]: t for t in _get(client)["thetas"]}
    assert sorted(d for d, t in before.items() if t["streak"] == 1) == IDENTITY_RULE_PASS
    assert {before[d]["earliest_flip"]["at"] for d in IDENTITY_RULE_PASS} == {
        "2026-10-19T06:30:00+00:00"
    }

    _write(project_root, _state({ROUND1_AT: IDENTITY_RULE, ROUND2_AT: _failing_round_2()}))
    seams["runner"] = _runner(next_fire=datetime(2026, 10, 19, 6, 51, tzinfo=UTC))
    d = _get(client)
    assert [r["round_at"] for r in d["rounds"]] == [ROUND1_AT, ROUND2_AT]
    assert d["rounds"][1]["n_pass"] == 0
    assert {t["streak"] for t in d["thetas"]} == {0}
    flips = {t["digest"]: t["earliest_flip"] for t in d["thetas"]}
    assert flips.pop(IDENTITY)["status"] == "not_eligible"
    assert {(f["at"], f["window_end"]) for f in flips.values()} == {
        ("2026-11-02T07:30:00+00:00", "2026-11-02T08:00:00+00:00")
    }


# ---------------------------------------------------------------- the timeline (F5)


def _tombstone(verdict_id: int, as_of: str) -> tuple:
    """The writer's own refusal tombstone (``WeatherTournament._write_refused_run``)."""
    detail = {"as_of": as_of, "refused": "no_baseline_round", "detail": "no baseline round"}
    return (
        verdict_id,
        "refused:no_baseline_round",
        "object",
        detail,
        {"bar_digest": PROBE.PINNED_BAR_DIGEST},
        "2026-10-12 06:50:02+00",
        f"weekly_run:weather:x:{as_of}:y",
    )


def test_a_refusal_tombstone_is_a_round_in_the_timeline(client, project_root, seams) -> None:
    """Round 1 scored in the state; round 2 exists only as the archive's refusal tombstone.
    It is in the timeline as the latest ATTEMPTED round, round 1 stays the latest SCORED."""
    first = _g2a_round(client, project_root, seams)
    seams["db"] = _Db(
        [_tombstone(782, ROUND2_AT), _run_row(781, ROUND1_AT, _judged_as_current(first))]
    )
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    d = _get(client)
    r1, r2 = d["rounds"]
    assert (r1["round_at"], r1["in_state"], r1["archived"]["state"]) == (
        ROUND1_AT,
        True,
        "archived",
    )
    assert (r2["round_at"], r2["in_state"], r2["n_judged"]) == (ROUND2_AT, False, 0)
    assert r2["archived"] == {
        "verdict_id": 782,
        "reason_code": "refused:no_baseline_round",
        "decided_at": "2026-10-12 06:50:02+00",
        "state": "refused",
        "refused": "no_baseline_round",
    }
    assert {t["current"]["state"] for t in r2["thetas"]} == {"no_record"}
    assert d["timeline"] == {
        "latest_attempted": ROUND2_AT,
        "latest_scored": ROUND1_AT,
        "newest_in_state": ROUND1_AT,
        "newest_in_archive": ROUND2_AT,
        "archive_newer_than_state": True,
    }


def test_the_timeline_without_an_archive_is_the_states(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    assert _get(client)["timeline"] == {
        "latest_attempted": ROUND1_AT,
        "latest_scored": ROUND1_AT,
        "newest_in_state": ROUND1_AT,
        "newest_in_archive": None,
        "archive_newer_than_state": False,
    }


# ---------------------------------------------------------------- redaction (F9), PG guard


def test_an_unreadable_state_leaks_no_path(client, project_root, seams, monkeypatch) -> None:
    def denied(path: Path) -> bytes:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(rsi, "_read_state_bytes", denied)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    res = _get(client)
    body = json.dumps(res)
    assert str(project_root) not in body and "Permission denied" not in body
    assert res["rounds"]["error"].startswith("weather_v3_state: state unreadable (internal error")


def test_free_text_in_an_archive_row_never_reaches_the_page(client, project_root, seams) -> None:
    """Refusal reasons, corrupt shapes and malformed as_of values are logged, not served."""
    first = _g2a_round(client, project_root, seams)
    secret = "PRIVATE-NOTE operator only"
    corrupt = _run_row(781, ROUND1_AT, _judged_as_current(first))
    corrupt[3]["family"][0]["name"] = 7  # a shape problem carrying the row's own text
    corrupt[3]["family"][0]["judged"] = {"note": secret}
    rows = [
        _bad_row(784, "object", {"as_of": f"{secret} 2026", "family": []}),
        (
            783,
            f"refused:{secret}",
            "object",
            {"as_of": ROUND2_AT, "refused": secret},
            {},
            None,
            "k",
        ),
        corrupt,
    ]
    seams["db"] = _Db(rows)
    rsi._reset_rsi_cache(acquire_ttl_s=-1)
    d = _get(client)
    assert secret not in json.dumps(d)
    r1, r2 = d["rounds"]
    assert r1["archived"]["state"] == "corrupt" and r1["archived"]["code"] == "shape_problem"
    assert r2["archived"]["state"] == "refused" and "refused" not in r2["archived"]
    assert r2["archived"]["reason_code"] is None
    assert d["provenance"]["archive_unattributed"] == [
        {"verdict_id": 784, "code": "as_of_not_canonical"}
    ]


def test_an_autocommit_connection_is_refused(client, project_root, seams) -> None:
    """SET TRANSACTION would cover only itself on an autocommit connection: refused, and the
    current column still renders."""
    seams["db"] = _Db([], autocommit=True)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    d = _get(client)
    assert d["rounds"][0]["archived"]["state"] == "error"
    assert d["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)
    assert all(c.log == [] for c in seams["db"].connections)  # not one statement ran


# ---------------------------------------------------------------- SHOULD items


@pytest.mark.parametrize(
    ("unit", "meaning"),
    [
        (_STRADDLE_CLEAN, "clean"),
        ({**_STRADDLE_CLEAN, "ExecMainStatus": "42"}, "detected and paged"),
        (
            {**_STRADDLE_CLEAN, "Result": "exit-code", "ExecMainStatus": "1"},
            "broken (Result=exit-code, exit 1)",
        ),
        # Killed at TimeoutStartSec: the status in the legend, the Result not success.
        (
            {**_STRADDLE_CLEAN, "Result": "timeout", "ExecMainStatus": "0"},
            "broken (Result=timeout, exit 0)",
        ),
        ({**_STRADDLE_CLEAN, "ExecMainStartTimestamp": ""}, "never run"),
        (_NOT_FOUND, "unread"),
    ],
    ids=["clean", "paged", "broken", "timeout-exit-0", "never-run", "not-found"],
)
def test_the_straddle_reads_result_and_start_not_the_status_alone(
    client, project_root, seams, unit, meaning
) -> None:
    """LIVE-3: Result decides success (SuccessExitStatus=0 42); a unit that never started is
    not "clean"."""
    seams["runner"] = _runner(
        next_fire=datetime(2026, 10, 12, 6, 49, 40, tzinfo=UTC), units={rsi.STRADDLE_SERVICE: unit}
    )
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    assert _get(client)["clock"]["straddle"]["last_exit_meaning"] == meaning


def test_a_decided_g6_shows_the_note_not_r2_unmeasured(
    client, project_root, seams, monkeypatch
) -> None:
    """FAITH-3: G2-G5 met leaves r2_unmeasured off-round (only the round reads R2)."""
    real = T.WeatherTournament._paired_verdict

    def g6(self: Any, name: str, spec: Any) -> Any:
        v = real(self, name, spec)
        return dataclasses.replace(v, code=pg.R2_UNMEASURED) if name.endswith("1cdc8ba5c14a") else v

    monkeypatch.setattr(T.WeatherTournament, "_paired_verdict", g6)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    notes = {t["digest12"]: t["code_note"] for t in _get(client)["thetas"]}
    assert notes.pop("1cdc8ba5c14a") == rsi._G6_NOTE
    assert set(notes.values()) == {None}


def test_a_flip_is_projected_only_for_a_theta_that_can_flip(client, project_root, seams) -> None:
    """FAITH-7: the control, an inactive θ and a held shadow tier are labelled, not projected."""
    state = _state({ROUND1_AT: IDENTITY_RULE})
    inactive = _name(IDENTITY_RULE_PASS_DIGESTS[0])
    state["challengers"][inactive]["active"] = False
    _write(project_root, state)
    seams["registry"] = _Registry(IDENTITY_RULE["b_ch"])
    flips = {t["name"]: t["earliest_flip"] for t in _get(client)["thetas"]}
    assert flips[_name(IDENTITY)] == {
        "at": None,
        "status": "not_eligible",
        "detail": "the incumbent's identity copy (control): it cannot beat itself",
    }
    assert flips[inactive]["detail"] == "inactive in the tournament"
    holder = SimpleNamespace(
        model_id="weather_v2_shadow",
        domain="weather",
        version=3,
        tags=[],
        metrics={},
        status="shadow_production",
    )
    registry = _Registry(IDENTITY_RULE["b_ch"])
    plain = registry.list_all
    registry.list_all = lambda domain=None: [*plain(domain), holder]  # type: ignore[method-assign]
    seams["registry"] = registry
    held = {t["earliest_flip"]["detail"] for t in _get(client)["thetas"] if not t["control"]}
    assert held == {
        "inactive in the tournament",
        "withheld: the weather shadow tier is held by weather_v2_shadow",
    }


def test_the_round_summary_names_zero_se_and_mixed_methods() -> None:
    """FAITH-8 and T4, on the summary itself."""
    zero = {"method": "maxstat", "detail": "", "lb_reason": rsi._ZERO_SE_REASON}
    assert rsi._round_summary([zero, zero], [])["crit_reason"] == "no θ is live (zero se)"
    live = {
        "method": "maxstat",
        "detail": "bootstrap-t max-stat over 12 of 12 θ",
        "lb_reason": None,
    }
    bonf = {"method": "bonferroni", "detail": "", "lb_reason": None}
    mixed = rsi._round_summary([live, bonf], [])
    assert (mixed["method"], mixed["methods"]) == ("mixed", ["bonferroni", "maxstat"])
    assert mixed["crit_reason"] == "the gate fell back to Bonferroni: no max-stat crit"


def test_the_gates_detail_carries_the_live_theta_count_the_route_parses(
    project_root, seams
) -> None:
    """n_live is parsed from the gate's own detail: pin that format on the gate itself."""
    _write(project_root, _state({ROUND1_AT: IDENTITY_RULE}))
    judged = _gate_judged(
        project_root, _Registry(IDENTITY_RULE["b_ch"]), IDENTITY_RULE_PASS_DIGESTS[0], ROUND1_AT
    )
    m = rsi._N_LIVE_RE.search(judged.bound.detail)
    assert m is not None and (int(m.group(1)), int(m.group(2))) == (11, 12)


# ---------------------------------------------------------------- §3 re-score status


def _without_identity(matrix: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(matrix)
    del out["b_ch"][IDENTITY]
    return out


def _one_ulp(matrix: dict[str, Any], i: int) -> dict[str, Any]:
    out = copy.deepcopy(matrix)
    out["events"][i][1] = math.nextafter(out["events"][i][1], 1.0)
    return out


def _negative_zero(matrix: dict[str, Any], i: int) -> dict[str, Any]:
    """b_base -0.0 against an identity cell of 0.0: equal as floats, different bits."""
    out = copy.deepcopy(matrix)
    out["b_ch"][IDENTITY][i] = 0.0
    out["events"][i][1] = -0.0
    return out


@pytest.mark.parametrize(
    ("matrix", "events"),
    [
        (IDENTITY_RULE, [30, 30]),
        (PRE_FIX, [19, 30]),
        (G2A, [19, 30]),
        (_without_identity(IDENTITY_RULE), None),
        (_one_ulp(IDENTITY_RULE, 4), [29, 30]),
        (_negative_zero(IDENTITY_RULE, 7), [29, 30]),
    ],
    ids=["identity-rule", "pre-fix", "g2a", "no-identity-row", "one-ulp", "negative-zero"],
)
def test_the_rescore_rule_is_the_runbooks_own_check(
    client, project_root, seams, matrix, events
) -> None:
    """§3 parity: the route's verdict is ``weather_rescore_round._rule_problem`` on the
    persisted matrix, string for string, labelled as inferred from the matrix."""
    _write(project_root, _state({ROUND1_AT: matrix}))
    seams["registry"] = _Registry(matrix["b_ch"])
    (r,) = _get(client)["rounds"]
    rs = r["rescore"]
    expected = RESCORE._rule_problem(matrix, IDENTITY)
    assert rs["why_not"] == expected and rs["under_rule"] is (expected is None)
    assert (rs["rule"], rs["basis"]) == (RESCORE.RULE_IDENTITY_BASELINE, "inferred from the matrix")
    assert rs["identity_events"] == events
    assert rs["identity12"] == IDENTITY[:12]


def test_a_round_without_a_matrix_is_not_under_the_rule(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: IDENTITY_RULE}, matrices=False))
    (r,) = _get(client)["rounds"]
    assert r["rescore"]["why_not"] == RESCORE._rule_problem(None, IDENTITY) == "no valid matrix"
    assert r["rescore"]["identity_events"] is None and r["rescore"]["identity_in_max"] is None


@pytest.mark.parametrize(
    ("matrix", "copies", "status", "rerun"),
    [
        (IDENTITY_RULE, 1, "under the identity-baseline rule as recorded", False),
        (IDENTITY_RULE, 2, "re-run; under the identity-baseline rule", True),
        (PRE_FIX, 1, "re-score pending: not under the identity-baseline rule", False),
        (
            PRE_FIX,
            2,
            "re-score pending: not under the identity-baseline rule (re-run under another rule)",
            True,
        ),
    ],
    ids=["rule-as-recorded", "rule-rerun", "pre-fix", "pre-fix-rerun"],
)
def test_the_rescore_status_reads_the_rule_and_the_raw_records(
    client, project_root, seams, matrix, copies, status, rerun
) -> None:
    """Under the rule is not re-scored: re-runs come from the raw records at the round (a
    re-run APPENDS), never from where a backup file sits."""
    _write(project_root, _state({ROUND1_AT: matrix}, copies=copies))
    seams["registry"] = _Registry(matrix["b_ch"])
    rs = _get(client)["rounds"][0]["rescore"]
    assert (rs["status"], rs["rerun"]) == (status, rerun)
    assert rs["records_at_round"] == {"challengers": 13, "min": copies, "max": copies}


@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        ("window=[2026-09-28,2026-10-05) missing_leg_events=3 n=30", 3),
        ("window=[2026-09-28,2026-10-05) n=30", "absent"),
        (None, "absent"),
    ],
    ids=["token", "no-token", "no-notes"],
)
def test_the_baseline_missing_leg_token_is_absent_never_zero(
    client, project_root, seams, notes, expected
) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}, baseline_notes=notes))
    assert _get(client)["rounds"][0]["rescore"]["baseline_missing_leg_events"] == expected


@pytest.mark.parametrize(
    ("matrix", "in_max"), [(IDENTITY_RULE, False), (PRE_FIX, True)], ids=["rule", "pre-fix"]
)
def test_the_identity_in_the_max_is_the_gates_zero_se_exclusion(
    client, project_root, seams, matrix, in_max
) -> None:
    _write(project_root, _state({ROUND1_AT: matrix}))
    seams["registry"] = _Registry(matrix["b_ch"])
    (r,) = _get(client)["rounds"]
    assert r["rescore"]["identity_in_max"] is in_max
    assert r["n_live"] == (11 if not in_max else 12)


def test_the_approved_constants_flag_reads_the_runbooks_table(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: IDENTITY_RULE, ROUND2_AT: _failing_round_2()}))
    seams["registry"] = _Registry(IDENTITY_RULE["b_ch"])
    flags = [r["rescore"]["approved_constants"] for r in _get(client)["rounds"]]
    assert flags == [ROUND1_AT in RESCORE.APPROVED_CHANGES, ROUND2_AT in RESCORE.APPROVED_CHANGES]
    assert flags == [True, False]


@pytest.mark.parametrize(
    ("round1", "pending", "next_in_line"),
    [
        # Round 1 under the rule: round 2 is the one pending, and next (oldest first).
        (IDENTITY_RULE, [False, True], [False, True]),
        # Round 1 still pre-fix: both pending, only round 1 is next.
        (PRE_FIX, [True, True], [True, False]),
    ],
    ids=["round-1-done", "round-1-pending"],
)
def test_a_round_not_under_the_rule_is_a_pending_rescore_oldest_first(
    client, project_root, seams, round1, pending, next_in_line
) -> None:
    """LIVE-1: the pre-rule crit is marked pending; the next one to re-score follows the
    runbook's oldest-first rule (``approved_rule``) and needs the identity row."""
    _write(project_root, _state({ROUND1_AT: round1, ROUND2_AT: _failing_round_2()}))
    seams["registry"] = _Registry(round1["b_ch"])
    rounds = _get(client)["rounds"]
    assert [r["rescore"]["pending"] for r in rounds] == pending
    assert [r["rescore"]["next_in_line"] for r in rounds] == next_in_line
    assert all(r["rescore"]["pending"] is (not r["rescore"]["under_rule"]) for r in rounds)


def test_a_pending_round_without_the_identity_row_is_not_next(client, project_root, seams) -> None:
    """``approved_rule`` refuses a matrix with no identity row: it is never next in line, and
    the server says why (the page renders this reason, never a guess)."""
    _write(project_root, _state({ROUND1_AT: _without_identity(PRE_FIX)}))
    (r,) = _get(client)["rounds"]
    rs = r["rescore"]
    assert (rs["pending"], rs["next_in_line"], rs["next_reason"]) == (
        True,
        False,
        "no_identity_row",
    )


@pytest.mark.parametrize(
    ("rounds", "reasons"),
    [
        ({ROUND1_AT: PRE_FIX, ROUND2_AT: _failing_round_2()}, [None, "older_pending"]),
        ({ROUND1_AT: IDENTITY_RULE, ROUND2_AT: _failing_round_2()}, [None, None]),
    ],
    ids=["round-1-pending", "round-1-done"],
)
def test_the_next_reason_is_the_servers(client, project_root, seams, rounds, reasons) -> None:
    _write(project_root, _state(rounds))
    seams["registry"] = _Registry(next(iter(rounds.values()))["b_ch"])
    assert [r["rescore"]["next_reason"] for r in _get(client)["rounds"]] == reasons


def test_a_round_without_a_matrix_is_not_next_for_lack_of_one(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}, matrices=False))
    assert _get(client)["rounds"][0]["rescore"]["next_reason"] == "no_valid_matrix"


def test_a_rescore_failure_leaves_the_round_standing(
    client, project_root, seams, monkeypatch
) -> None:
    """Fail CLOSED: with the status unreadable, rule compliance is not established, so the
    round reads as a pending re-score (the page marks its crit)."""

    def broken() -> Any:
        raise RuntimeError("the runbook script is unreadable")

    monkeypatch.setattr(rsi, "_rescore_script", broken)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    (r,) = _get(client)["rounds"]
    assert r["rescore"]["error"].startswith("internal error")
    assert (r["rescore"]["under_rule"], r["rescore"]["pending"]) == (None, True)
    assert (r["rescore"]["next_in_line"], r["rescore"]["next_reason"]) == (
        False,
        "status_unavailable",
    )
    assert r["rescore"]["status"] == "re-score pending / status unavailable"
    assert r["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)


def test_the_route_loads_the_committed_runbook() -> None:
    assert Path(rsi._rescore_script().__file__) == REPO / "scripts" / "weather_rescore_round.py"


# ---------------------------------------------------------------- §7 books and kill switch


def _ks_block(*, peak: int, current: int) -> dict[str, Any]:
    """A checkpoint's kill_switch block, written by the writer's own code
    (``KillSwitch.snapshot_state``) after two equity updates; no bus, no audit trail."""
    from sibyl.risk.kill_switch import KillSwitch

    ks = KillSwitch(100_000, rsi.kill_switch_config(_book_cfg("x").risk), domain="weather")
    ks.update_equity(peak)
    ks.update_equity(current)
    return ks.snapshot_state()


def _checkpoint(project_root: Path, book: str, block: dict[str, Any] | None) -> Path:
    path = project_root / CHECKPOINTS[book]
    body: dict[str, Any] = {"drawdown": {"max_drawdown_pct": 0.1429}}
    if block is not None:
        body["kill_switch"] = block
    path.write_text(json.dumps(body))
    return path


def _books(d: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {b["name"]: b for b in d["books"]["books"]}


def test_the_books_are_r3s_own_table(client, project_root, seams) -> None:
    """Books come from ``check_r3.BOOKS`` (the configs the units run); each unit name is the
    one the restate script declares for the same book."""
    restate = _load_script("restate_paper_books_from_venue", "_test_rsi_restate")
    declared = {b.name: b for b in restate.BOOKS}
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    books = _get(client)["books"]
    assert [b["name"] for b in books["books"]] == [b.name for b in R3.BOOKS]
    for row, book in zip(books["books"], R3.BOOKS, strict=True):
        assert row["config"] == Path(book.config).name  # a logical id, never the path
        assert book.config == declared[book.name].config
        assert row["unit"] == declared[book.name].unit
    assert books["source"] == "scripts/check_r3.py BOOKS"


@pytest.mark.parametrize(
    ("peak", "current", "triggered", "reason"),
    [(120_000, 101_000, True, "drawdown"), (101_000, 100_500, False, None)],
    ids=["tripped", "clean"],
)
def test_the_kill_switch_is_the_restored_switch_keyed_on_triggered(
    client, project_root, seams, peak, current, triggered, reason
) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    block = _ks_block(peak=peak, current=current)
    assert block["triggered"] is triggered  # the writer's own verdict
    _checkpoint(project_root, "paper-weather", block)
    ks = _books(_get(client))["paper-weather"]["kill_switch"]
    assert (ks["triggered"], ks["reason"]) == (triggered, reason)
    assert ks["drawdown_pct"] == pytest.approx((peak - current) / peak, abs=1e-12)
    assert (ks["drawdown_limit"], ks["daily_loss_limit"]) == (0.15, 0.10)
    assert (ks["peak_equity_cents"], ks["current_equity_cents"]) == (peak, current)
    assert "max_drawdown_pct" not in json.dumps(ks)  # the historic max is never shown


def test_a_tripped_key_is_not_a_trip(client, project_root, seams) -> None:
    """Must-fail control: the checkpoint's key is ``triggered``; a stray ``tripped`` (the
    key a v1.0 reader looks for) does not make a book read as tripped."""
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    block = {**_ks_block(peak=101_000, current=100_500), "tripped": True}
    _checkpoint(project_root, "paper-weather", block)
    assert _books(_get(client))["paper-weather"]["kill_switch"]["triggered"] is False


@pytest.mark.parametrize("day_basis", [None, "KALSHI_ET", "INTERNAL_UTC"])
def test_the_kill_switch_is_built_as_the_factory_builds_it(day_basis) -> None:
    from sibyl.cli.factory import create_risk_manager

    cfg = _book_cfg(
        "x",
        max_daily_loss_pct=0.07,
        max_consecutive_errors=4,
        rolling_realized_loss_enabled=True,
        rolling_realized_loss_window_days=3,
        max_rolling_realized_loss_pct=0.05,
        day_basis=day_basis,
    )
    factory_ks = create_risk_manager(cfg, domain="weather")[0].kill_switch
    mine = rsi.restored_kill_switch(_ks_block(peak=101_000, current=100_500), cfg.risk)
    assert rsi.kill_switch_config(cfg.risk) == factory_ks.config == mine.config
    assert mine._basis == factory_ks._basis


def test_a_missing_checkpoint_fails_its_book_alone(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    _checkpoint(project_root, "paper-weather", _ks_block(peak=101_000, current=100_500))
    d = _get(client)
    books = _books(d)
    assert books["paper-weather"]["kill_switch"]["triggered"] is False
    assert books["paper-weather-ensemble"]["kill_switch"]["error"].startswith("checkpoint missing")
    assert d["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)


def test_a_checkpoint_without_a_kill_switch_block_says_so(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    _checkpoint(project_root, "paper-weather", None)
    ks = _books(_get(client))["paper-weather"]["kill_switch"]
    assert ks == {"error": "the checkpoint has no kill_switch block"}


def test_a_checkpoint_is_restored_once_per_write(client, project_root, seams, monkeypatch) -> None:
    """A triggered restore logs a WARNING: it runs once per checkpoint write, not per poll."""
    calls: list[str] = []
    real = rsi.restored_kill_switch

    def counting(block: dict[str, Any], risk: Any) -> Any:
        calls.append("restore")
        return real(block, risk)

    monkeypatch.setattr(rsi, "restored_kill_switch", counting)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    path = _checkpoint(project_root, "paper-weather", _ks_block(peak=120_000, current=101_000))
    _get(client)
    _get(client)
    assert len(calls) == 1
    path.write_text(json.dumps({"kill_switch": _ks_block(peak=101_000, current=100_500)}))
    assert _books(_get(client))["paper-weather"]["kill_switch"]["triggered"] is False
    assert len(calls) == 2


def test_each_book_reads_its_unit_with_load_state(client, project_root, seams) -> None:
    """LoadState is read beside ActiveState: a unit the manager does not have answers
    inactive/dead like a stopped one."""
    seams["runner"] = _runner(
        next_fire=datetime(2026, 10, 12, 6, 49, 40, tzinfo=UTC),
        units={
            "sibyl-paper-weather.service": {
                "LoadState": "loaded",
                "ActiveState": "active",
                "SubState": "running",
                "MainPID": "4242",
            }
        },
    )
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    books = _books(_get(client))
    assert books["paper-weather"]["unit_state"] == {
        "LoadState": "loaded",
        "ActiveState": "active",
        "SubState": "running",
        "MainPID": "4242",
    }
    ensemble = books["paper-weather-ensemble"]["unit_state"]
    assert ensemble["LoadState"] == "not-found" and ensemble["unread"] == ["MainPID"]


def _trip_db(n_total: int) -> _Db:
    payload = {
        "reason": "drawdown",
        "value": 0.1767,
        "threshold": 0.15,
        "equity_at_trigger_cents": 75_455,
        "peak_equity_cents": 91_682,
        "positions_open": 3,
        "orders_open": 0,
    }
    at = datetime(2026, 10, 4, 11, 33, 14, tzinfo=UTC)
    return _Db(scripted=[("count(*)", [(n_total,)]), ("FROM sibyl_events", [(at, payload)])])


def test_the_trip_history_is_read_read_only_and_names_no_book(client, project_root, seams) -> None:
    seams["ops_db"] = _trip_db(3)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    trips = _get(client)["books"]["last_trips"]
    assert trips["n_trips"] == 3 and trips["attribution"].startswith("weather (either book)")
    (trip,) = trips["trips"]
    assert trip == {
        "at": "2026-10-04T11:33:14+00:00",
        "reason": "drawdown",
        "value": 0.1767,
        "threshold": 0.15,
    }
    conn = seams["ops_db"].connection_running("SELECT created_at, payload FROM sibyl_events")
    assert conn.log[:2] == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = 10000"]
    assert "channel = 'kill_switch'" in conn.log[2] and "event_type = 'trip'" in conn.log[2]
    assert conn.params[2] == ("weather", rsi._TRIPS_LIMIT)


def test_the_ops_sections_are_read_once_per_ttl_for_every_caller(
    project_root, seams, monkeypatch
) -> None:
    """F3's cost rule for the operational sections: units, checkpoints and PG are read once
    per TTL however many callers ask (the ANALYST key is held by MCP agents)."""
    calls: list[str] = []
    real = rsi.read_books_section

    def counting(*args: Any) -> Any:
        calls.append("books")
        return real(*args)

    monkeypatch.setattr(rsi, "read_books_section", counting)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    rsi._reset_rsi_cache()  # the real TTL

    async def many() -> None:
        await asyncio.gather(*(rsi.build_rsi_weather(project_root) for _ in range(3)))
        await rsi.build_rsi_weather(project_root)

    asyncio.run(many())
    assert calls == ["books"]
    rsi._reset_rsi_cache(acquire_ttl_s=-1)


def test_pg_unreachable_hides_only_the_trip_history(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    _checkpoint(project_root, "paper-weather", _ks_block(peak=101_000, current=100_500))
    books = _get(client)["books"]
    assert books["last_trips"] == {"error": "PG unreachable: the trip history is not shown"}
    assert _books({"books": books})["paper-weather"]["kill_switch"]["triggered"] is False


# ---------------------------------------------------------------- §7b incidents


def _incident_row(i: int, event_type: str, matched_by: str, severity: str = "warning") -> tuple:
    seen = datetime(2026, 10, 8, 23, 42, i, tzinfo=UTC)
    return (
        i,
        event_type,
        None,
        None,
        severity,
        "open",
        seen,
        seen,
        1,
        False,
        f"message {i}",
        "weather_straddle" if matched_by == "straddle" else None,
        matched_by,
    )


def test_incidents_are_read_read_only_with_their_match_and_denominator(
    client, project_root, seams
) -> None:
    """The SQL's logic runs on real PG in tests/integration/test_portal_rsi_sql_pg.py; here,
    the route's handling: read-only, labelled rows, X of N, the straddle probe tag."""
    rows = [_incident_row(1, "system", "straddle", "critical"), _incident_row(2, "x", "domain")]
    seams["ops_db"] = _Db(scripted=[("count(*) FILTER", [(2, 7)]), ("FROM incidents", rows)])
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    inc = _get(client)["incidents"]
    assert (inc["n_weather"], inc["n_active"]) == (2, 7)
    first = inc["incidents"][0]
    assert (first["id"], first["event_type"], first["matched_by"], first["probe"]) == (
        1,
        "system",
        "straddle",
        "weather_straddle",
    )
    assert first["last_seen_at"] == "2026-10-08T23:42:01+00:00"
    conn = seams["ops_db"].connection_running("SELECT id, event_type")
    assert conn.log[:2] == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = 10000"]
    assert "payload->'details'->>'probe' = ANY(%(probes)s)" in conn.log[2]
    assert "weather_straddle" in conn.params[2]["probes"]


def test_an_incidents_free_text_is_redacted_in_the_response(client, project_root, seams) -> None:
    """Every field is allowlisted: the message is redacted (paths, URLs, credentials, opaque
    tokens), and the entity, signature and payload are never served, displayed or not."""
    sentinels = [
        "/home/sibyl/sibyl/data/paper_state_weather_v2.json",
        "https://hooks.slack.com/services/T000/B000/SENTINEL",
        "api_key=SENTINEL-SECRET-1",
        "xoxb-1111-2222-SENTINEL",
        "c37751ce9cb79768fef3ac11aa89ec61264e070bcba3295d701b96c649c0f249",
        "acct-SENTINEL-778899",
    ]
    message = (
        f"weather book down: read {sentinels[0]} failed, see {sentinels[1]} with {sentinels[2]}"
        f" {sentinels[3]} sha {sentinels[4]}"
    )
    row = list(_incident_row(1, "paper_daemon_down", "message_text", "critical"))
    row[3] = sentinels[5]  # entity
    row[10] = message
    row[4] = "critical; DROP TABLE"  # not a bounded code: never echoed
    seams["ops_db"] = _Db(
        scripted=[("count(*) FILTER", [(1, 3)]), ("FROM incidents", [tuple(row)])]
    )
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    res = _get(client)
    body = json.dumps(res)
    for s in sentinels:
        assert s not in body, s
    (inc,) = res["incidents"]["incidents"]
    assert "entity" not in inc and inc["severity"] is None
    assert inc["message"].startswith("weather book down: read <path> failed, see <url> with")
    assert "<redacted>" in inc["message"]


#: The delta reads' leaks (tau, 2a00baad7 and 2f2fa9b9e): each input, and its secret.
_LEAKS = [
    ("KALSHI_API_KEY=abcd1234 rejected", "abcd1234"),
    ("SIBYL_SLACK_TOKEN=xyz987", "xyz987"),
    ("Authorization: Bearer eyJhbGciOi.abc.def", "eyJhbGciOi"),
    ("postgresql://sibyl:hunter2@127.0.0.1:5432/sibyl", "hunter2"),
    ("ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8", "A1b2C3d4E5f6"),
    ("tokens=abc123", "abc123"),
    ("secret_key: abc123", "abc123"),
    # The second delta read: a quote between the key and its separator (reprs, JSON).
    ("bad config {'api_key': 'abc123xyz'}", "abc123xyz"),
    ('{"password": "hunter2"}', "hunter2"),
]


@pytest.mark.parametrize(("text", "secret"), _LEAKS, ids=[s for _, s in _LEAKS])
def test_a_credential_in_an_incident_message_never_reaches_the_response(
    client, project_root, seams, text, secret
) -> None:
    row = list(_incident_row(1, "system", "probe"))
    row[10] = f"weather probe failed: {text} (retrying)"
    seams["ops_db"] = _Db(
        scripted=[("count(*) FILTER", [(1, 1)]), ("FROM incidents", [tuple(row)])]
    )
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    res = _get(client)
    assert secret not in json.dumps(res)
    (inc,) = res["incidents"]["incidents"]
    assert inc["message"].startswith("weather probe failed: ")
    assert "<redacted>" in inc["message"] or "<url>" in inc["message"]
    assert inc["message"].endswith("(retrying)")
    assert set(inc) == {
        "id",
        "event_type",
        "domain",
        "severity",
        "state",
        "first_seen_at",
        "last_seen_at",
        "occurrence_count",
        "closing",
        "message",
        "probe",
        "matched_by",
    }


def test_the_redactor_keeps_unit_names_and_tickers() -> None:
    text = "Paper daemon(s) not active: sibyl-paper-weather-ensemble=failed KXHIGHNY-26OCT09-B75.5"
    assert rsi._redact(text) == text
    plain = "monkey=1 turkey: 2 the key round is next; task-1234 failed"
    assert rsi._redact(plain) == plain  # a credential word inside a word is not a key


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("SLACK_TOKEN_V2=zzz999 rotated", "<redacted> rotated"),  # a _suffix after the word
        ("ACCESS_KEYS: k1,k2 listed", "<redacted> listed"),  # a plural
        ("ssh mongodb+srv://u:p@db/x failed", "ssh <url> failed"),  # a scheme with +
        ("sk-abcdefgh12345678 revoked", "<redacted> revoked"),
        ("github_pat_11ABCDEFG_xyz revoked", "<redacted> revoked"),
        ("Basic dXNlcjpwYXNz= sent", "<redacted> sent"),
        ("key AKIAIOSFODNN7EXAMPLE leaked", "key <redacted> leaked"),  # an AWS key id
    ],
    ids=["suffix", "plural", "scheme-plus", "sk", "github-pat", "basic", "aws"],
)
def test_each_redaction_arm(text: str, expected: str) -> None:
    assert rsi._redact(text) == expected
    assert rsi._redact("x" * 400).endswith("…") and len(rsi._redact("x" * 400) or "") == 300


def test_pg_unreachable_hides_only_the_incidents(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    d = _get(client)
    assert d["incidents"] == {"error": "PG unreachable: incidents are not shown"}
    assert d["rounds"][0]["crit"] == pytest.approx(PRE_FIX_CRIT, abs=1e-9)


# ---------------------------------------------------------------- §8 recorders

_RECORDER_TRIPPED = {
    "LoadState": "loaded",
    "ActiveState": "failed",
    "SubState": "failed",
    "Result": "exit-code",
    "NRestarts": "0",
    "ExecMainStatus": "3",
    "MainPID": "0",
    "ExecMainStartTimestamp": "Thu 2026-10-08 13:17:02 EDT",
}
_CAPTURE_SKIPPED = {**_RECORDER_TRIPPED, "ActiveState": "inactive", "ExecMainStatus": "7"}
_RECORDER_RUNNING = {
    **_RECORDER_TRIPPED,
    "ActiveState": "active",
    "SubState": "running",
    "Result": "success",
    "ExecMainStatus": "0",
    "MainPID": "4242",
}


def _recorders(client: Any, seams: dict[str, Any], units: dict[str, dict[str, str]]) -> Any:
    seams["runner"] = _runner(next_fire=datetime(2026, 10, 12, 6, 49, 40, tzinfo=UTC), units=units)
    return _get(client)["recorders"]


def test_the_recorders_are_v4_and_read_in_their_own_legends(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    rec = _recorders(
        client,
        seams,
        {rsi.RECORDER_UNIT: _RECORDER_TRIPPED, rsi.CAPTURE_UNIT: _CAPTURE_SKIPPED},
    )
    assert rec["label"] == "v4, not on the v1.1.1 path"
    assert rec["recorder"]["last_exit_meaning"] == rsi._RECORDER_EXIT[3]
    assert "own venue" in rec["recorder"]["last_exit_meaning"]
    assert rec["capture"]["last_exit_meaning"] == "skipped (NWS timeouts)"
    assert rec["recorder"]["state"]["MainPID"] == "0"


@pytest.mark.parametrize(
    ("unit", "meaning"),
    [
        (_RECORDER_RUNNING, "running (pid 4242)"),
        ({**_RECORDER_RUNNING, "ActiveState": "activating", "MainPID": "0"}, "running"),
        (
            {
                **_RECORDER_TRIPPED,
                "ActiveState": "activating",
                "SubState": "auto-restart",
                "ExecMainStatus": "1",
            },
            "restarting after: crashed or the final write failed; restarts after 120 s",
        ),
    ],
    ids=["running", "starting", "auto-restart"],
)
def test_a_run_in_progress_is_running_not_an_exit(
    client, project_root, seams, unit, meaning
) -> None:
    """The state and the pid are read before the legend: a live run's ExecMainStatus (0 while
    it runs) is not an exit."""
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    assert (
        _recorders(client, seams, {rsi.RECORDER_UNIT: unit})["recorder"]["last_exit_meaning"]
        == meaning
    )


@pytest.mark.parametrize(
    ("unit", "meaning"),
    [
        (None, "not loaded (not-found)"),
        ({**_RECORDER_TRIPPED, "ExecMainStartTimestamp": ""}, "never run"),
        ({**_RECORDER_TRIPPED, "ExecMainStatus": "9"}, "unknown exit 9"),
    ],
    ids=["not-found", "never-run", "unknown-exit"],
)
def test_a_recorder_that_is_absent_or_never_ran_is_not_clean(
    client, project_root, seams, unit, meaning
) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    units = {} if unit is None else {rsi.RECORDER_UNIT: unit}
    assert _recorders(client, seams, units)["recorder"]["last_exit_meaning"] == meaning


def _recorder_engine() -> Any:
    """The recorder engine (pyarrow, cryptography): imported by the test, never by the route."""
    from sibyl.research.weather_v4 import book_recorder

    return book_recorder


def test_the_legends_are_the_units_own(project_root) -> None:
    """The recorder's unit keeps 2 and every stop code down (RestartPreventExitStatus), the
    recorder script's and the capture script's docstrings list their exit codes: the route's
    legends are those, no more and no fewer (review fold F3: 5 and 7 once read "unknown")."""
    br = _recorder_engine()
    unit = (REPO / "deploy/systemd-user/sibyl-v4-kalshi-book-recorder.service").read_text()
    (line,) = [ln for ln in unit.splitlines() if ln.startswith("RestartPreventExitStatus=")]
    kept = {int(c) for c in line.split("=", 1)[1].split()}
    assert kept == {2} | set(br.STOP_EXIT_CODES)
    assert set(rsi._RECORDER_EXIT) == {0, 1, 2} | set(br.STOP_EXIT_CODES) == set(range(8))
    rec = (REPO / "scripts/weather_v4_book_recorder.py").read_text()
    listed = rec[rec.index("Exit codes:") : rec.index('"""', rec.index("Exit codes:"))]
    assert {int(c) for c in re.findall(r"^- (\d+): ", listed, re.M)} == set(rsi._RECORDER_EXIT)
    assert "not restarted" in rsi._RECORDER_EXIT[2]
    # each stop's meaning names its class (book_recorder's StopForGood family)
    for cls, word in (
        (br.OwnVenueStop, "own venue"),
        (br.ByteCapReached, "byte cap"),
        (br.PeerYield, "peer"),
        (br.PartitionStop, "partition"),
        (br.StopForGood, "limit"),
    ):
        assert word in rsi._RECORDER_EXIT[cls.exit_code], (cls.__name__, word)
    assert "trip file" in rsi._RECORDER_EXIT[br.PeerYield.exit_code]
    assert "capture blocks" in rsi._RECORDER_EXIT[3]
    assert all("capture blocks" not in v for k, v in rsi._RECORDER_EXIT.items() if k != 3)
    script = (REPO / "scripts/weather_v4_capture.py").read_text()
    listed = script[script.index("Exit codes:") : script.index('"""', script.index("Exit codes:"))]
    assert {int(c) for c in re.findall(r"^- (\d+): ", listed, re.M)} == set(rsi._CAPTURE_EXIT)
    assert re.search(r"^SKIP_EXIT = 7$", script, re.M) and "skipped" in rsi._CAPTURE_EXIT[7]
    assert re.search(r"^REFUSE_EXIT = 8$", script, re.M) and "refused" in rsi._CAPTURE_EXIT[8]


@pytest.mark.parametrize("code", [3, 4, 5, 6, 7])
def test_every_recorder_stop_code_reads_in_the_legend(client, project_root, seams, code) -> None:
    """Review fold F3: a recorder down at any stop code reads its meaning, never "unknown"."""
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    unit = {**_RECORDER_TRIPPED, "ExecMainStatus": str(code)}
    meaning = _recorders(client, seams, {rsi.RECORDER_UNIT: unit})["recorder"]["last_exit_meaning"]
    assert meaning == rsi._RECORDER_EXIT[code] and "unknown" not in meaning


def _recorder_file(folder: Path, name: str, age_s: float) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"PAR1")
    stamp = time.time() - age_s
    os.utime(path, (stamp, stamp))


def test_the_recorders_files_say_who_wrote_today_and_how_fresh(client, project_root, seams) -> None:
    """Today's folder is the writer's own civil_day(…, INTERNAL_UTC); a file's pid says
    which process wrote it (X of N by the running MainPID)."""
    from sibyl.civil import Basis, civil_day

    today = civil_day(datetime.now(UTC), Basis.INTERNAL_UTC).isoformat()
    folder = project_root / "data/v4_forward/kalshi_book" / today
    _recorder_file(folder, "010203_4242_1.parquet", 600)
    _recorder_file(folder, "010503_4242_2.parquet", 120)
    _recorder_file(folder, "011003_999_3.parquet", 300)
    _recorder_file(folder, ".011503_4242_4.parquet.tmp", 10)  # a temp file is not a file
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    files = _recorders(client, seams, {rsi.RECORDER_UNIT: _RECORDER_RUNNING})["recorder"]["files"]
    assert (files["today"], files["files_today"], files["by_running_pid"]) == (today, 3, [2, 3])
    assert 100 <= files["newest_age_s"] < 200 and files["stale"] is False
    for p in folder.iterdir():
        os.utime(p, (time.time() - 3600, time.time() - 3600))
    stale = _recorders(client, seams, {rsi.RECORDER_UNIT: _RECORDER_RUNNING})["recorder"]["files"]
    assert stale["stale"] is True and stale["stale_after_s"] == 900


def test_the_capture_latch_shows_its_stamp_never_its_text(client, project_root, seams) -> None:
    base = project_root / "data/v4_forward/capture"
    base.mkdir(parents=True)
    secret = "https://private.example/key=SECRET"
    (base / "STOPPED").write_text(f"20261008T171702Z stopped: non-200 from {secret}\n")
    (base / "state.json").write_text(json.dumps({"last_end": "2026-10-07", "win0": "2026-10-02"}))
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    rec = _recorders(client, seams, {})
    assert rec["capture"]["files"] == {
        "stopped": True,
        "stopped_lines": 1,
        "stopped_last_stamp": "20261008T171702Z",
        "last_end": "2026-10-07",
    }
    assert secret not in json.dumps(rec)


def test_missing_recorder_folders_are_named_not_raised(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    rec = _recorders(client, seams, {})
    assert rec["recorder"]["files"] == {"error": "the recorder's directory is missing"}
    assert rec["capture"]["files"] == {"error": "the capture directory is missing"}


def test_the_capture_files_are_read_within_a_byte_cap(client, project_root, seams) -> None:
    """STOPPED is append-only: only its tail is read (the line count is then unknown, the
    newest stamp is not); an oversized state.json is not parsed."""
    base = project_root / "data/v4_forward/capture"
    base.mkdir(parents=True)
    lines = [f"20261008T17{i % 60:02d}02Z stopped: a reason {i}" for i in range(4000)]
    lines.append("20261009T171702Z stopped: the newest")
    (base / "STOPPED").write_text("\n".join(lines) + "\n")
    (base / "state.json").write_text(json.dumps({"last_end": "2026-10-07", "pad": "x" * 70_000}))
    assert (base / "STOPPED").stat().st_size > rsi._READ_CAP
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    files = _recorders(client, seams, {})["capture"]["files"]
    assert files == {
        "stopped": True,
        "stopped_lines": None,
        "stopped_last_stamp": "20261009T171702Z",
        "last_end": None,
    }


# ---------------------------------------------------------------- PG thread safety


class _OverlapProbeDb(_Db):
    """A PG fake that measures how many transactions are open at once (each held briefly)."""

    def __init__(self) -> None:
        super().__init__()
        self.active = self.peak = self.opened = 0
        self.guard = threading.Lock()

    def get_connection(self) -> Any:
        conn = super().get_connection()
        db = self

        class Held:
            def __enter__(self) -> Any:
                with db.guard:
                    db.active += 1
                    db.opened += 1
                    db.peak = max(db.peak, db.active)
                time.sleep(0.05)
                return conn

            def __exit__(self, *a: Any) -> None:
                with db.guard:
                    db.active -= 1

        return Held()


def test_the_sections_never_use_pg_at_once(client, project_root, seams) -> None:
    """The trips, incidents and look-1 sections run in worker threads at the same time: the
    route's PG lock opens one transaction at a time (each on its own pooled connection)."""
    db = _OverlapProbeDb()
    seams["db"] = seams["ops_db"] = db
    market = next(d for d in PRE_FIX["b_ch"] if d.startswith("1cdc8ba5c14a"))
    seams["registry"] = _Registry(PRE_FIX["b_ch"], statuses={market: "shadow_production"})
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    d = _get(client)
    assert d["postflip"]["holders"][0]["look1"] == {"state": "absent"}
    assert db.opened >= 5 and db.peak == 1


# ---------------------------------------------------------------- §9 after the flip

#: A fixed clock 4 days after round 1 (inside Layer 0's 8-day freshness), and one 15 days after.
FRESH = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)
STALE = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


def _flipped(tier: str = "shadow_production") -> tuple[_Registry, str]:
    market = next(d for d in PRE_FIX["b_ch"] if d.startswith("1cdc8ba5c14a"))
    return _Registry(PRE_FIX["b_ch"], statuses={market: tier}), market


def test_the_section_is_collapsed_while_no_theta_holds_a_flip_tier(
    client, project_root, seams
) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    assert _get(client)["postflip"] == {
        "state": "collapsed",
        "reason": "no weather θ is shadow_production or paper_active today",
        "n_family": 12,
    }


def test_a_registry_fault_is_an_error_never_collapsed(client, project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    seams["registry"] = _Registry(PRE_FIX["b_ch"], broken=True)
    post = _get(client)["postflip"]
    assert set(post) == {"error"} and post["error"].startswith("internal error")


def test_a_shadow_theta_shows_the_canarys_own_layer0_and_its_look1(project_root, seams) -> None:
    """Layer 0 is ``weather_layer0_snapshot`` itself (a shadow θ: no entry bound), read on
    the state at the project root; the look-1 store is read READ ONLY (no record: absent)."""
    from sibyl.autopilot.weather_layer0 import weather_layer0_snapshot

    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    seams["registry"], market = _flipped()
    seams["ops_db"] = _Db(scripted=[("FROM live_gate_decisions", [])])
    post = rsi.read_postflip_section(project_root, FRESH)
    (row,) = post["holders"]
    entry = next(e for e in seams["registry"].list_all() if e.status == "shadow_production")
    own = weather_layer0_snapshot(
        entry, not_before=None, now=FRESH, state_path=project_root / T.WEATHER_VENUE_STATE_PATH
    ).to_dict()
    assert (row["tier"], row["digest12"]) == ("shadow_production", market[:12])
    assert row["layer0"]["kind"] == "snapshot" and row["layer0"]["round_at"] == own["round_at"]
    assert (row["layer0"]["shadow"], row["layer0"]["prod"]) == (own["shadow"], own["prod"])
    assert row["look1"] == {"state": "absent"}
    conn = seams["ops_db"].connection_running("SELECT")
    assert conn.log[:2] == ["SET TRANSACTION READ ONLY", "SET LOCAL statement_timeout = 10000"]
    assert "FROM live_gate_decisions" in conn.log[2]


def test_a_stale_layer0_is_its_hold_code_and_leaks_no_path(project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    seams["registry"], _ = _flipped()
    post = rsi.read_postflip_section(project_root, STALE)
    assert post["holders"][0]["layer0"] == {"kind": "hold", "code": "layer0_stale"}
    assert str(project_root) not in json.dumps(post)


def test_a_paper_active_theta_without_its_entry_record_is_held(project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    seams["registry"], _ = _flipped("paper_active")
    row = rsi.read_postflip_section(project_root, FRESH)["holders"][0]
    assert row["layer0"] == {"kind": "hold", "code": "no_entry_record"}


def test_a_paper_active_theta_waits_the_canarys_dwell_after_its_entry(project_root, seams) -> None:
    """Entered paper_active after round 1: no counted round at or after entry + 7 days."""
    from sibyl.autopilot import single_look_canary as canary

    assert rsi._GRADUATION_DWELL == canary.GRADUATION_DWELL
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    registry, market = _flipped("paper_active")
    registry.entered = {
        _name(market): [SimpleNamespace(to_status="paper_active", at="2026-10-06T07:00:00+00:00")]
    }
    seams["registry"] = registry
    row = rsi.read_postflip_section(project_root, FRESH)["holders"][0]
    assert row["layer0"] == {"kind": "hold", "code": "layer0_no_round_after_entry"}


def test_a_recorded_look1_is_shown_in_bounded_fields(project_root, seams, monkeypatch) -> None:
    from sibyl.autopilot import look1_decisions as l1

    record = SimpleNamespace(
        outcome="PASS",
        reason_code="pass_superiority",
        decided_at="2026-11-09 06:01:00+00",
        window_start="2026-11-02",
        window_end="2026-11-09",
        event_set_sha256="ab" * 32,
    )
    monkeypatch.setattr(l1, "read_first", lambda db, key: record)
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    seams["registry"], _ = _flipped()
    seams["ops_db"] = _Db()
    look1 = rsi.read_postflip_section(project_root, FRESH)["holders"][0]["look1"]
    assert look1 == {
        "state": "recorded",
        "outcome": "pass",
        "reason_code": "pass_superiority",
        "decided_at": "2026-11-09 06:01:00+00",
        "window": ["2026-11-02", "2026-11-09"],
        "event_set_sha256": "ab" * 32,
    }


def test_pg_unreachable_hides_only_the_look1(project_root, seams) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    seams["registry"], _ = _flipped()
    row = rsi.read_postflip_section(project_root, FRESH)["holders"][0]
    assert row["look1"] == {"error": "PG unreachable: the look-1 store is not shown"}
    assert row["layer0"]["kind"] == "snapshot"


def test_the_read_only_adapter_returns_one_row_by_its_columns() -> None:
    class Cur:
        description = [("decision_key",), ("outcome",)]

        def __init__(self) -> None:
            self.sql: list[str] = []

        def execute(self, sql: str, params: Any = None) -> None:
            self.sql.append(sql)

        def fetchone(self) -> tuple[str, str] | None:
            return ("live_look1:x", "PASS") if len(self.sql) == 1 else None

    cur = Cur()
    adapter = rsi._ReadOnlyDicts(cur)
    assert adapter.fetch_one_dict("SELECT 1", ("k",)) == {
        "decision_key": "live_look1:x",
        "outcome": "PASS",
    }
    assert adapter.fetch_one_dict("SELECT 2") is None


# ---------------------------------------------------------------- provenance


def test_provenance_names_the_bar_the_spec_and_k(client, project_root) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    p = _get(client)["provenance"]
    assert p["bar"]["digest"] == T.WEATHER_PROMOTION_BAR.digest() == PROBE.PINNED_BAR_DIGEST
    assert p["bar"]["pinned"] is True
    assert p["bar"]["edge_claim"] == T.WEATHER_PROMOTION_BAR.edge_claim
    assert p["spec"]["delta"] == pg.PAIRED_GATE_V1.delta and p["k"] == 12
    assert p["state"]["path"] == str(T.WEATHER_VENUE_STATE_PATH)


def test_market_only_thetas_are_marked(client, project_root) -> None:
    _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    market = sorted(t["digest12"] for t in _get(client)["thetas"] if t["market_only"])
    expected = sorted(
        d[:12] for d, p in _family().items() if p["theta"]["a"] == 0 and d in PRE_FIX["b_ch"]
    )
    assert market == expected and "1cdc8ba5c14a" in market
