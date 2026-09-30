"""#2427's runner: page at a streak of 2, recover once per transition, and never let a
failed notification hide a finding. Exit codes follow the detector contract
(``monitoring/exit_contract.py``): 0 clean, 42 detected, 1 the detector broke."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring.exit_contract import DETECTED_EXIT_CODE

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "flip_write_watch.py"
T = "2026-10-{:02d}T06:42:00+00:00"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("flip_write_watch_script", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


S = _load()


def _failed(day: int, domain: str = "weather") -> dict[str, Any]:
    return {"domain": domain, "subject_id": "weather_blend_x", "outcome": "INSUFFICIENT",
            "decided_at": T.format(day),
            "write_failure": {"kind": "registry_write_failed", "exc_type": "UndefinedTable",
                              "pgcode": "42P01", "constraint": None, "errno": None,
                              "message": "boom"}}  # fmt: skip


def _passed(day: int, domain: str = "weather") -> dict[str, Any]:
    return {"domain": domain, "subject_id": "weather_blend_y", "outcome": "PASS",
            "decided_at": T.format(day), "write_failure": None}  # fmt: skip


class _Db:
    def __init__(self, rows: list[dict[str, Any]], *, down: bool = False) -> None:
        self.rows, self.down = rows, down

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        if self.down:
            raise ConnectionError("could not connect to server")
        return list(self.rows)


class _Notifier:
    def __init__(self, *, ok: bool = True, raises: bool = False) -> None:
        self.ok, self.raises, self.sent = ok, raises, []

    def __call__(self, event_type: str, message: str, details: dict, severity: str) -> bool:
        self.sent.append((event_type, severity, details))
        if self.raises:
            raise RuntimeError("slack is down")
        return self.ok


def _run(tmp_path: Path, rows: list[dict[str, Any]], notifier: _Notifier, **kw: Any) -> int:
    return S.main(["--artifact", str(tmp_path / "watch.json")], _db=_Db(rows, **kw),
                  _notify=notifier)  # fmt: skip


def _artifact(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "watch.json").read_text())


def test_a_streak_of_two_pages_critical_with_its_evidence(tmp_path: Path) -> None:
    n = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12)], n) == DETECTED_EXIT_CODE
    ((event, severity, details),) = n.sent
    assert (event, severity, details["domain"], details["streak"]) == (
        "flip_write_failed", "critical", "weather", 2,
    )  # fmt: skip
    assert [f["pgcode"] for f in details["failures"]] == ["42P01", "42P01"]
    assert _artifact(tmp_path)["domains"]["weather"]["paged"] is True


def test_a_streak_of_one_does_not_page(tmp_path: Path) -> None:
    n = _Notifier()
    assert _run(tmp_path, [_failed(5)], n) == 0
    assert n.sent == [] and _artifact(tmp_path)["domains"]["weather"]["streak"] == 1


def test_a_failed_notification_never_hides_the_finding(tmp_path: Path) -> None:
    """tau's red: the page cannot be delivered (Slack or PG down): the exit still says
    DETECTED, and the artifact is still written with the finding."""
    for notifier in (_Notifier(raises=True), _Notifier(ok=False)):
        assert _run(tmp_path, [_failed(5), _failed(12)], notifier) == DETECTED_EXIT_CODE
        art = _artifact(tmp_path)
        assert art["domains"]["weather"]["streak"] == 2
        assert art["domains"]["weather"]["page_delivered"] is False


def test_recovery_fires_once_on_the_transition(tmp_path: Path) -> None:
    """A page, then a successful flip: ONE flip_write_recovered (the incident closes);
    the next run, still healthy, sends nothing."""
    _run(tmp_path, [_failed(5), _failed(12)], _Notifier())
    n = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12), _passed(19)], n) == 0
    assert [(e, s, d["domain"]) for e, s, d in n.sent] == [
        ("flip_write_recovered", "info", "weather")
    ]
    again = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12), _passed(19)], again) == 0
    assert again.sent == []


def test_a_failed_recovery_is_retried_next_run(tmp_path: Path) -> None:
    """Recovery-paired incidents are TTL-excluded: a lost recovery would orphan the
    incident forever, so it stays pending and is retried."""
    _run(tmp_path, [_failed(5), _failed(12)], _Notifier())
    _run(tmp_path, [_failed(5), _failed(12), _passed(19)], _Notifier(ok=False))
    assert _artifact(tmp_path)["domains"]["weather"]["recovery_pending"] is True
    n = _Notifier()
    _run(tmp_path, [_failed(5), _failed(12), _passed(19)], n)
    assert [e for e, _s, _d in n.sent] == ["flip_write_recovered"]
    assert _artifact(tmp_path)["domains"]["weather"]["recovery_pending"] is False


def test_with_no_previous_state_a_healthy_domain_with_past_failures_recovers(
    tmp_path: Path,
) -> None:
    """The artifact lost (a new host, a wiped data dir): never orphan an open incident.
    A recovery for a domain whose incident is not open is a no-op at the ingress."""
    n = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12), _passed(19)], n) == 0
    assert [e for e, _s, _d in n.sent] == ["flip_write_recovered"]


def test_control_a_domain_that_never_failed_sends_nothing(tmp_path: Path) -> None:
    n = _Notifier()
    assert _run(tmp_path, [_passed(19)], n) == 0 and n.sent == []


def test_an_unreadable_archive_is_the_detector_breaking(tmp_path: Path) -> None:
    """It cannot rule a streak out, so it is not "clean": exit 1."""
    assert _run(tmp_path, [], _Notifier(), down=True) == 1


def test_the_unit_blesses_the_detection_code() -> None:
    unit = (Path(__file__).resolve().parents[3] / "deploy" / "systemd-user"
            / "sibyl-flip-write-watch.service").read_text()  # fmt: skip
    (line,) = [ln for ln in unit.splitlines() if ln.startswith("SuccessExitStatus=")]
    blessed = set(line.split("=", 1)[1].split())
    # a detection is success; a crash (1) is NOT, so it fails the unit on its own
    assert str(DETECTED_EXIT_CODE) in blessed and "1" not in blessed
    assert "scripts/flip_write_watch.py" in unit


@pytest.mark.parametrize("event", ["flip_write_failed", "flip_write_recovered"])
def test_both_events_are_registered_so_they_are_delivered_at_all(event: str) -> None:
    """An unregistered event type is refused by notify() and delivered NOWHERE."""
    from sibyl.monitoring.webhooks import ALL_EVENT_TYPES

    assert event in ALL_EVENT_TYPES


def test_the_pair_closes_the_incident_and_the_fault_is_an_incident() -> None:
    from sibyl.monitoring import incident_policy as policy

    assert "flip_write_failed" in policy.INCIDENT_EVENT_TYPES
    assert policy.RECOVERY_PAIRS["flip_write_failed"] == "flip_write_recovered"


def test_the_watch_s_event_names_are_the_registered_ones() -> None:
    from sibyl.monitoring import flip_write_watch as W
    from sibyl.monitoring import webhooks

    assert (W.EVENT_FAILED, W.EVENT_RECOVERED) == (
        webhooks.EVENT_FLIP_WRITE_FAILED, webhooks.EVENT_FLIP_WRITE_RECOVERED,
    )  # fmt: skip
    assert webhooks.DEFAULT_SEVERITY[W.EVENT_FAILED] == "critical"
