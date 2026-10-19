"""TM1 (RSI PR-2): the v1.0 release clock is historical, and keyed on the writer's own key.

A book checkpoint's ``kill_switch`` block is ``KillSwitch.snapshot_state()``: it carries
``triggered`` and NO trip time. The clock read ``tripped`` and ``last_trip_at`` /
``tripped_at``, which no checkpoint writer ever writes, so no trip could reset C4 and the
card read "both gates READY" for good (tomorrow-03, PLAN A2). v1.0 shipped (tag
``v1.0.0``, 2026-06-15): the clock is history, and the C4 streak cannot be measured from
checkpoints at all.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections import ChainMap
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from ._book_registry import required_rows, seed_registry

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
    """A healthy fleet: every registered book's checkpoint, armed (#2583: C4 reads a
    required book with no checkpoint as unread, so an empty ``data/`` is no longer one).
    Each test then writes, breaks or patches the books it is about."""
    (tmp_path / "data").mkdir()
    seed_registry(tmp_path)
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
        self.on_event_loop: bool | None = None  # None: never read

    def get_connection(self) -> _Pg:
        try:
            asyncio.get_running_loop()
            self.on_event_loop = True  # a blocking read on the loop's thread
        except RuntimeError:
            self.on_event_loop = False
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
    """A REGISTERED book (weather_v2) whose state carries no kill_switch block: its row is
    emitted with latch None and is no halt. (#2589 LOW: this wrote paper_state_v18.json,
    which matches no registered book, so it judged zero books.)"""
    from sibyl.monitoring.books import BROKER_PAPER, PAPER
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    _book(project_root, "weather_v2", None)
    rows = DashboardDataReader(project_root).read_paper_states(venues=(PAPER, BROKER_PAPER))
    # The fleet beside it is the fixture's (#2583); weather_v2's own row is the subject.
    (row,) = [r for r in rows if r["book"] == "weather_v2"]
    assert (row["book"], row["kill_switch_latch"], row["kill_switch_active"]) == (
        "weather_v2",
        None,
        False,
    )
    assert not row.get("state_unreadable")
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


def _ocaml_checkpoint(root: Path, *, killed: bool) -> None:
    """The OCaml writer's checkpoint (ocaml/bin/main.ml), its keys and nesting as gmk's
    data/dx_paper_alpaca_checkpoint.json carried them (read-only, 2026-10-09T22:26Z), at the
    path the reader reads since B1: the ``dx`` book's own file (books.py), a BROKER_PAPER
    book, so C4 reads it only when it reads both venues."""
    ks = {
        "killed": killed,
        "reason": "max_drawdown" if killed else None,
        "peak_equity_cents": 9_781_474,
        "current_equity_cents": 9_100_000 if killed else 9_781_474,
        "day_start_equity_cents": 9_781_474,
        "current_day": "2026-10-09@NYSE_SESSION",
        "consecutive_errors": 0,
        "events": [
            {
                "reason": "max_drawdown",
                "trigger_value": 0.07,
                "threshold": 0.05,
                "equity_at_trigger_cents": 9_100_000,
                "peak_equity_cents": 9_781_474,
                "triggered_at": "2026-10-09T15:00:00Z",
            }
        ]
        if killed
        else [],
    }
    body = {
        "available_cents": 9_000_000,
        "cycle_count": 120,
        "greeks_snapshot": {"delta": 0.1, "gamma": 0.0, "theta": -1.2, "vega": 3.4, "rho": 0.0},
        "kill_switch_state": ks,
        "order_tracker_state": {
            "total_submitted": 3,
            "total_filled": 3,
            "total_cancelled": 0,
            "total_stale": 0,
            "in_flight_count": 0,
            "in_flight": [],
        },
        "pnl_tracker_state": {
            "session_realized_cents": 0,
            "session_unrealized_cents": 0,
            "total_fills": 3,
            "last_equity_cents": 9_781_474,
            "peak_equity_cents": 9_781_474,
            "trough_equity_cents": 9_700_000,
        },
        "positions": [],
        "saved_at": "2026-10-09T22:26:03Z",
        "slippage_state": {
            "mean_bps": 1.0,
            "worst_bps": 2.0,
            "count": 3,
            "total_slippage_cents": 12,
            "buy_mean_bps": 1.0,
            "sell_mean_bps": 1.0,
        },
        "total_equity_cents": 9_781_474,
        "total_orders": 3,
    }
    path = root / "data" / "dx_paper_alpaca_checkpoint.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))


@pytest.mark.parametrize("killed", [True, False])
def test_an_ocaml_checkpoint_halt_resets_c4(client, project_root, killed: bool) -> None:
    """The OCaml writer's own checkpoint: the reader maps ``kill_switch_state`` to
    ``kill_switch`` (ops_dashboard ``_parse_ocaml_checkpoint``) and folds ``killed`` into
    ``kill_switch_active``; C4 reads the fold (round 2, MUST 2; round 1, MUST 4). Both sides:
    killed is a halt at day 0, not killed is no halt."""
    _ocaml_checkpoint(project_root, killed=killed)
    c4 = _clock(client)["c4"]
    want = (True, 0, False, True, 1) if killed else (False, None, None, False, 0)
    assert (
        c4["any_halt_active"],
        c4["days"],
        c4["ready"],
        c4["streak_measured"],
        c4["n_triggered"],
    ) == want


def test_unread_checkpoints_are_unmeasured_never_ready(
    client, project_root, monkeypatch, caplog
) -> None:
    """A ``read_paper_states`` exception is not "no halt": with a clean anchor and PG
    answering 0 trips, C4 is still unmeasured (round 1, MUST 6).

    The stub takes the reader's real signature (#2589 LOW: ``boom(self)`` refused C4's
    ``venues=``, so the test passed on that TypeError and never raised its OSError); it
    must run, and the OSError is what C4 caught."""
    calls: list[dict[str, Any]] = []

    def boom(self: Any, **kw: Any) -> Any:
        calls.append(kw)
        raise OSError("data/ unreadable")

    monkeypatch.setattr(
        "sibyl.monitoring.ops_dashboard.DashboardDataReader.read_paper_states", boom
    )
    _anchor(project_root, 30)
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: _Pg(0))
    with caplog.at_level("WARNING", logger="sibyl.monitoring.portal_routes"):
        clock = _clock(client)
    c4 = clock["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["streak_measured"]) == (
        None,
        None,
        None,
        False,
    )
    assert "could not be read" in c4["reason"] and clock["all_ready"] is False
    assert calls == [{"venues": ("paper", "broker_paper"), "missing": True}]
    assert "v1_release_clock paper_states read failed: data/ unreadable" in caplog.text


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
    assert pg.on_event_loop is False  # read in a worker thread, never on the loop (MUST 1)
    # What "measured" cannot see is said where the PASS is read (round 2, MUST 4).
    assert c4["streak_basis"] == "PG-visible trips"
    assert c4["reason"].startswith("measured (PG-visible trips) from the operator's c4_reset_at")
    for caveat in ("clean shutdown", "event bus was degraded"):
        assert caveat in c4["reason"], caveat
    # B1 landed and C4 reads the broker-paper books: the dx checkpoint is no longer unseen.
    assert "dx-paper" not in c4["reason"] and "until B1" not in c4["reason"]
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


def test_a_future_anchor_is_unmeasured_and_never_read(client, project_root, monkeypatch) -> None:
    """A ``c4_reset_at`` typo'd into the future is not a measured 0-day streak (round 2)."""
    _anchor(project_root, -30)
    pg = _Pg(0)
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: pg)
    c4 = _clock(client)["c4"]
    assert (c4["days"], c4["ready"], c4["streak_measured"]) == (None, None, False)
    assert "is in the future" in c4["reason"] and pg.log == []


def test_an_unparseable_anchor_says_so(client, project_root, monkeypatch) -> None:
    (project_root / "data" / "v1_release_clock.json").write_text(
        json.dumps({"c4_reset_at": "last tuesday"})
    )
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: _Pg(0))
    c4 = _clock(client)["c4"]
    assert (c4["days"], c4["ready"], c4["streak_measured"]) == (None, None, False)
    assert c4["reason"] == "not measured: the c4_reset_at anchor is unparseable"


# ── a book whose state read raises (R1 fold-3/4) ────────────────────────────
# Since R1, read_paper_states no longer raises when one book's read does: that book is its
# own row (ops_dashboard ``_unreadable_book_state``) carrying ``state_unreadable``, its
# latch where that reads on its own, else ``kill_switch_latch: None`` and
# ``kill_switch_active: False``. The "unread checkpoints are unmeasured" rule above must
# hold per book, through the reader's real per-book path (never a hand-made row).


def _state_file(root: Path, rel: str, block: dict[str, Any] | None) -> None:
    body: dict[str, Any] = {"initial_equity_cents": 100_000, "cash_cents": 100_000}
    if block is not None:
        body["kill_switch"] = block
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))


_ENSEMBLE = "data/paper_weather_ensemble_state.json"


def _unreadable(monkeypatch: pytest.MonkeyPatch, *keys: str) -> None:
    """The reader's own per-book read raises for ``keys`` (every book when empty)."""
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    real = DashboardDataReader._read_book_state

    def read(self: Any, book: Any, **kw: Any) -> Any:
        if not keys or book.key in keys:
            raise OSError("checkpoint unreadable")
        return real(self, book, **kw)

    monkeypatch.setattr(DashboardDataReader, "_read_book_state", read)


def _clean_anchor(project_root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _anchor(project_root, 30)  # a clean 30-day anchor and PG answering 0 trips:
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: _Pg(0))  # ready=True


def test_every_book_unreadable_is_unmeasured_never_ready(client, project_root, monkeypatch) -> None:
    """Every book's read raises: each is a ``state_unreadable`` row with an unknown latch,
    not a clean book, so C4 is unmeasured (it read ready=True over 18 such rows)."""
    _unreadable(monkeypatch)
    _clean_anchor(project_root, monkeypatch)
    clock = _clock(client)
    c4 = clock["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["streak_measured"]) == (
        None,
        None,
        None,
        False,
    )
    assert "could not be read" in c4["reason"] and clock["all_ready"] is False


def test_one_unreadable_book_among_armed_ones_is_unmeasured(
    client, project_root, monkeypatch
) -> None:
    """The mixed case: weather_v2 reads, armed; the ensemble's read raises (its file carries
    an armed block, so its own latch reads False, still not a measured state). Unmeasured,
    never ready, and the reason names the book it could not read."""
    _book(project_root, "weather_v2", _ks_block(peak=101_000, current=100_500))
    _state_file(project_root, _ENSEMBLE, _ks_block(peak=101_000, current=100_500))
    _unreadable(monkeypatch, "weather_ensemble")
    _clean_anchor(project_root, monkeypatch)
    clock = _clock(client)
    c4 = clock["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["streak_measured"]) == (
        None,
        None,
        None,
        False,
    )
    assert "weather_ensemble" in c4["reason"] and clock["all_ready"] is False


def test_an_unreadable_book_with_no_latch_file_is_unmeasured(
    client, project_root, monkeypatch
) -> None:
    """The ensemble's read raises and it has no file (latch None): unmeasured too."""
    _book(project_root, "weather_v2", _ks_block(peak=101_000, current=100_500))
    _unreadable(monkeypatch, "weather_ensemble")
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["ready"], c4["streak_measured"]) == (None, False)


def test_an_unreadable_book_whose_latch_reads_halted_resets_c4(
    client, project_root, monkeypatch
) -> None:
    """The ensemble's read raises but its own latch reads triggered: that is a halt, and
    the streak is at day 0 (the row's ``kill_switch_active`` is its latch)."""
    _book(project_root, "weather_v2", _ks_block(peak=101_000, current=100_500))
    _state_file(project_root, _ENSEMBLE, _ks_block(peak=120_000, current=101_000))
    _unreadable(monkeypatch, "weather_ensemble")
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["n_triggered"]) == (
        True,
        0,
        False,
        1,
    )


def test_a_halted_book_beside_an_unreadable_one_is_day_zero(
    client, project_root, monkeypatch
) -> None:
    """weather_v2 reads, TRIGGERED; the ensemble is unreadable (armed latch). A known halt
    means the streak is 0 whatever else could not be read: day 0, never ready, and the
    reason still names the unreadable book."""
    _book(project_root, "weather_v2", _ks_block(peak=120_000, current=101_000))
    _state_file(project_root, _ENSEMBLE, _ks_block(peak=101_000, current=100_500))
    _unreadable(monkeypatch, "weather_ensemble")
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["n_triggered"]) == (
        True,
        0,
        False,
        1,
    )
    assert "weather_ensemble" in c4["reason"]


def test_readable_armed_books_with_a_clean_anchor_stay_ready(
    client, project_root, monkeypatch
) -> None:
    """Must-survive control: two readable armed books and the clean anchor are a measured,
    ready streak (the fold must not make every C4 unmeasured)."""
    _book(project_root, "weather_v2", _ks_block(peak=101_000, current=100_500))
    _state_file(project_root, _ENSEMBLE, _ks_block(peak=101_000, current=100_500))
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"]) == (False, True, True)


# ── the broker-paper books (B1) ─────────────────────────────────────────────
# Since B1 the OCaml dx book (data/dx_paper_alpaca_checkpoint.json) and the equities Alpaca
# snapshot are BROKER_PAPER books, which read_paper_states() leaves out by default. A halt
# is a halt on either venue, so C4 reads both.


def test_a_halted_dx_book_resets_c4_beside_a_clean_anchor(
    client, project_root, monkeypatch
) -> None:
    """dx is a BROKER_PAPER book: its killed checkpoint is still a halt at day 0."""
    _ocaml_checkpoint(project_root, killed=True)
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["n_triggered"]) == (
        True,
        0,
        False,
        1,
    )


def test_an_unreadable_dx_checkpoint_is_unmeasured_never_ready(
    client, project_root, monkeypatch
) -> None:
    """The dx book's read raises (its armed checkpoint is on disk): fold 1's rule holds for a
    BROKER_PAPER row too: unmeasured, never ready, the reason names dx."""
    _ocaml_checkpoint(project_root, killed=False)
    _unreadable(monkeypatch, "dx")
    _clean_anchor(project_root, monkeypatch)
    clock = _clock(client)
    c4 = clock["c4"]
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"]) == (None, None, False)
    assert c4["reason"].endswith("book checkpoint(s) not read: dx") and clock["all_ready"] is False


def test_the_equities_snapshots_constant_block_never_trips_or_unreads_c4(
    client, project_root, monkeypatch
) -> None:
    """Must-survive: the Alpaca snapshot (BROKER_PAPER, LATCH_UNPERSISTED) carries a constant
    kill_switch block, even a triggered-looking one; its latch is unknown by declaration, so
    it neither halts C4 nor makes it unmeasured: the clean anchor stays ready."""
    _state_file(
        project_root, "data/paper_equities_state.json", _ks_block(peak=120_000, current=101_000)
    )
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"], c4["n_triggered"]) == (
        False,
        True,
        True,
        0,
    )


# ── panel round 1 (fold 3) ──────────────────────────────────────────────────


# ── the allowlist (fold 6): one table of hostile rows, the clean and halted controls ──
# A row is clean only exactly as the reader writes one (_c4_book_row); every other shape
# is unread, by name. The real rows' shapes are pinned through the real reader above
# (test_every_reader_row_carries_the_field_c4_requires, the equities snapshot tests).

_CLEAN: dict[str, Any] = {"book": "b1", "kill_switch_active": False, "kill_switch_latch": False}


class _DictSubclass(dict):  # type: ignore[type-arg]
    pass


def _with(**changes: Any) -> dict[str, Any]:
    row = dict(_CLEAN)
    for key, value in changes.items():
        if value is _DROP:
            row.pop(key)
        else:
            row[key] = value
    return row


_DROP = object()

_HOSTILE: list[tuple[str, Any, str]] = [
    ("none", None, "<NoneType row>"),
    ("empty-list", [], "<list row>"),
    ("empty-str", "", "<str row>"),
    ("zero", 0, "<int row>"),
    ("str", "corrupt", "<str row>"),
    ("str-naming-the-field", "a str naming kill_switch_active", "<str row>"),
    ("list-of-the-field", ["kill_switch_active"], "<list row>"),
    ("mappingproxy", MappingProxyType(dict(_CLEAN)), "<mappingproxy row>"),
    ("chainmap", ChainMap(dict(_CLEAN)), "<ChainMap row>"),
    ("dict-subclass", _DictSubclass(_CLEAN), "<_DictSubclass row>"),
    ("empty-dict", {}, "?"),
    ("book-only", {"book": "b1"}, "b1"),
    ("active-missing", _with(kill_switch_active=_DROP), "b1"),
    ("active-str-false", _with(kill_switch_active="false"), "b1"),
    ("active-int-0", _with(kill_switch_active=0), "b1"),
    ("active-int-1", _with(kill_switch_active=1), "b1"),
    ("active-none", _with(kill_switch_active=None), "b1"),
    ("active-nan", _with(kill_switch_active=float("nan")), "b1"),
    ("latch-missing", _with(kill_switch_latch=_DROP), "b1"),
    ("latch-str-false", _with(kill_switch_latch="false"), "b1"),
    ("latch-int-0", _with(kill_switch_latch=0), "b1"),
    ("latch-nan", _with(kill_switch_latch=float("nan")), "b1"),
    ("latch-true-but-not-active", _with(kill_switch_latch=True), "b1"),
    ("state-unreadable", _with(state_unreadable="state unreadable (OSError)"), "b1"),
    # #2583: the reader marks a missing checkpoint unreadable too; the allowlist refuses
    # state_missing on its own.
    ("state-missing", _with(state_missing="checkpoint file absent (data/x.json)"), "b1"),
    # #2607 F3: the clean side is key ABSENCE (the reader never writes the key on a clean
    # row), so a present falsy value is not clean either.
    ("state-missing-empty", _with(state_missing=""), "b1"),
    ("state-missing-none", _with(state_missing=None), "b1"),
    ("state-unreadable-empty", _with(state_unreadable=""), "b1"),
    ("state-unreadable-none", _with(state_unreadable=None), "b1"),
    ("book-not-a-str", _with(book=7), "?"),
]


def _rows(monkeypatch: pytest.MonkeyPatch, result: Any) -> None:
    """``read_paper_states`` returns ``result``; a list gets a clean row for every book
    that requires a checkpoint first (#2583: a required book with no row is unread), so
    only the rows a test sets are judged."""
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    if type(result) is list:
        result = [*required_rows(), *result]
    monkeypatch.setattr(DashboardDataReader, "read_paper_states", lambda self, **kw: result)


@pytest.mark.parametrize(
    ("row", "name"), [(r, n) for _, r, n in _HOSTILE], ids=[i for i, _, _ in _HOSTILE]
)
def test_a_row_not_read_clean_is_unread_by_name(
    client, project_root, monkeypatch, row: Any, name: str
) -> None:
    """Beside a clean book and a clean anchor, any hostile row leaves C4 unmeasured, never
    ready, and the reason names it."""
    _rows(monkeypatch, [dict(_CLEAN, book="b0"), row])
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"]) == (None, None, False)
    assert c4["reason"].endswith(f"book checkpoint(s) not read: {name}")


@pytest.mark.parametrize(
    "rows",
    [
        [dict(_CLEAN)],
        [_with(kill_switch_latch=None)],
        [dict(_CLEAN), _with(book="b2", kill_switch_latch=None)],
        [dict(_CLEAN, positions={}, label="Book 1", venue="paper")],
    ],
    # "no-books" (zero rows: the documented blind spot) is gone: zero rows while required
    # books exist is a failed read (#2583, test_missing_checkpoint.py).
    ids=["armed", "unknown-latch", "both", "with-extra-fields"],
)
def test_rows_read_clean_keep_the_streak_measured(
    client, project_root, monkeypatch, rows: list[Any]
) -> None:
    """Must-survive: rows exactly as the reader writes them (armed, or an unknown latch
    such as LATCH_UNPERSISTED) are clean, beside a clean row for every required book."""
    _rows(monkeypatch, rows)
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"]) == (False, True, True)


@pytest.mark.parametrize(
    "row",
    [
        _with(kill_switch_active=True, kill_switch_latch=True),
        _with(kill_switch_active=True, state_unreadable="state unreadable (OSError)"),
    ],
    ids=["halted", "halted-from-an-unreadable-books-own-latch"],
)
def test_a_halted_row_is_day_zero(client, project_root, monkeypatch, row: Any) -> None:
    """A dict whose ``kill_switch_active`` is the bool True is a halt, beside a hostile
    row too: day 0, never ready (the hostile row is still named)."""
    _rows(monkeypatch, [row, "corrupt"])
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["days"], c4["ready"], c4["n_triggered"]) == (
        True,
        0,
        False,
        1,
    )
    assert c4["reason"].endswith("book checkpoint(s) not read: <str row>")


@pytest.mark.parametrize(
    "result",
    [None, (dict(_CLEAN),), {"b1": dict(_CLEAN)}, iter([dict(_CLEAN)]), "rows"],
    ids=["none", "tuple", "dict", "iterator", "str"],
)
def test_a_result_that_is_not_a_list_is_unmeasured(
    client, project_root, monkeypatch, result: Any
) -> None:
    """``read_paper_states`` returns a list. Anything else (even an iterable of clean
    rows) fails the whole read: unmeasured, and no book is named."""
    _rows(monkeypatch, result)
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"]) == (None, None, False)
    assert c4["reason"] == "not measured: the book checkpoints could not be read"


def test_every_reader_row_carries_the_field_c4_requires(project_root, monkeypatch) -> None:
    """The producer side of that contract, through the real reader: a parsed book, an
    unreadable book and an unknown book row (its latch re-read raising too) each carry
    ``kill_switch_active``."""
    from sibyl.monitoring import ops_dashboard as od
    from sibyl.monitoring.books import BROKER_PAPER, PAPER

    _book(project_root, "weather_v2", _ks_block(peak=101_000, current=100_500))
    _state_file(project_root, _ENSEMBLE, _ks_block(peak=101_000, current=100_500))
    _ocaml_checkpoint(project_root, killed=False)
    _unreadable(monkeypatch, "weather_ensemble", "dx")
    real = od.DashboardDataReader._unreadable_book_state

    def unreadable(self: Any, book: Any, exc: Exception) -> Any:
        if book.key == "dx":
            raise OSError("latch re-read failed too")
        return real(self, book, exc)

    monkeypatch.setattr(od.DashboardDataReader, "_unreadable_book_state", unreadable)
    rows = od.DashboardDataReader(project_root).read_paper_states(venues=(PAPER, BROKER_PAPER))
    by_book = {r["book"]: r for r in rows}
    assert {"weather_v2", "weather_ensemble", "dx"} <= set(by_book)
    assert not by_book["weather_v2"].get("state_unreadable")
    assert by_book["weather_ensemble"]["state_unreadable"] and by_book["dx"]["state_unreadable"]
    assert all("kill_switch_active" in r for r in rows)


def test_every_unreadable_book_is_named(client, project_root, monkeypatch) -> None:
    """Two unreadable books: the reason names both, sorted (not only the first)."""
    _state_file(project_root, _ENSEMBLE, _ks_block(peak=101_000, current=100_500))
    _book(project_root, "weather_v2", _ks_block(peak=101_000, current=100_500))
    _unreadable(monkeypatch, "weather_ensemble", "weather_v2")
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert c4["reason"].endswith("book checkpoint(s) not read: weather_ensemble, weather_v2")


def test_a_halted_unreadable_book_is_not_called_unread(client, project_root, monkeypatch) -> None:
    """The ensemble's read raises but its own latch reads triggered: it is counted as the
    halt it is, and never listed as a book C4 could not read."""
    _state_file(project_root, _ENSEMBLE, _ks_block(peak=120_000, current=101_000))
    _unreadable(monkeypatch, "weather_ensemble")
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert c4["reason"] == "1 book(s) halted now: the streak is at day 0"


def test_the_reader_emits_the_equities_snapshot_row(project_root) -> None:
    """Binds the must-survive control to the real book: the Alpaca snapshot's file is read
    as the BROKER_PAPER ``equities`` book, its constant triggered block an unknown latch."""
    from sibyl.monitoring.books import BROKER_PAPER, PAPER
    from sibyl.monitoring.ops_dashboard import DashboardDataReader

    _state_file(
        project_root, "data/paper_equities_state.json", _ks_block(peak=120_000, current=101_000)
    )
    rows = DashboardDataReader(project_root).read_paper_states(venues=(PAPER, BROKER_PAPER))
    (row,) = [r for r in rows if r.get("book") == "equities"]
    assert (row["venue"], row["kill_switch_latch"], row["kill_switch_active"]) == (
        BROKER_PAPER,
        None,
        False,
    )
    assert not row.get("state_unreadable")


def test_an_unreadable_equities_snapshot_is_unmeasured_never_a_halt(
    client, project_root, monkeypatch
) -> None:
    """The snapshot's read raises: its constant triggered block is still not a latch
    (LATCH_UNPERSISTED), so it is no halt; it is a book C4 could not read: unmeasured."""
    _state_file(
        project_root, "data/paper_equities_state.json", _ks_block(peak=120_000, current=101_000)
    )
    _unreadable(monkeypatch, "equities")
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["any_halt_active"], c4["ready"], c4["streak_measured"], c4["n_triggered"]) == (
        None,
        None,
        False,
        0,
    )
    assert c4["reason"].endswith("book checkpoint(s) not read: equities")


def test_measured_names_the_books_it_cannot_see(client, project_root, monkeypatch) -> None:
    """ "Measured" names the trips it cannot see (the PG caveats). A book with no checkpoint
    file is no longer one of them (#2583: it is the reader's named ``state_missing`` row, so
    C4 is unmeasured, test_missing_checkpoint.py); the reason no longer claims it."""
    _clean_anchor(project_root, monkeypatch)
    c4 = _clock(client)["c4"]
    assert (c4["ready"], c4["streak_measured"]) == (True, True)
    assert c4["reason"].endswith(
        "Not seen: an OCaml trip a clean shutdown cleared, and a trip published while the"
        " event bus was degraded"
    )
    assert "no checkpoint file" not in c4["reason"]
