"""INC-2: a failed unit's time is read in the zone systemd prints, and a failed-unit scan that
could not run is "unavailable", never "no failures".

(a) gmk's systemd prints ``ExecMainExitTimestamp`` in local time with its zone abbreviation. Read
    read-only on 2026-10-09T21:58Z, the same exit printed three ways:
    ``Fri 2026-10-09 08:01:35 EDT`` (default), ``Fri 2026-10-09 12:01:35 UTC``
    (``--timestamp=utc``) and ``@1791547295`` (``--timestamp=unix``). The parser read every zone
    as UTC, so each failed unit's age was 4 h too old (5 h in EST). A zone it does not know is
    not guessed: the time is unknown.
(b) ``/api/portal/units/failed`` turned an exception into ``{units: [], count: 0}``, and a scope
    whose ``systemctl list-units`` could not run was skipped silently, so Live read "no failed
    services" over a scan that never ran. Both are now ``available: false`` with an error.
"""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring import decision_support as ds

_EXIT = datetime(2026, 10, 9, 12, 1, 35, tzinfo=UTC)  # 1791547295


@pytest.mark.parametrize(
    "printed",
    ["Fri 2026-10-09 08:01:35 EDT", "Fri 2026-10-09 12:01:35 UTC", "@1791547295"],
    ids=["edt-default", "utc", "unix"],
)
def test_gmks_three_printings_of_one_exit_are_one_instant(printed: str) -> None:
    assert ds._parse_systemd_ts(printed) == _EXIT


@pytest.mark.parametrize(
    ("printed", "utc"),
    [
        ("Sat 2026-01-10 08:01:35 EST", datetime(2026, 1, 10, 13, 1, 35, tzinfo=UTC)),
        ("Fri 2026-10-09 07:01:35 CDT", datetime(2026, 10, 9, 12, 1, 35, tzinfo=UTC)),
        ("Sat 2026-01-10 07:01:35 CST", datetime(2026, 1, 10, 13, 1, 35, tzinfo=UTC)),
        ("Fri 2026-10-09 05:01:35 PDT", datetime(2026, 10, 9, 12, 1, 35, tzinfo=UTC)),
        ("Sat 2026-01-10 05:01:35 PST", datetime(2026, 1, 10, 13, 1, 35, tzinfo=UTC)),
        ("Fri 2026-10-09 12:01:35 GMT", datetime(2026, 10, 9, 12, 1, 35, tzinfo=UTC)),
    ],
    ids=["est", "cdt", "cst", "pdt", "pst", "gmt"],
)
def test_each_zone_is_its_own_offset(printed: str, utc: datetime) -> None:
    assert ds._parse_systemd_ts(printed) == utc


@pytest.mark.parametrize(
    "printed",
    ["Fri 2026-10-09 08:01:35 XYZ", "Fri 2026-10-09 08:01:35", "n/a", "", None, "@", "@abc"],
    ids=["unknown-zone", "no-zone", "n/a", "empty", "none", "bare-at", "bad-epoch"],
)
def test_an_unknown_zone_is_not_guessed(printed: str | None) -> None:
    """Never UTC by default: an unknown or missing zone is an unknown time (age None)."""
    assert ds._parse_systemd_ts(printed) is None


# ── the scan ────────────────────────────────────────────────────────────────

_LINE = "sibyl-doctor-digest.service loaded failed failed Sibyl daily doctor digest\n"
_SHOW = (
    "Type=oneshot\nResult=exit-code\nExecMainExitTimestamp=Fri 2026-10-09 08:01:35 EDT\n"
    "ExecMainStatus=1\nTransient=no\n"
)


def _systemctl(*, user: Any = _LINE, system: Any = "") -> Any:
    """A fake systemctl: each scope's list-units answers its text, or raises / fails as given
    (an exception instance is raised; an int is a non-zero return code)."""

    def run(cmd: list[str], **_kw: Any) -> Any:
        class _R:
            returncode = 0
            stdout = ""

        r = _R()
        if "list-units" in cmd:
            answer = user if "--user" in cmd else system
            if isinstance(answer, BaseException):
                raise answer
            if isinstance(answer, int):
                r.returncode = answer
                return r
            r.stdout = answer
        elif "show" in cmd:
            r.stdout = _SHOW
        return r

    return run


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    ds._reset_units_cache()
    yield
    ds._reset_units_cache()


def test_a_failed_units_age_is_from_the_true_instant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _systemctl())
    scan = ds.scan_failed_units()
    (unit,) = scan.units
    assert unit.failed_at == _EXIT.isoformat()
    expected = (datetime.now(UTC) - _EXIT).total_seconds()
    assert unit.age_s is not None and abs(unit.age_s - expected) < 60  # not 4 h older


@pytest.mark.parametrize(
    ("user", "system", "unread"),
    [
        (_LINE, "", ()),
        (_LINE, 1, ("system",)),
        (_LINE, subprocess.TimeoutExpired("systemctl", 10), ("system",)),
        (FileNotFoundError("no systemctl"), FileNotFoundError("no systemctl"), ("user", "system")),
    ],
    ids=["both-read", "system-rc1", "system-timeout", "no-systemctl"],
)
def test_a_scope_that_could_not_be_listed_is_unread(
    monkeypatch: pytest.MonkeyPatch, user: Any, system: Any, unread: tuple[str, ...]
) -> None:
    monkeypatch.setattr(subprocess, "run", _systemctl(user=user, system=system))
    scan = ds.scan_failed_units()
    assert scan.unread_scopes == unread
    assert [u.unit for u in scan.units] == (
        [] if "user" in unread else ["sibyl-doctor-digest.service"]
    )


# ── the route and the composite ─────────────────────────────────────────────


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")
    for sub in ("data/kill_switches", "models"):
        (tmp_path / sub).mkdir(parents=True)
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)
    from sibyl.monitoring.auth import reload_keys
    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import reset_event_bus

    reload_keys()
    reset_event_bus()
    return TestClient(create_app(tmp_path))


def _both(client: Any) -> list[dict[str, Any]]:
    return [
        client.get("/api/portal/units/failed").json(),
        client.get("/api/portal/live").json()["units_failed"],
    ]


def test_a_full_scan_is_available(client, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", _systemctl())
    for body in _both(client):
        assert (body["available"], body["count"]) == (True, 1)
        assert [u["unit"] for u in body["units"]] == ["sibyl-doctor-digest.service"]


def test_an_unread_scope_is_unavailable_never_no_failures(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(subprocess, "run", _systemctl(system=1))
    for body in _both(client):
        assert (body["available"], body["count"]) == (False, None)
        assert body["unread_scopes"] == ["system"] and "system" in body["error"]
        # What was read still shows (the user scope's failed unit).
        assert [u["unit"] for u in body["units"]] == ["sibyl-doctor-digest.service"]


def test_a_scan_that_raises_is_unavailable(client, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> Any:
        raise RuntimeError("scan exploded")

    monkeypatch.setattr(ds, "scan_failed_units", boom)
    for body in _both(client):
        assert (body["available"], body["count"], body["units"]) == (False, None, [])
        assert body["error"].startswith("internal error")


def test_the_routes_scan_runs_off_the_event_loop(client, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan runs systemctl subprocesses (up to 20 s cold): never on the event loop."""
    import asyncio

    seen: list[bool] = []

    def scan() -> Any:
        try:
            asyncio.get_running_loop()
            seen.append(True)
        except RuntimeError:
            seen.append(False)
        return ds.FailedUnitScan(units=[], unread_scopes=())

    monkeypatch.setattr(ds, "scan_failed_units", scan)
    assert client.get("/api/portal/units/failed").json()["available"] is True
    assert seen == [False]
