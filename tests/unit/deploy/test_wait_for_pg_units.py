"""The user units that failed the 2026-11-28 boot race wait for Postgres first.

At boot user-scope units ran before the sibyl-db-1 container's Postgres
accepted connections and failed on ``127.0.0.1:5432 ... Connection
refused``; ``After=network-online.target`` orders nothing at user scope. Each
now runs ``scripts/wait_for_pg.py`` (bounded, 180 s) as an ``ExecStartPre=``.
Parse-only: nothing here starts a unit.
"""

from __future__ import annotations

import configparser
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
UNIT_DIR = REPO_ROOT / "deploy" / "systemd-user"
WAIT = "/home/sibyl/sibyl/.venv/bin/python /home/sibyl/sibyl/scripts/wait_for_pg.py"
WAIT_BOUND_S = 180

UNITS = (
    "incident-digest",
    "pnl-digest",
    "festina-mature",
    "positions-reconcile",
    "crypto-determinations",
    "verdict-shepherd",
    "account-binding-audit",
    "doctor-digest",
    "festina-cohort-backfill",
    "playbook-resolver",
    "incident-sweep",
    "nfl-props-backfill",
    "mlb-on-completion",
    "nhl-on-completion",
)


def _service(name: str) -> configparser.SectionProxy:
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str  # type: ignore[assignment,method-assign]
    cp.read_string((UNIT_DIR / f"sibyl-{name}.service").read_text(encoding="utf-8"))
    return cp["Service"]


def _exec_start_pres(name: str) -> list[str]:
    text = (UNIT_DIR / f"sibyl-{name}.service").read_text(encoding="utf-8")
    return [ln.split("=", 1)[1] for ln in text.splitlines() if ln.startswith("ExecStartPre=")]


def _seconds(value: str) -> float:
    v = value.strip()
    if v == "infinity":
        return float("inf")
    if v.endswith("min"):
        return float(v[:-3]) * 60
    return float(v.rstrip("s"))


@pytest.mark.parametrize("name", UNITS)
def test_unit_waits_for_pg_after_its_cwd_guard(name: str) -> None:
    pres = _exec_start_pres(name)
    assert WAIT in pres, f"sibyl-{name}.service lacks ExecStartPre={WAIT}"
    # A zombie (cwd) guard, where present, still runs first: it refuses a stale
    # checkout before anything is imported from it.
    guards = [i for i, p in enumerate(pres) if "$$PWD" in p]
    if guards:
        assert guards[0] < pres.index(WAIT)


@pytest.mark.parametrize("name", UNITS)
def test_start_timeout_leaves_room_for_the_wait(name: str) -> None:
    svc = _service(name)
    unit_type = svc.get("Type", "simple").strip()
    timeout = svc.get("TimeoutStartSec")
    if timeout is None:
        # A oneshot's start timeout is disabled by default; any other type gets
        # the manager's default (90 s), shorter than the wait.
        assert unit_type == "oneshot", f"sibyl-{name}: set TimeoutStartSec > {WAIT_BOUND_S}"
        return
    assert _seconds(timeout) > WAIT_BOUND_S, f"sibyl-{name}: TimeoutStartSec={timeout}"


@pytest.mark.parametrize("name", UNITS)
def test_timer_driven_units_stay_oneshot(name: str) -> None:
    assert _service(name).get("Type", "").strip() == "oneshot"


def test_apns_notifier_has_no_wait() -> None:
    """It reconnects to PG with backoff on its own (`ApnsNotifier.run`) and did not
    fail at the 2026-11-28 boot; a 180 s ExecStartPre only kept it `activating`."""
    text = (UNIT_DIR / "sibyl-apns-notifier.service").read_text(encoding="utf-8")
    assert "wait_for_pg.py" not in text
