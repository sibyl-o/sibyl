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
