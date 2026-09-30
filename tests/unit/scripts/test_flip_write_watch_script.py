"""#2427's runner: page on entry and on each new failure, recover once on a FULL clear
acknowledged by the incident side, carry an unresolved page forward, and never let a
failed notification hide a finding. Exit codes follow the detector contract
(``monitoring/exit_contract.py``): 0 clean, 42 detected, 1 the detector broke.

Round 2 (tau's rulings on 142c7732f): items 1-4, 7, 8, 11 and 13 are pinned here, each
against the mutant or the reproduction the panel and the verify named."""

from __future__ import annotations

import importlib.util
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring.exit_contract import DETECTED_EXIT_CODE

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "flip_write_watch.py"
_OCT1 = datetime.fromisoformat("2026-10-01T06:42:00+00:00")


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("flip_write_watch_script", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


S = _load()


def _day(day: int) -> str:
    """Day ``day`` counted from Oct 1 (it runs past October for the long-quiet cases)."""
    return (_OCT1 + timedelta(days=day - 1)).isoformat()


def _failed(day: int, domain: str = "weather", pgcode: str | None = "42P01",
            exc: str = "UndefinedTable") -> dict[str, Any]:  # fmt: skip
    return {"verdict_id": day * 10, "domain": domain, "subject_id": "weather_blend_x",
            "outcome": "INSUFFICIENT", "decided_at": _day(day),
            "idempotency_key": f"auto_promote|{domain}|weather_blend_x|3|w|bar:d|run:{_day(day)}",
            "write_failure": {"kind": "registry_write_failed", "exc_type": exc,
                              "pgcode": pgcode, "constraint": None, "errno": None,
                              "message": "boom"}}  # fmt: skip


def _passed(day: int, domain: str = "weather") -> dict[str, Any]:
    return {"verdict_id": day * 10 + 1, "domain": domain, "subject_id": "weather_blend_y",
            "outcome": "PASS", "decided_at": _day(day),
            "idempotency_key": f"auto_promote|{domain}|weather_blend_y|3|p|bar:d",
            "write_failure": None}  # fmt: skip


class _Db:
    def __init__(self, rows: list[dict[str, Any]], *, down: bool = False,
                 malformed: dict[str, int] | None = None) -> None:  # fmt: skip
        self.rows, self.down, self.malformed = rows, down, malformed or {}

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        if self.down:
            raise ConnectionError("could not connect to server")
        if "count(*)" in query:
            return [{"domain": d, "n": n} for d, n in self.malformed.items()]
        return list(self.rows)


class _Notifier:
    def __init__(self, *, ok: bool = True, raises: bool = False) -> None:
        self.ok, self.raises, self.sent = ok, raises, []

    def __call__(self, event_type: str, message: str, details: dict, severity: str) -> bool:
        self.sent.append((event_type, severity, details, message))
        if self.raises:
            raise RuntimeError("slack is down")
        return self.ok

    def events(self) -> list[str]:
        return [e for e, *_ in self.sent]


class _Ack:
    """The incident side: True acknowledged, False an unscheduled incident stands, None
    unobservable. ``value`` may change between runs."""

    def __init__(self, value: bool | None = True) -> None:
        self.value, self.asked = value, []

    def __call__(self, domain: str) -> bool | None:
        self.asked.append(domain)
        return self.value


def _run(tmp_path: Path, rows: list[dict[str, Any]], notifier: _Notifier,
         ack: _Ack | None = None, **kw: Any) -> int:  # fmt: skip
    return S.main(["--artifact", str(tmp_path / "watch.json")], _db=_Db(rows, **kw),
                  _notify=notifier, _ack=ack or _Ack())  # fmt: skip


def _artifact(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "watch.json").read_text())


def _weather(tmp_path: Path) -> dict[str, Any]:
    return _artifact(tmp_path)["domains"]["weather"]


# ── the page ────────────────────────────────────────────────────────────────────


def test_a_streak_of_two_pages_critical_with_its_evidence(tmp_path: Path) -> None:
    n = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12)], n) == DETECTED_EXIT_CODE
    ((event, severity, details, _msg),) = n.sent
    assert (event, severity, details["domain"], details["streak"]) == (
        "flip_write_failed", "critical", "weather", 2,
    )  # fmt: skip
    assert [f["pgcode"] for f in details["failures"]] == ["42P01", "42P01"]
    assert (_weather(tmp_path)["paged"], _weather(tmp_path)["watermark"]) == (True, _day(12))


def test_a_streak_of_one_does_not_page(tmp_path: Path) -> None:
    n = _Notifier()
    assert _run(tmp_path, [_failed(5)], n) == 0
    assert n.sent == [] and _weather(tmp_path)["streak"] == 1


@pytest.mark.parametrize("notifier", [_Notifier(raises=True), _Notifier(ok=False)],
                         ids=["raises", "undelivered"])  # fmt: skip
def test_a_failed_notification_never_hides_the_finding(tmp_path: Path, notifier) -> None:  # noqa: ANN001
    """tau's red: the page cannot be delivered (Slack or PG down): the exit still says
    DETECTED, and the artifact is still written with the finding."""
    assert _run(tmp_path, [_failed(5), _failed(12)], notifier) == DETECTED_EXIT_CODE
    assert _weather(tmp_path)["streak"] == 2
    assert _weather(tmp_path)["page_sent"] is False


# ── item 11: the cadence (entry, and each NEW failure; never a quiet day) ──────────


def test_a_standing_streak_is_not_re_sent_on_a_day_with_no_new_attempt(tmp_path: Path) -> None:
    """The verify: a critical page goes to the pages channel with the operator mention.
    Re-sent every day while the streak stood, it paged daily for up to 180 days, and
    re-opened an operator's close. It stays DETECTED (42); it is not re-sent."""
    rows = [_failed(5), _failed(12)]
    first, second = _Notifier(), _Notifier()
    assert _run(tmp_path, rows, first) == DETECTED_EXIT_CODE
    assert _run(tmp_path, rows, second) == DETECTED_EXIT_CODE
    assert (first.events(), second.events()) == (["flip_write_failed"], [])


def test_a_new_failure_pages_again(tmp_path: Path) -> None:
    _run(tmp_path, [_failed(5), _failed(12)], _Notifier())
    _run(tmp_path, [_failed(5), _failed(12)], _Notifier())
    third = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12), _failed(19)], third) == DETECTED_EXIT_CODE
    assert third.events() == ["flip_write_failed"]
    assert _weather(tmp_path)["watermark"] == _day(19)


# ── item 4: one incident per domain ─────────────────────────────────────────────


def test_the_signature_is_one_per_domain_as_the_failure_types_accumulate(tmp_path: Path) -> None:
    """The verify saw three incidents fork for one domain: the message named the
    SQLSTATEs. It is fixed per domain; the codes travel in the details."""
    from sibyl.monitoring.incident_ingress import _extract_entity
    from sibyl.monitoring.incident_signature import compute_signature

    n = _Notifier()
    first = [_failed(5), _failed(12, pgcode="23514", exc="CheckViolation")]
    _run(tmp_path, first, n)
    _run(tmp_path, [*first, _failed(19, pgcode=None, exc="OperationalError")], n)
    assert n.events() == ["flip_write_failed", "flip_write_failed"]
    sigs = {compute_signature(e, d["domain"], _extract_entity(d), m)[0] for e, _s, d, m in n.sent}
    assert len(sigs) == 1
    assert n.sent[1][2]["codes"] == ["23514", "42P01", "OperationalError"]


# ── item 1: recovery needs a FULL clear ─────────────────────────────────────────


def test_recovery_fires_once_on_a_full_clear(tmp_path: Path) -> None:
    _run(tmp_path, [_failed(5), _failed(12)], _Notifier())
    n = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12), _passed(19)], n) == 0
    assert [(e, s, d["domain"]) for e, s, d, _m in n.sent] == [
        ("flip_write_recovered", "info", "weather")
    ]
    again = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12), _passed(19)], again) == 0
    assert again.sent == []


def test_the_verify_reproduction_a_failure_after_the_pass_is_not_a_recovery(
    tmp_path: Path,
) -> None:
    """Prior paged state plus [RWF, RWF, PASS, RWF]: 142c7732f sent a recovery while the
    LATEST attempt failed (streak 1 < 2, and a PASS existed)."""
    _run(tmp_path, [_failed(5), _failed(12)], _Notifier())
    n = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12), _passed(19), _failed(26)], n) == 0
    assert n.sent == []
    assert _weather(tmp_path)["paged"] is True
    # ...and the next failure makes it a streak of 2: a NEW page for the same incident
    again = _Notifier()
    rows = [_failed(5), _failed(12), _passed(19), _failed(26), _failed(33)]
    assert _run(tmp_path, rows, again) == DETECTED_EXIT_CODE
    assert again.events() == ["flip_write_failed"]


def test_a_stale_pass_older_than_the_page_is_not_a_recovery(tmp_path: Path) -> None:
    """A PASS OLDER than the paged failures (the window rolled, the failures aged out
    first in this read) is no evidence the write path healed."""
    _run(tmp_path, [_passed(3), _failed(5), _failed(12)], _Notifier())
    n = _Notifier()
    assert _run(tmp_path, [_passed(3)], n) == 0
    assert n.sent == [] and _weather(tmp_path)["paged"] is True


# ── item 2: an unresolved page survives the lookback ────────────────────────────


def test_failures_that_age_out_leave_the_page_open_until_a_pass(tmp_path: Path) -> None:
    """ATTEMPTS_SQL drops failures after 180 days and the artifact's map was replaced,
    so an open page was lost and its (TTL-excluded) incident never closed."""
    _run(tmp_path, [_failed(5), _failed(12)], _Notifier())
    quiet = _Notifier()
    for _ in range(3):  # the failures aged out; a long quiet
        assert _run(tmp_path, [], quiet) == 0
    assert quiet.sent == [] and _weather(tmp_path)["paged"] is True
    n = _Notifier()
    assert _run(tmp_path, [_passed(200)], n) == 0
    assert n.events() == ["flip_write_recovered"]
    last = _Notifier()
    assert _run(tmp_path, [_passed(200)], last) == 0 and last.sent == []


# ── item 3: the incident side acknowledges the recovery ─────────────────────────


@pytest.mark.parametrize("store", [False, None], ids=["unscheduled", "unobservable"])
def test_slack_ok_but_the_incident_side_not_acknowledged_keeps_the_recovery_pending(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, store: bool | None
) -> None:
    """notify_sync's True covers Slack (and is True with no hook call when no channel
    applies); the TTL-excluded incident must be CLOSED. Pending, retried, WARNED."""
    _run(tmp_path, [_failed(5), _failed(12)], _Notifier())
    rows = [_failed(5), _failed(12), _passed(19)]
    ack = _Ack(store)
    with caplog.at_level(logging.WARNING, logger="flip_write_watch"):
        first = _Notifier()
        _run(tmp_path, rows, first, ack)
    assert first.events() == ["flip_write_recovered"]
    assert _weather(tmp_path)["recovery_pending"] is True
    assert any("not acknowledged" in r.getMessage() for r in caplog.records)
    retry = _Notifier()
    _run(tmp_path, rows, retry, ack)
    assert retry.events() == ["flip_write_recovered"]
    ack.value = True
    done = _Notifier()
    _run(tmp_path, rows, done, ack)
    assert done.events() == ["flip_write_recovered"]
    assert _weather(tmp_path)["recovery_pending"] is False
    quiet = _Notifier()
    _run(tmp_path, rows, quiet, ack)
    assert quiet.sent == []


def test_a_failed_recovery_send_is_retried_next_run(tmp_path: Path) -> None:
    _run(tmp_path, [_failed(5), _failed(12)], _Notifier())
    _run(tmp_path, [_failed(5), _failed(12), _passed(19)], _Notifier(ok=False))
    assert _weather(tmp_path)["recovery_pending"] is True
    n = _Notifier()
    _run(tmp_path, [_failed(5), _failed(12), _passed(19)], n)
    assert n.events() == ["flip_write_recovered"]
    assert _weather(tmp_path)["recovery_pending"] is False


def test_with_no_previous_state_a_recovery_goes_out_only_for_an_open_incident(
    tmp_path: Path,
) -> None:
    """The artifact lost (a new host, a wiped data dir): never orphan an open incident,
    and never send a recovery for one that is not open (the store says which)."""
    rows = [_failed(5), _failed(12), _passed(19)]
    open_incident = _Notifier()
    assert _run(tmp_path / "a", rows, open_incident, _Ack(False)) == 0
    assert open_incident.events() == ["flip_write_recovered"]
    none_open = _Notifier()
    assert _run(tmp_path / "b", rows, none_open, _Ack(True)) == 0
    assert none_open.sent == []


def test_control_a_domain_that_never_failed_sends_nothing(tmp_path: Path) -> None:
    n = _Notifier()
    assert _run(tmp_path, [_passed(19)], n) == 0 and n.sent == []


# ── item 7: the threshold's comparator, and the exit across domains ──────────────


def test_a_streak_of_three_still_pages_then_recovers(tmp_path: Path) -> None:
    """``>=`` → ``==`` in Streak.pages survived: at 3 it stopped paging and never
    recovered."""
    n = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12), _failed(19)], n) == DETECTED_EXIT_CODE
    assert n.events() == ["flip_write_failed"]
    rec = _Notifier()
    assert _run(tmp_path, [_failed(5), _failed(12), _failed(19), _passed(26)], rec) == 0
    assert rec.events() == ["flip_write_recovered"]


def test_a_paging_domain_sorted_before_a_quiet_one_still_exits_detected(tmp_path: Path) -> None:
    """``pages = pages or paged`` → ``pages = paged`` survived: crypto (first) pages,
    weather (last) does not, and the run exited clean."""
    rows = [_failed(5, "crypto"), _failed(12, "crypto"), _failed(5)]
    assert _run(tmp_path, rows, _Notifier()) == DETECTED_EXIT_CODE


# ── item 8: a crash still writes the artifact; the state is validated; lookback > 0 ─


def test_a_detector_crash_still_writes_the_artifact_and_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(rows: Any) -> Any:
        raise RuntimeError("detector bug")

    monkeypatch.setattr(S, "flip_streaks", boom)
    assert _run(tmp_path, [_failed(5), _failed(12)], _Notifier()) == 1
    assert "RuntimeError: detector bug" in _artifact(tmp_path)["error"]


@pytest.mark.parametrize(
    "state",
    [{"domains": {"weather": "junk"}}, {"domains": {"weather": {"paged": "yes"}}},
     {"domains": {"weather": {"paged": True, "watermark": "not a time"}}}, {"domains": []}],
    ids=["not-an-object", "paged-not-bool", "bad-watermark", "no-map"],
)  # fmt: skip
def test_a_malformed_state_degrades_to_no_state_with_a_warning(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, state: dict[str, Any]
) -> None:
    (tmp_path / "watch.json").write_text(json.dumps(state))
    n = _Notifier()
    with caplog.at_level(logging.WARNING, logger="flip_write_watch"):
        assert _run(tmp_path, [_failed(5), _failed(12)], n) == DETECTED_EXIT_CODE
    assert n.events() == ["flip_write_failed"]  # an entry page, as with no state
    assert any("no previous state" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("days", ["0", "-5"])
def test_the_lookback_must_be_positive(tmp_path: Path, days: str) -> None:
    with pytest.raises(SystemExit) as exc:
        S.main(["--artifact", str(tmp_path / "w.json"), "--lookback-days", days],
               _db=_Db([]), _notify=_Notifier(), _ack=_Ack())  # fmt: skip
    assert exc.value.code == 2


# ── item 13: malformed evidence is warned about ─────────────────────────────────


def test_malformed_write_failure_rows_are_counted_and_warned(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="flip_write_watch"):
        assert _run(tmp_path, [], _Notifier(), malformed={"weather": 2}) == 0
    assert _artifact(tmp_path)["malformed_write_failures"] == {"weather": 2}
    assert any("cannot read" in r.getMessage() and "weather" in r.getMessage()
               for r in caplog.records)  # fmt: skip


def test_an_unreadable_archive_is_the_detector_breaking(tmp_path: Path) -> None:
    """It cannot rule a streak out, so it is not "clean": exit 1."""
    assert _run(tmp_path, [], _Notifier(), down=True) == 1


# ── the unit and the registrations ──────────────────────────────────────────────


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


# ── item 3, through the REAL IncidentIngress (no seams) ─────────────────────────


class _Store:
    """``IncidentStore`` modelled: active rows per (event_type, domain), a recovery that
    schedules their close, and the acknowledgement read."""

    def __init__(self) -> None:
        self.rows: dict[int, dict[str, Any]] = {}
        self.fail_close = False
        #: the close is accepted but not scheduled (e.g. the row left the active states
        #: under us): no error, and nothing is on the close path
        self.ignore_close = False

    def record(self, *, signature_hash: str, event_type: str, domain: Any, **kw: Any) -> Any:
        from sibyl.monitoring.incident_store import IncidentUpsert

        for i, r in self.rows.items():
            if r["sig"] == signature_hash:
                r["count"] += 1
                r["closing"] = False  # a later fault cancels a scheduled close
                return IncidentUpsert(id=i, occurrence_count=r["count"], inserted=False)
        i = len(self.rows) + 1
        self.rows[i] = {"sig": signature_hash, "type": event_type, "domain": domain,
                        "count": 1, "closing": False}  # fmt: skip
        return IncidentUpsert(id=i, occurrence_count=1, inserted=True)

    def active_incident(self, event_type: str, domain: Any) -> int | None:
        ids = self.active_incidents(event_type, domain)
        return ids[-1] if ids else None

    def active_incidents(self, event_type: str, domain: Any) -> list[int]:
        return [i for i, r in self.rows.items() if (r["type"], r["domain"]) == (event_type, domain)]

    def schedule_close(self, incident_id: int) -> bool:
        if self.fail_close:
            raise ConnectionError("incidents: connection reset")
        if self.ignore_close:
            return False
        self.rows[incident_id]["closing"] = True
        return True

    def unacknowledged_incidents(self, event_type: str, domain: Any) -> list[int]:
        return [i for i in self.active_incidents(event_type, domain)
                if not self.rows[i]["closing"]]  # fmt: skip


@pytest.fixture
def real_ingress(monkeypatch: pytest.MonkeyPatch) -> _Store:
    """Incidents ON, through a real IncidentIngress; NO Slack configured, so
    ``notify_sync`` returns True without ever calling its incident hook (the verify's
    point: its True is not the incident's acknowledgement)."""
    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import IncidentIngress
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector

    store = _Store()
    ingress = IncidentIngress(store, DryRunProjector())
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    for var in ("SIBYL_WEBHOOK_URLS", "SLACK_WEBHOOK_URL", "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: ingress)
    return store


def _real(tmp_path: Path, rows: list[dict[str, Any]]) -> int:
    return S.main(["--artifact", str(tmp_path / "watch.json")], _db=_Db(rows))


def test_the_page_opens_an_incident_and_the_recovery_schedules_its_close(
    tmp_path: Path, real_ingress: _Store
) -> None:
    assert _real(tmp_path, [_failed(5), _failed(12)]) == DETECTED_EXIT_CODE
    (incident,) = real_ingress.active_incidents("flip_write_failed", "weather")
    assert real_ingress.rows[incident]["closing"] is False
    assert _real(tmp_path, [_failed(5), _failed(12), _passed(19)]) == 0
    assert real_ingress.rows[incident]["closing"] is True
    assert _weather(tmp_path)["recovery_pending"] is False


def test_an_incident_store_failing_the_close_keeps_the_recovery_pending(
    tmp_path: Path, real_ingress: _Store
) -> None:
    """Slack OK (nothing to send), the incident store failing: 142c7732f cleared
    recovery_pending on notify_sync's True, and the TTL-excluded incident stayed open."""
    _real(tmp_path, [_failed(5), _failed(12)])
    rows = [_failed(5), _failed(12), _passed(19)]
    real_ingress.fail_close = True
    _real(tmp_path, rows)
    assert _weather(tmp_path)["recovery_pending"] is True
    real_ingress.fail_close = False
    _real(tmp_path, rows)
    assert _weather(tmp_path)["recovery_pending"] is False
    (incident,) = real_ingress.active_incidents("flip_write_failed", "weather")
    assert real_ingress.rows[incident]["closing"] is True


def test_a_recovery_delivered_without_its_close_scheduled_stays_pending(
    tmp_path: Path, real_ingress: _Store
) -> None:
    """The ingress raised nothing and Slack took it, yet no open row is on the close
    path: only reading the store back can tell. Pending until it is."""
    _real(tmp_path, [_failed(5), _failed(12)])
    rows = [_failed(5), _failed(12), _passed(19)]
    real_ingress.ignore_close = True
    _real(tmp_path, rows)
    assert _weather(tmp_path)["recovery_pending"] is True
    real_ingress.ignore_close = False
    _real(tmp_path, rows)
    assert _weather(tmp_path)["recovery_pending"] is False
