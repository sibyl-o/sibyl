"""RSI page (PR-1): ``GET /api/portal/rsi/weather`` reads the gate's own judgement.

Every crit, bound and pass on the page is ``weather_paired_gate.paired_streak``'s ``judged``,
never a statistic the route computes. The pins run on round 1's real matrices
(``tests/fixtures/weather_g2``): the pre-fix matrix gmk persisted (crit 699.28), the G2a matrix
(crit 1.997284) and the same matrix under #2498's identity-baseline rule (crit 1.949333, 9 of 12
pass, 11 θ in the max). Each pin is checked three ways: the route's value, the gate's own
``paired_streak``, and the re-score runbook's independent ``matrix_crit``.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import sys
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


def _load_script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


RESCORE = _load_script("weather_rescore_round")
PROBE = _load_script("check_v111_weather")


def _identity_rule(matrix: dict[str, Any]) -> dict[str, Any]:
    """#2498's rule on round 1: b_base := the identity θ's row; every θ row and cell unchanged."""
    out = copy.deepcopy(matrix)
    row = out["b_ch"][IDENTITY]
    out["events"] = [[k, row[i], n] for i, (k, _b, n) in enumerate(out["events"])]
    assert RESCORE._rule_problem(out, IDENTITY) is None  # the runbook's own rule check
    return out


IDENTITY_RULE = _identity_rule(G2A)


def _family() -> dict[str, dict[str, Any]]:
    return {
        wp.predictor_digest(wp.canonical_predictor(a, b)): wp.canonical_predictor(a, b)
        for a, b in wp.FAMILY_THETAS_V1
    }


def _name(digest: str) -> str:
    return f"weather_blend_{digest[:12]}"


def _state(rounds: dict[str, dict[str, Any]], *, matrices: bool = True) -> dict[str, Any]:
    """gmk's state shape: 12 θ + the baseline, one record per θ per round, the matrices."""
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
    for at, m in rounds.items():
        for d in digests:
            rows = zip(m["events"], m["b_ch"][d], strict=True)
            records.append(
                {
                    "challenger_name": _name(d),
                    "round_at": at,
                    "ic": 0.05,
                    "n_observations": len(m["events"]),
                    "n_tickers": 0,
                    "predictor_digest": d,
                    "paired": {"events": [[k, b, bc, n] for (k, b, n), bc in rows]},
                }
            )
        records.append(
            {
                "challenger_name": BASE,
                "round_at": at,
                "ic": 0.8,
                "n_observations": len(m["events"]),
                "n_tickers": 0,
            }
        )
    return {
        "challengers": challengers,
        "rounds": records,
        "family_matrices": {at: copy.deepcopy(m) for at, m in rounds.items()} if matrices else {},
    }


class _Registry:
    def __init__(self, digests: list[str], *, broken: bool = False) -> None:
        self.digests, self.broken = sorted(digests), broken

    def list_all(self, domain: str | None = None) -> list[Any]:
        if self.broken:
            raise RuntimeError("the registry is unreachable")
        return [
            SimpleNamespace(
                model_id=_name(d),
                domain="weather",
                tags=[wp.FAMILY_TAG],
                metrics={"config_hash": d},
                status="experimental",
            )
            for d in self.digests
        ]


def _usec(ts: datetime) -> int:
    return int(ts.timestamp() * 1_000_000)


def _runner(*, next_fire: datetime, service: str = "inactive") -> Any:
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
        if "ExecMainStatus" in argv:
            return CommandResult(0, "0\n")
        if "ActiveState" in argv:
            return CommandResult(0, f"{service}\n")
        return CommandResult(1, "", f"unexpected {argv}")

    return run


class _Cursor:
    def __init__(self, rows: list[tuple[Any, ...]], log: list[str]) -> None:
        self.rows, self.log = rows, log

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.log.append(" ".join(sql.split()))

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self.rows)


class _Conn:
    def __init__(self, rows: list[tuple[Any, ...]], log: list[str]) -> None:
        self.rows, self.log = rows, log

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def cursor(self) -> _Cursor:
        return _Cursor(self.rows, self.log)


class _Db:
    """The archive's PG: one family_run read in a READ ONLY transaction, logged."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows, self.log = rows, []

    def get_connection(self) -> _Conn:
        return _Conn(self.rows, self.log)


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
    """The route's three seams: the clock runner, the registry and the archive PG."""
    box: dict[str, Any] = {
        "runner": _runner(next_fire=datetime(2026, 10, 12, 6, 49, 40, tzinfo=UTC)),
        "registry": _Registry(PRE_FIX["b_ch"]),
        "db": None,
    }
    monkeypatch.setattr(rsi, "_clock_runner", lambda: box["runner"])
    monkeypatch.setattr(rsi, "_registry", lambda root: box["registry"])
    monkeypatch.setattr(rsi, "_archive_db", lambda: box["db"])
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
    rsi._reset_rsi_cache()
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
    gaps = []
    for t in r["thetas"]:
        c = t["current"]
        if c["lb"] is not None:
            assert c["lb_minus_delta"] == pytest.approx(c["lb"] - delta, abs=1e-12)
            gaps.append(c["lb_minus_delta"])
    assert len(set(gaps)) > 1 and r["best_lb_minus_delta"] == max(gaps)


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
    for section in ("rounds", "thetas"):
        assert isinstance(d[section], dict) and d[section]["error"].startswith("state file missing")
    assert d["provenance"]["state"]["exists"] is False


def test_the_state_file_is_never_written(client, project_root) -> None:
    path = _write(project_root, _state({ROUND1_AT: PRE_FIX}))
    before = (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
    rsi._reset_rsi_cache()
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
    rsi._reset_rsi_cache()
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
    assert seams["db"].log[:2] == [
        "SET TRANSACTION READ ONLY",
        "SET LOCAL statement_timeout = 10000",
    ]
    assert seams["db"].log[2].startswith("SELECT verdict_id")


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
    rsi._reset_rsi_cache()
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
    rsi._reset_rsi_cache()
    (r,) = _get(client)["rounds"]
    assert r["archived"]["state"] == "unreadable" and "refused" in r["archived"]["problem"]
    assert {t["archive_state"] for t in r["thetas"]} == {"unreadable"}


def _bad_row(verdict_id: int, detail_type: str, detail: Any) -> tuple:
    return (verdict_id, "no_promotion", detail_type, detail, {}, "2026-10-05 06:44:31+00", "k")


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        (_bad_row(783, "string", "{}"), "a JSON string"),
        (_bad_row(783, "object", {"as_of": "2026-10-05 06:44:27", "family": []}), "canonical"),
    ],
    ids=["jsonb-string", "non-canonical-as-of"],
)
def test_an_unreadable_newest_write_is_listed_never_dropped(
    client, project_root, seams, bad, why
) -> None:
    first = _g2a_round(client, project_root, seams)
    seams["db"] = _Db([bad, _run_row(781, ROUND1_AT, _judged_as_current(first))])
    rsi._reset_rsi_cache()
    d = _get(client)
    (u,) = d["provenance"]["archive_unattributed"]
    assert u["verdict_id"] == 783 and why in u["why"]
    assert d["provenance"]["archive_newest_unreadable"] is True
    assert d["rounds"][0]["archived"]["verdict_id"] == 781  # history stays readable


def test_an_unreadable_older_write_is_listed_but_not_newest(client, project_root, seams) -> None:
    """Control: the same bad row written BEFORE the readable one is history, not the newest."""
    first = _g2a_round(client, project_root, seams)
    rows = [_run_row(781, ROUND1_AT, _judged_as_current(first)), _bad_row(779, "string", "{}")]
    seams["db"] = _Db(rows)
    rsi._reset_rsi_cache()
    p = _get(client)["provenance"]
    assert [u["verdict_id"] for u in p["archive_unattributed"]] == [779]
    assert p["archive_newest_unreadable"] is False


def test_a_new_archived_verdict_invalidates_the_cache(client, project_root, seams) -> None:
    """No cache reset between the reads: the newest verdict id is part of the cache key."""
    first = _g2a_round(client, project_root, seams)
    judged = _judged_as_current(first)
    seams["db"] = _Db([_run_row(780, ROUND1_AT, dict.fromkeys(judged))])
    rsi._reset_rsi_cache()
    assert _get(client)["rounds"][0]["archived"]["verdict_id"] == 780
    seams["db"] = _Db(
        [_run_row(781, ROUND1_AT, judged), _run_row(780, ROUND1_AT, dict.fromkeys(judged))]
    )
    (r,) = _get(client)["rounds"]
    assert r["archived"]["verdict_id"] == 781
    assert {t["archive_state"] for t in r["thetas"]} == {"same"}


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
    ("streak", "next_round", "expected"),
    [
        (0, datetime(2026, 10, 19, 6, 50, tzinfo=UTC), "2026-11-02T06:50:00+00:00"),
        (1, datetime(2026, 10, 12, 6, 49, tzinfo=UTC), "2026-10-19T06:49:00+00:00"),
        (0, datetime(2026, 10, 12, 6, 49, tzinfo=UTC), "2026-10-26T06:49:00+00:00"),
        (2, datetime(2026, 10, 19, 6, 50, tzinfo=UTC), "2026-10-19T06:50:00+00:00"),
    ],
    ids=["round-2-failed", "round-1-passed", "persisted-zero", "one-to-go"],
)
def test_earliest_flip(streak: int, next_round: datetime, expected: str) -> None:
    flip = rsi.earliest_flip(streak, 3, next_round)
    assert flip["status"] == "projection" and flip["at"] == expected
    assert flip["rounds_needed"] == 3 - streak


def test_earliest_flip_edges() -> None:
    assert rsi.earliest_flip(3, 3, None)["status"] == "streak_complete"
    assert rsi.earliest_flip(0, 3, None) == {
        "at": None,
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
    every θ resets every streak, so with the next round on 10-19 the earliest flip is 11-02."""
    _write(project_root, _state({ROUND1_AT: IDENTITY_RULE}))
    seams["registry"] = _Registry(IDENTITY_RULE["b_ch"])
    before = {t["digest12"]: t for t in _get(client)["thetas"]}
    assert sorted(d for d, t in before.items() if t["streak"] == 1) == IDENTITY_RULE_PASS
    assert {before[d]["earliest_flip"]["at"] for d in IDENTITY_RULE_PASS} == {
        "2026-10-19T06:49:40+00:00"
    }

    _write(project_root, _state({ROUND1_AT: IDENTITY_RULE, ROUND2_AT: _failing_round_2()}))
    seams["runner"] = _runner(next_fire=datetime(2026, 10, 19, 6, 51, tzinfo=UTC))
    d = _get(client)
    assert [r["round_at"] for r in d["rounds"]] == [ROUND1_AT, ROUND2_AT]
    assert d["rounds"][1]["n_pass"] == 0
    assert {t["streak"] for t in d["thetas"]} == {0}
    assert {t["earliest_flip"]["at"] for t in d["thetas"]} == {"2026-11-02T06:51:00+00:00"}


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
