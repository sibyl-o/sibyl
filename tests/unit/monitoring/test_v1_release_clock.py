"""TM1 (RSI PR-2): the v1.0 release clock is historical, and keyed on the writer's own key.

A book checkpoint's ``kill_switch`` block is ``KillSwitch.snapshot_state()``: it carries
``triggered`` and NO trip time. The clock read ``tripped`` and ``last_trip_at`` /
``tripped_at``, which no checkpoint writer ever writes, so no trip could reset C4 and the
card read "both gates READY" for good (tomorrow-03, PLAN A2). v1.0 shipped (tag
``v1.0.0``, 2026-06-15): the clock is history, and the C4 streak cannot be measured from
checkpoints at all.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[3]


def _ks_block(*, peak: int, current: int) -> dict[str, Any]:
    """The writer's own block: ``KillSwitch.snapshot_state()`` after two equity updates."""
    from sibyl.risk.kill_switch import KillSwitch, KillSwitchConfig

    ks = KillSwitch(100_000, KillSwitchConfig(max_drawdown_pct=0.15), domain="weather")
    ks.update_equity(peak)
    ks.update_equity(current)
    return ks.snapshot_state()


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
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
    return TestClient(create_app(project_root))


class _Cursor:
    def __init__(self, db: _Pg) -> None:
        self.db = db

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.db.log.append((" ".join(sql.split()), params))
        if self.db.fail and sql.startswith("SELECT"):
            raise RuntimeError("relation sibyl_events: permission denied")

    def fetchone(self) -> tuple[Any, ...]:
        return self.db.row


class _Pg:
    """A PG fake for the C4 anchor check: the (count, newest) row, and every statement."""

    def __init__(self, n: int = 0, newest: datetime | None = None, *, fail: bool = False) -> None:
        self.row, self.fail = (n, newest), fail
        self.log: list[tuple[str, Any]] = []
        self.autocommit = False

    def get_connection(self) -> _Pg:
        return self

    def __enter__(self) -> _Pg:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def cursor(self) -> _Cursor:
        return _Cursor(self)


def _anchor(root: Path, days_ago: float) -> datetime:
    at = datetime.now(UTC) - timedelta(days=days_ago)
    (root / "data" / "v1_release_clock.json").write_text(
        json.dumps({"c4_reset_at": at.isoformat()})
    )
    return at


def _book(root: Path, name: str, block: dict[str, Any] | None) -> None:
    body: dict[str, Any] = {"initial_equity_cents": 100_000, "cash_cents": 100_000}
    if block is not None:
        body["kill_switch"] = block
    (root / "data" / f"paper_state_{name}.json").write_text(json.dumps(body))


def _clock(client: Any) -> dict[str, Any]:
    res = client.get("/api/portal/v1_release_clock")
    assert res.status_code == 200, res.text
    return res.json()


def test_a_triggered_book_resets_c4(client, project_root) -> None:
    """Red at the base: it read ``tripped``, a key no checkpoint carries."""
    block = _ks_block(peak=120_000, current=101_000)
    assert block["triggered"] is True and "tripped" not in block  # the writer's own shape
    _book(project_root, "weather_v2", block)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"]) == (True, 0, False)


def test_a_clean_book_leaves_the_streak_unmeasured(client, project_root) -> None:
    """No trip time in any checkpoint: the streak is unknown, never a free 7 of 7."""
    _book(project_root, "weather_v2", _ks_block(peak=101_000, current=100_500))
    clock = _clock(client)
    c4 = clock["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["streak_measured"]) == (
        False,
        None,
        None,
        False,
    )
    assert "no trip time" in c4["reason"]
    assert clock["all_ready"] is False


def test_a_book_without_a_kill_switch_block_is_not_a_halt(client, project_root) -> None:
    _book(project_root, "v18", None)
    assert _clock(client)["c4"]["any_halt_active"] is False


def test_the_clock_is_marked_historical(client, project_root) -> None:
    clock = _clock(client)
    assert clock["historical"] is True
    assert clock["shipped"] == {"tag": "v1.0.0", "at": "2026-06-15T14:31:33+00:00"}


def test_the_shipped_date_is_the_tags_own() -> None:
    from sibyl.monitoring import portal_routes

    done = subprocess.run(
        ["git", "-C", str(REPO), "log", "-1", "--format=%cI", "v1.0.0"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0 or not done.stdout.strip():
        pytest.skip("the v1.0.0 tag is not in this checkout")
    tagged = datetime.fromisoformat(done.stdout.strip()).astimezone(UTC).isoformat()
    assert portal_routes.V1_SHIPPED_AT == tagged


def test_the_sidecar_is_read_at_the_project_root_not_the_cwd(
    client, project_root, tmp_path_factory, monkeypatch
) -> None:
    """The operator override sits at <project_root>/data/v1_release_clock.json; the route
    once read a cwd-relative path, so a dashboard started elsewhere ignored it."""
    reset = (datetime.now(UTC) - timedelta(days=3)).isoformat()
    (project_root / "data" / "v1_release_clock.json").write_text(json.dumps({"c5_reset_at": reset}))
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    c5 = _clock(client)["c5"]
    assert (c5["days"], c5["ready"]) == (3, False)


def test_an_ocaml_killed_book_resets_c4(client, project_root) -> None:
    """The reader folds ``triggered``, ``active`` and the OCaml checkpoint's ``killed`` into
    ``kill_switch_active``; C4 reads the fold, so an OCaml halt counts (round 1, MUST 4)."""
    _book(project_root, "dx_paper", {"killed": True, "reason": "max_drawdown"})
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["streak_measured"]) == (
        True,
        0,
        False,
        True,
    )


def test_unread_checkpoints_are_unmeasured_never_ready(client, project_root, monkeypatch) -> None:
    """A ``read_paper_states`` exception is not "no halt": with a clean anchor and PG
    answering 0 trips, C4 is still unmeasured (round 1, MUST 6)."""

    def boom(self: Any) -> Any:
        raise OSError("data/ unreadable")

    monkeypatch.setattr(
        "sibyl.monitoring.ops_dashboard.DashboardDataReader.read_paper_states", boom
    )
    _anchor(project_root, 30)
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: _Pg(0))
    clock = _clock(client)
    c4 = clock["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["streak_measured"]) == (
        None,
        None,
        None,
        False,
    )
    assert "could not be read" in c4["reason"] and clock["all_ready"] is False


def test_an_anchor_with_no_trip_since_it_is_measured(
    client, project_root, tmp_path_factory, monkeypatch
) -> None:
    """The sidecar's ``c4_reset_at``, read at the project root (never the cwd), measures the
    streak when PG holds no kill_switch event since it; the read is READ ONLY and bound to
    the anchor (round 1, MUST 5 and the sidecar route SHOULD)."""
    _book(project_root, "weather_v2", _ks_block(peak=101_000, current=100_500))
    at = _anchor(project_root, 10)
    pg = _Pg(0)
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: pg)
    monkeypatch.chdir(tmp_path_factory.mktemp("elsewhere"))
    c4 = _clock(client)["c4"]
    assert (c4["days"], c4["ready"], c4["streak_measured"]) == (7, True, True)
    assert [q for q, _ in pg.log[:2]] == [
        "SET TRANSACTION READ ONLY",
        "SET LOCAL statement_timeout = 10000",
    ]
    sql, params = pg.log[2]
    assert sql == (
        "SELECT count(*), max(created_at) FROM sibyl_events "
        "WHERE channel = 'kill_switch' AND created_at >= %s"
    )
    assert params == (at,)


@pytest.mark.parametrize(("days_ago", "days", "ready"), [(6.9, 6, False), (7.01, 7, True)])
def test_the_anchor_streak_turns_ready_at_seven_days(
    client, project_root, monkeypatch, days_ago: float, days: int, ready: bool
) -> None:
    _anchor(project_root, days_ago)
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: _Pg(0))
    c4 = _clock(client)["c4"]
    assert (c4["days"], c4["ready"], c4["streak_measured"]) == (days, ready, True)


@pytest.mark.parametrize("n", [1, 2])
def test_a_trip_since_the_anchor_leaves_the_streak_unmeasured(
    client, project_root, monkeypatch, n: int
) -> None:
    """A trip that was cleared leaves no checkpoint trace; PG sibyl_events still has it
    (round 1, MUST 5). One event is enough (0 is the measured side, above)."""
    _anchor(project_root, 30)
    newest = datetime(2026, 10, 4, 11, 33, 14, tzinfo=UTC)
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: _Pg(n, newest))
    c4 = _clock(client)["c4"]
    assert (c4["days"], c4["ready"], c4["streak_measured"]) == (None, None, False)
    assert f"{n} kill_switch event(s)" in c4["reason"] and "2026-10-04T11:33:14" in c4["reason"]


@pytest.mark.parametrize("pg", [None, "fails"], ids=["pg-unreachable", "pg-read-fails"])
def test_an_anchor_without_a_pg_read_is_unmeasured(
    client, project_root, monkeypatch, pg: str | None
) -> None:
    _anchor(project_root, 30)
    fake = None if pg is None else _Pg(0, fail=True)
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: fake)
    clock = _clock(client)
    c4 = clock["c4"]
    assert (c4["days"], c4["ready"], c4["streak_measured"]) == (None, None, False)
    assert "cannot be ruled out" in c4["reason"] and clock["all_ready"] is False


def test_a_halted_book_wins_over_a_clean_anchor(client, project_root, monkeypatch) -> None:
    _book(project_root, "weather_v2", _ks_block(peak=120_000, current=101_000))
    _anchor(project_root, 30)
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: _Pg(0))
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"]) == (True, 0, False)
