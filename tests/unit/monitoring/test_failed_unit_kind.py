"""INC (DB-11): a failed unit is a BATCH job when its systemd ``Type=`` is ``oneshot`` and a
SERVICE otherwise, never by a name regex (live-09, AUDIT F-L6). Round 1 (MUST 4): ``Transient=``
does not make a job: a long-running ``systemd-run`` daemon is a service.

The fixture is gmk's own answer, captured read-only at 2026-10-09T21:05:51Z: the seven failed
sibyl units, verbatim from ``systemctl list-units --failed --plain`` and ``systemctl show``. Five
are ``oneshot`` (batch); two are ``systemd-run`` transients of ``Type=simple`` (services). Over
all 407 sibyl service unit files on gmk (21:03Z), Live's old name regex and ``Type=oneshot``
disagree on 196: 190 oneshot jobs it called services, and 6 long-running daemons it hid as batch
(the four paper cohort books, crypto-rv-soak and memory-pressure).
"""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from sibyl.monitoring import decision_support as ds

_LIST_USER = """\
sibyl-a9-c4-r2.service            loaded failed failed [systemd-run] /home/sibyl/sibyl/.venv/bin/python scripts/rsi_a9_c4.py --workers 16
sibyl-a9-c4.service               loaded failed failed [systemd-run] /home/sibyl/sibyl/.venv/bin/python scripts/rsi_a9_c4.py --workers 16
sibyl-doctor-digest.service       loaded failed failed Sibyl daily doctor digest (renders the probes where a human will look)
sibyl-equities-revalidate.service loaded failed failed Sibyl quarterly Equities v7 revalidation (M5 §5.1 acceptance gate)
sibyl-paper-ledger-soak.service   loaded failed failed Sibyl paper-ledger shadow soak (ADR-013 phase 2 — fold vs live tracker)
sibyl-v4-forward-capture.service  loaded failed failed Sibyl v4-next forward capture: IEM NWS CLI + full-day METARs + the AFOS CLI list for the 20 KXHIGH stations, and a read-only venue_determination join (research, Kalshi-free)
"""
_LIST_SYSTEM = """\
sibyl-retrain-equities.service loaded failed failed Sibyl weekly equities retrain (LightGBM LambdaRank, ROCm-aware)
"""
#: (Type, Transient, ExecMainStatus) per unit, from ``systemctl show``.
_SHOW = {
    "sibyl-a9-c4-r2.service": ("simple", "yes", "1"),
    "sibyl-a9-c4.service": ("simple", "yes", "1"),
    "sibyl-doctor-digest.service": ("oneshot", "no", "1"),
    "sibyl-equities-revalidate.service": ("oneshot", "no", "10"),
    "sibyl-paper-ledger-soak.service": ("oneshot", "no", "2"),
    "sibyl-v4-forward-capture.service": ("oneshot", "no", "7"),
    "sibyl-retrain-equities.service": ("oneshot", "no", "1"),
    # Controls: long-running daemons (Type=simple, not transient). The regex hid the
    # cohort book and memory-pressure as batch; paper-futures also has a timer.
    "sibyl-paper-nfl-cohort.service": ("simple", "no", "1"),
    "sibyl-memory-pressure.service": ("simple", "no", "1"),
    "sibyl-paper-futures.service": ("simple", "no", "1"),
}


def _fake_systemctl(list_user: str, list_system: str, show: dict[str, Any]) -> Any:
    def run(cmd: list[str], **_kw: Any) -> Any:
        class _R:
            returncode = 0
            stdout = ""

        r = _R()
        if "list-units" in cmd:
            r.stdout = list_user if "--user" in cmd else list_system
        elif "show" in cmd:
            unit = cmd[cmd.index("show") + 1]
            props = show.get(unit)
            if props is None:
                r.returncode = 1
                return r
            ty, transient, status = props
            r.stdout = (
                f"Type={ty}\nResult=exit-code\n"
                "ExecMainExitTimestamp=@1791566344\n"  # 13:19:04 EDT, as --timestamp=unix prints it
                f"ExecMainStatus={status}\nTransient={transient}\n"
            )
        return r

    return run


@pytest.fixture(autouse=True)
def _fresh_cache() -> Any:
    ds._reset_units_cache()
    yield
    ds._reset_units_cache()


def _units(monkeypatch: pytest.MonkeyPatch, user: str, system: str = "") -> dict[str, Any]:
    monkeypatch.setattr(subprocess, "run", _fake_systemctl(user, system, _SHOW))
    return {u.unit: u.to_dict() for u in ds.list_failed_units()}


def test_gmks_seven_failed_units_split_by_type(monkeypatch: pytest.MonkeyPatch) -> None:
    units = _units(monkeypatch, _LIST_USER, _LIST_SYSTEM)
    assert len(units) == 7
    services = {"sibyl-a9-c4-r2.service", "sibyl-a9-c4.service"}  # Type=simple transients
    assert {u: d["kind"] for u, d in units.items()} == {
        u: "service" if u in services else "batch" for u in units
    }
    assert units["sibyl-retrain-equities.service"]["scope"] == "system"
    a9 = units["sibyl-a9-c4-r2.service"]
    assert (a9["unit_type"], a9["transient"]) == ("simple", True)  # shown; not a kind
    v4 = units["sibyl-v4-forward-capture.service"]
    assert (v4["unit_type"], v4["transient"], v4["exit_code"]) == ("oneshot", False, 7)


@pytest.mark.parametrize(
    "unit",
    [
        "sibyl-paper-nfl-cohort.service",
        "sibyl-memory-pressure.service",
        "sibyl-paper-futures.service",
    ],
)
def test_a_long_running_daemon_is_a_service_whatever_its_name(
    monkeypatch: pytest.MonkeyPatch, unit: str
) -> None:
    """Controls: a ``Type=simple`` unit file is a service, a name containing 'cohort' or
    'memory' notwithstanding, and so is one a timer also starts (paper-futures)."""
    line = f"{unit} loaded failed failed a daemon\n"
    (d,) = _units(monkeypatch, line).values()
    assert (d["unit_type"], d["transient"], d["kind"]) == ("simple", False, "service")


def test_an_unreadable_type_is_not_guessed(monkeypatch: pytest.MonkeyPatch) -> None:
    """``systemctl show`` failed: the kind is unknown (None), and Live shows it as a service
    rather than folding it away as batch."""
    (d,) = _units(monkeypatch, "sibyl-gone.service loaded failed failed gone\n").values()
    assert (d["unit_type"], d["transient"], d["kind"]) == (None, None, None)


def test_show_asks_for_type_and_transient(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    fake = _fake_systemctl(_LIST_USER, "", _SHOW)

    def run(cmd: list[str], **kw: Any) -> Any:
        seen.append(cmd)
        return fake(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", run)
    ds.list_failed_units()
    shows = [c for c in seen if "show" in c]
    assert shows and all({"Type", "Transient"} <= set(c) for c in shows)


def test_a_long_running_transient_is_a_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 1, MUST 4: a ``systemd-run`` daemon (``Transient=yes``, ``Type=simple``) is in
    SERVICE FAILURES and the hero's count; only ``Type=oneshot`` is batch."""
    (d,) = _units(monkeypatch, _LIST_USER.splitlines()[0] + "\n").values()
    assert (d["unit_type"], d["transient"], d["kind"]) == ("simple", True, "service")
