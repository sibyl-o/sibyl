"""Tests for `/api/portal/calendar/24h` (Batch 3g).

Operational calendar surfacing settlements + scheduled timer fires +
macro events for the Tomorrow page. Each sub-section soft-fails to a
status field so a missing source doesn't blank the row.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    # The macro panel now also sources the static shared FOMC/CPI/Jobs/GDP
    # calendar — empty them by default so the operator-JSON-overlay tests are
    # deterministic (a real release falling within 24h of the test run would
    # otherwise change item counts). test_macro_from_shared_calendar re-patches.
    for name in ("FOMC_DATES", "CPI_DATES", "JOBS_DATES", "GDP_DATES"):
        monkeypatch.setattr(f"sibyl.domains.shared.calendar.{name}", [], raising=False)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app

    app = create_app(project_root)
    return TestClient(app)


# ───────────────────── settlements ──────────────────────


def test_settlements_in_24h_window(client, project_root: Path) -> None:
    soon = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
    far = (datetime.now(UTC) + timedelta(hours=48)).isoformat()
    (project_root / "data" / "paper_economics_state.json").write_text(
        json.dumps(
            {
                "tracked_orders": [
                    {
                        "contract_id": "KXCPI-A",
                        "expires_at": soon,
                        "side": "yes",
                        "quantity": 2,
                    },
                    {
                        "contract_id": "KXCPI-B",
                        "expires_at": far,  # outside 24h window
                        "side": "yes",
                        "quantity": 1,
                    },
                ]
            }
        )
    )
    resp = client.get("/api/portal/calendar/24h")
    assert resp.status_code == 200
    body = resp.json()
    settlements = body["settlements"]
    # Only the soon contract should be included.
    assert len(settlements) == 1
    assert settlements[0]["contract_id"] == "KXCPI-A"
    assert settlements[0]["domain"] == "economics"
    assert 0 < settlements[0]["hours_to_expiry"] < 24


def test_settlements_missing_files_yields_empty(client) -> None:
    resp = client.get("/api/portal/calendar/24h")
    body = resp.json()
    assert body["settlements"] == []


def test_settlements_handles_corrupt_state_json(client, project_root: Path) -> None:
    (project_root / "data" / "paper_futures_state.json").write_text("{not json")
    resp = client.get("/api/portal/calendar/24h")
    body = resp.json()
    # Corrupt file should not raise — just contribute no entries.
    assert body["settlements"] == []


# ───────────────────── macro events ──────────────────────


def test_macro_within_24h(client, project_root: Path) -> None:
    soon = (datetime.now(UTC) + timedelta(hours=10)).isoformat()
    later = (datetime.now(UTC) + timedelta(hours=72)).isoformat()
    (project_root / "data" / "macro_calendar.json").write_text(
        json.dumps(
            {
                "events": [
                    {"event": "FOMC decision", "domain": "economics", "at": soon},
                    {"event": "CPI release", "domain": "economics", "at": later},
                ]
            }
        )
    )
    resp = client.get("/api/portal/calendar/24h")
    macro = resp.json()["macro"]
    assert macro["status"] == "ok"
    assert len(macro["items"]) == 1
    assert macro["items"][0]["event"] == "FOMC decision"


def test_macro_no_overlay_is_ok_and_empty(client) -> None:
    # No operator JSON + calendar patched empty → status "ok" (the panel always
    # sources the shared calendar now), items empty. (Was "missing".)
    resp = client.get("/api/portal/calendar/24h")
    body = resp.json()
    assert body["macro"]["status"] == "ok"
    assert body["macro"]["items"] == []


def test_macro_corrupt_overlay_ignored(client, project_root: Path) -> None:
    # A corrupt operator overlay is logged + skipped, not surfaced — the shared
    # calendar still drives the panel (here patched empty → items []).
    (project_root / "data" / "macro_calendar.json").write_text("not json")
    resp = client.get("/api/portal/calendar/24h")
    body = resp.json()
    assert body["macro"]["status"] == "ok"
    assert body["macro"]["items"] == []


def test_macro_from_shared_calendar(client, monkeypatch) -> None:
    # A FOMC date within the 24h window surfaces from the shared calendar with
    # no operator JSON at all.
    soon = datetime.now(UTC) + timedelta(hours=8)
    monkeypatch.setattr("sibyl.domains.shared.calendar.FOMC_DATES", [soon])
    macro = client.get("/api/portal/calendar/24h").json()["macro"]
    assert macro["status"] == "ok"
    assert any("FOMC" in it["event"] for it in macro["items"])


def test_macro_supports_top_level_list_shape(client, project_root: Path) -> None:
    """Some operators may persist `macro_calendar.json` as a bare list
    instead of `{"events": [...]}` — both must parse so no shape lock
    surprises the operator.
    """
    soon = (datetime.now(UTC) + timedelta(hours=5)).isoformat()
    (project_root / "data" / "macro_calendar.json").write_text(
        json.dumps([{"event": "NFP", "at": soon}])
    )
    resp = client.get("/api/portal/calendar/24h")
    macro = resp.json()["macro"]
    assert macro["status"] == "ok"
    assert macro["items"][0]["event"] == "NFP"


# ───────────────────── timers ──────────────────────


def test_timers_status_reported(client) -> None:
    """systemctl is generally not available in test CI; assert the
    section reports `not_available` (or `ok` when available) rather
    than raising.
    """
    resp = client.get("/api/portal/calendar/24h")
    body = resp.json()
    timers = body["timers"]
    assert timers["status"] in {"ok", "not_available", "error"}
    # `items` always present as a list.
    assert isinstance(timers["items"], list)


# ───────────────────── shape ──────────────────────


def test_response_shape_keys(client) -> None:
    resp = client.get("/api/portal/calendar/24h")
    body = resp.json()
    for k in ("generated_at", "window_hours", "settlements", "timers", "macro"):
        assert k in body
    assert body["window_hours"] == 24


class TestParseTimerNext:
    """`_parse_timer_next` — systemd list-timers `next` is epoch-microseconds.

    Regression: the old code fed this int into datetime.fromisoformat(), which
    raised ValueError for every timer, so the calendar always showed 0 fires.
    """

    def test_epoch_micros_int(self) -> None:
        from sibyl.monitoring.portal_routes import _parse_timer_next

        # 1780486800000000 µs → 2026-06-03T11:40:00Z
        dt = _parse_timer_next(1780486800000000)
        assert dt is not None
        assert dt.tzinfo is not None
        assert dt == datetime(2026, 6, 3, 11, 40, tzinfo=UTC)

    def test_epoch_micros_numeric_string(self) -> None:
        from sibyl.monitoring.portal_routes import _parse_timer_next

        assert _parse_timer_next("1780486800000000") == datetime(2026, 6, 3, 11, 40, tzinfo=UTC)

    def test_iso_string_still_supported(self) -> None:
        from sibyl.monitoring.portal_routes import _parse_timer_next

        dt = _parse_timer_next("2026-06-03T11:40:00Z")
        assert dt == datetime(2026, 6, 3, 11, 40, tzinfo=UTC)

    def test_sentinels_and_garbage_return_none(self) -> None:
        from sibyl.monitoring.portal_routes import _parse_timer_next

        for raw in (None, "", "n/a", "-", "not-a-date", True):
            assert _parse_timer_next(raw) is None
