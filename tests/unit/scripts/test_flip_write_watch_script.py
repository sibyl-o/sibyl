"""#2427's runner, round 3: THE INCIDENT STORE IS THE TRUTH.

Every test here drives the REAL ``main()`` through the REAL ``IncidentIngress`` (incidents
on, NO Slack configured) over a modelled ``IncidentStore`` (``_Store``: the upsert on the
open signature, the payload refreshed on every re-fire, a scheduled close, an operator's
close, ``latest_incidents``). Nothing local is read back: the runner decides from the
archive and the store alone. Exit codes follow the detector contract
(``monitoring/exit_contract.py``): 0 clean, 42 detected, 1 the detector broke.

Round-3 reds (tau's rule on 4dfe51a7e): DeepSeek's sequence (a recovery pending, then a
new failure: NO recovery, the incident stays open); a failed page retried next run; a
store read error; window expiry beside an open incident; two failures at one instant; an
operator close with no new evidence (no re-page), and with one (re-page)."""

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
    return (_OCT1 + timedelta(days=day - 1)).isoformat()


def _failed(day: int, domain: str = "weather", pgcode: str | None = "42P01",
            exc: str = "UndefinedTable", *, vid: int | None = None,
            in_window: bool = True) -> dict[str, Any]:  # fmt: skip
    return {"verdict_id": vid if vid is not None else day * 10, "domain": domain,
            "subject_id": "weather_blend_x", "outcome": "INSUFFICIENT", "decided_at": _day(day),
            "idempotency_key": f"auto_promote|{domain}|weather_blend_x|3|w|bar:d|run:{_day(day)}",
            "write_failure": {"kind": "registry_write_failed", "exc_type": exc,
                              "pgcode": pgcode, "constraint": None, "errno": None,
                              "message": "boom"},
            "_in_window": in_window}  # fmt: skip


def _passed(day: int, domain: str = "weather", *, in_window: bool = True) -> dict[str, Any]:
    return {"verdict_id": day * 10 + 1, "domain": domain, "subject_id": "weather_blend_y",
            "outcome": "PASS", "decided_at": _day(day),
            "idempotency_key": f"auto_promote|{domain}|weather_blend_y|3|p|bar:d",
            "write_failure": None, "_in_window": in_window}  # fmt: skip


class _Db:
    """The verdict archive: a row is returned when it is in the lookback window OR its
    verdict_id reaches the open incident's paged failure (ATTEMPTS_SQL's two arms)."""

    def __init__(self, rows: list[dict[str, Any]], *, down: bool = False,
                 malformed: dict[str, int] | None = None) -> None:  # fmt: skip
        self.rows, self.down, self.malformed = rows, down, malformed or {}
        self.reach: list[int] = []

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        if self.down:
            raise ConnectionError("could not connect to server")
        if "count(*)" in query:
            return [{"domain": d, "n": n} for d, n in self.malformed.items()]
        _days, reach = params
        self.reach.append(reach)
        return [
            {k: v for k, v in r.items() if k != "_in_window"}
            for r in self.rows
            if r["_in_window"] or r["verdict_id"] >= reach
        ]


class _Store:
    """``IncidentStore`` modelled: upsert-or-bump on the open signature (the payload
    refreshed on every re-fire, a re-fault cancels a scheduled close), a scheduled close,
    an operator's close, and ``latest_incidents`` (per domain, the latest row, any state).
    Faults: ``fail_record`` (the page raises in the ingress), ``fail_close`` (the recovery
    raises), ``ignore_close`` (accepted, not scheduled), ``fail_read`` (the truth read)."""

    def __init__(self) -> None:
        self.rows: dict[int, dict[str, Any]] = {}
        self.fail_record = self.fail_close = self.ignore_close = self.fail_read = False

    def record(self, *, signature_hash: str, event_type: str, domain: Any,
               payload: dict[str, Any], **kw: Any) -> Any:  # fmt: skip
        from sibyl.monitoring.incident_store import IncidentUpsert

        if self.fail_record:
            raise ConnectionError("incidents: connection reset")
        for i, r in self.rows.items():
            if r["sig"] == signature_hash and r["state"] == "open":
                r["count"] += 1
                r["closing"] = False
                r["payload"] = payload
                return IncidentUpsert(id=i, occurrence_count=r["count"], inserted=False)
        i = len(self.rows) + 1
        self.rows[i] = {"sig": signature_hash, "type": event_type, "domain": domain,
                        "count": 1, "closing": False, "state": "open", "payload": payload}  # fmt: skip
        return IncidentUpsert(id=i, occurrence_count=1, inserted=True)

    def active_incident(self, event_type: str, domain: Any) -> int | None:
        ids = self.active_incidents(event_type, domain)
        return ids[-1] if ids else None

    def active_incidents(self, event_type: str, domain: Any) -> list[int]:
        return [i for i, r in self.rows.items()
                if (r["type"], r["domain"], r["state"]) == (event_type, domain, "open")]  # fmt: skip

    def schedule_close(self, incident_id: int) -> bool:
        if self.fail_close:
            raise ConnectionError("incidents: connection reset")
        if self.ignore_close:
            return False
        self.rows[incident_id]["closing"] = True
        return True

    def operator_close(self, incident_id: int) -> None:
        self.rows[incident_id]["state"] = "resolved"

    def latest_incidents(self, event_type: str) -> list[dict[str, Any]]:
        if self.fail_read:
            raise ConnectionError("incidents: statement timeout")
        latest: dict[Any, int] = {}
        for i, r in self.rows.items():
            if r["type"] == event_type:
                latest[r["domain"]] = max(i, latest.get(r["domain"], 0))
        return [{"id": i, "domain": d, "state": self.rows[i]["state"],
                 "active": self.rows[i]["state"] == "open", "closing": self.rows[i]["closing"],
                 "payload": self.rows[i]["payload"]} for d, i in latest.items()]  # fmt: skip

    def open_rows(self, domain: str = "weather") -> list[dict[str, Any]]:
        return [r for r in self.rows.values() if r["domain"] == domain and r["state"] == "open"]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import IncidentIngress
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector

    st = _Store()
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    for var in ("SIBYL_WEBHOOK_URLS", "SLACK_WEBHOOK_URL", "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    ingress = IncidentIngress(st, DryRunProjector())
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: ingress)
    return st


class _Sent:
    """The REAL delivery (Slack none, the ingress driven directly), recorded."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, dict[str, Any], str]] = []

    def __call__(self, event_type: str, message: str, details: dict, severity: str) -> bool:
        self.sent.append((event_type, severity, details, message))
        return S._webhook_notify(event_type, message, details, severity)

    def events(self) -> list[str]:
        return [e for e, *_ in self.sent]


def _run(tmp_path: Path, rows: list[dict[str, Any]], sent: _Sent | None = None,
         db: _Db | None = None, **kw: Any) -> int:  # fmt: skip
    return S.main(["--artifact", str(tmp_path / "watch.json")], _db=db or _Db(rows, **kw),
                  _notify=sent or _Sent())  # fmt: skip


def _artifact(tmp_path: Path) -> dict[str, Any]:
    return json.loads((tmp_path / "watch.json").read_text())


def _recorded(store: _Store) -> int | None:
    (row,) = store.open_rows()
    return row["payload"]["details"]["failure_verdict_id"]


# ── the page ────────────────────────────────────────────────────────────────────


def test_a_streak_of_two_pages_and_the_incident_records_its_failure(
    tmp_path: Path, store: _Store
) -> None:
    sent = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12)], sent) == DETECTED_EXIT_CODE
    ((event, severity, details, _msg),) = sent.sent
    assert (event, severity, details["domain"], details["streak"]) == (
        "flip_write_failed", "critical", "weather", 2,
    )  # fmt: skip
    assert [f["pgcode"] for f in details["failures"]] == ["42P01", "42P01"]
    assert _recorded(store) == 120


def test_a_streak_of_one_does_not_page(tmp_path: Path, store: _Store) -> None:
    sent = _Sent()
    assert _run(tmp_path, [_failed(5)], sent) == 0
    assert sent.sent == [] and store.rows == {}


def test_a_standing_streak_is_not_re_sent_on_a_day_with_no_new_attempt(
    tmp_path: Path, store: _Store
) -> None:
    rows = [_failed(5), _failed(12)]
    first, second = _Sent(), _Sent()
    assert _run(tmp_path, rows, first) == DETECTED_EXIT_CODE
    assert _run(tmp_path, rows, second) == DETECTED_EXIT_CODE  # the finding still stands
    assert (first.events(), second.events()) == (["flip_write_failed"], [])


def test_a_new_failure_pages_again_and_the_incident_records_it(
    tmp_path: Path, store: _Store
) -> None:
    _run(tmp_path, [_failed(5), _failed(12)])
    again = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12), _failed(19)], again) == DETECTED_EXIT_CODE
    assert again.events() == ["flip_write_failed"]
    assert _recorded(store) == 190 and len(store.rows) == 1  # a bump, not a new incident


def test_two_failures_at_one_instant_are_two_failures(tmp_path: Path, store: _Store) -> None:
    """A timestamp watermark missed a failure sharing the paged one's instant."""
    _run(tmp_path, [_failed(5), _failed(12, vid=120)])
    twin = _Sent()
    rows = [_failed(5), _failed(12, vid=120), _failed(12, vid=121)]
    assert _run(tmp_path, rows, twin) == DETECTED_EXIT_CODE
    assert twin.events() == ["flip_write_failed"] and _recorded(store) == 121


@pytest.mark.parametrize("fault", ["raises", "store"], ids=["send-raises", "store-refuses"])
def test_a_failed_page_advances_nothing_and_is_retried_next_run(
    tmp_path: Path, store: _Store, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    rows = [_failed(5), _failed(12)]
    if fault == "raises":
        monkeypatch.setattr(S, "_webhook_notify", lambda *a: (_ for _ in ()).throw(OSError("x")))
    else:
        store.fail_record = True
    assert _run(tmp_path, rows) == DETECTED_EXIT_CODE
    assert store.rows == {} and _artifact(tmp_path)["domains"]["weather"]["page_sent"] is False
    monkeypatch.undo()
    store.fail_record = False
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    from sibyl.monitoring import incident_hook
    from sibyl.monitoring.incident_ingress import IncidentIngress
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector

    ingress = IncidentIngress(store, DryRunProjector())
    monkeypatch.setattr(incident_hook, "get_ingress", lambda: ingress)
    retry = _Sent()
    assert _run(tmp_path, rows, retry) == DETECTED_EXIT_CODE
    assert retry.events() == ["flip_write_failed"] and _recorded(store) == 120


def test_the_signature_is_one_per_domain_as_the_failure_types_accumulate(
    tmp_path: Path, store: _Store
) -> None:
    first = [_failed(5), _failed(12, pgcode="23514", exc="CheckViolation")]
    _run(tmp_path, first)
    sent = _Sent()
    _run(tmp_path, [*first, _failed(19, pgcode=None, exc="OperationalError")], sent)
    assert sent.events() == ["flip_write_failed"]
    assert len(store.rows) == 1 and store.rows[1]["count"] == 2
    assert sent.sent[0][2]["codes"] == ["23514", "42P01", "OperationalError"]


# ── an operator's close ─────────────────────────────────────────────────────────


def test_an_operator_close_with_no_new_failure_is_not_re_paged(
    tmp_path: Path, store: _Store
) -> None:
    rows = [_failed(5), _failed(12)]
    _run(tmp_path, rows)
    store.operator_close(1)
    quiet = _Sent()
    assert _run(tmp_path, rows, quiet) == DETECTED_EXIT_CODE
    assert quiet.sent == [] and store.open_rows() == []


def test_an_operator_close_then_a_new_failure_pages_a_new_incident(
    tmp_path: Path, store: _Store
) -> None:
    _run(tmp_path, [_failed(5), _failed(12)])
    store.operator_close(1)
    again = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12), _failed(19)], again) == DETECTED_EXIT_CODE
    assert again.events() == ["flip_write_failed"]
    assert len(store.rows) == 2 and _recorded(store) == 190


def test_an_operator_close_then_a_pass_sends_no_recovery_and_reaches_back_nothing(
    tmp_path: Path, store: _Store
) -> None:
    """A closed incident is no one's to recover, and it no longer bounds the scan."""
    from sibyl.monitoring import flip_write_watch as W

    _run(tmp_path, [_failed(5), _failed(12)])
    store.operator_close(1)
    db = _Db([_failed(5), _failed(12), _passed(19)])
    sent = _Sent()
    assert _run(tmp_path, [], sent, db=db) == 0
    assert sent.sent == [] and db.reach == [W._NO_REACH]


# ── recovery: a FULL clear, now, until the store shows the close scheduled ──────


def test_recovery_fires_on_a_full_clear_and_schedules_the_close(
    tmp_path: Path, store: _Store
) -> None:
    _run(tmp_path, [_failed(5), _failed(12)])
    sent = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12), _passed(19)], sent) == 0
    assert [(e, s) for e, s, _d, _m in sent.sent] == [("flip_write_recovered", "info")]
    assert store.rows[1]["closing"] is True


def test_a_recovery_with_the_close_already_scheduled_is_not_sent_again(
    tmp_path: Path, store: _Store
) -> None:
    _run(tmp_path, [_failed(5), _failed(12)])
    rows = [_failed(5), _failed(12), _passed(19)]
    _run(tmp_path, rows)
    again = _Sent()
    assert _run(tmp_path, rows, again) == 0 and again.sent == []


@pytest.mark.parametrize("fault", ["fail_close", "ignore_close"])
def test_a_recovery_is_retried_until_the_store_shows_the_close(
    tmp_path: Path, store: _Store, caplog: pytest.LogCaptureFixture, fault: str
) -> None:
    _run(tmp_path, [_failed(5), _failed(12)])
    rows = [_failed(5), _failed(12), _passed(19)]
    setattr(store, fault, True)
    with caplog.at_level(logging.WARNING, logger="flip_write_watch"):
        first = _Sent()
        _run(tmp_path, rows, first)
    assert first.events() == ["flip_write_recovered"] and store.rows[1]["closing"] is False
    assert any("not visible in the incident store" in r.getMessage() or "dispatch failed"
               in r.getMessage() for r in caplog.records)  # fmt: skip
    setattr(store, fault, False)
    retry = _Sent()
    _run(tmp_path, rows, retry)
    assert retry.events() == ["flip_write_recovered"] and store.rows[1]["closing"] is True


def test_deepseek_a_new_failure_after_a_pending_recovery_is_not_a_recovery(
    tmp_path: Path, store: _Store
) -> None:
    """A recovery whose close did not land, then a NEW failure: the clear is false now, so
    NO recovery is sent (142c7732f/d6e9049fd re-sent the pending one and closed the live
    incident), and the incident stays open."""
    _run(tmp_path, [_failed(5), _failed(12)])
    store.fail_close = True
    _run(tmp_path, [_failed(5), _failed(12), _passed(19)])
    store.fail_close = False
    after = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12), _passed(19), _failed(26)], after) == 0
    assert after.sent == []
    assert store.rows[1]["state"] == "open" and store.rows[1]["closing"] is False


def test_a_stale_pass_older_than_the_paged_failure_is_not_a_recovery(
    tmp_path: Path, store: _Store
) -> None:
    _run(tmp_path, [_passed(3), _failed(5), _failed(12)])
    sent = _Sent()
    assert _run(tmp_path, [_passed(3)], sent) == 0
    assert sent.sent == [] and store.rows[1]["closing"] is False


def test_a_streak_of_three_still_pages_then_recovers(tmp_path: Path, store: _Store) -> None:
    """``>=`` → ``==`` in Streak.pages: at 3 it stopped paging and never recovered."""
    sent = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12), _failed(19)], sent) == DETECTED_EXIT_CODE
    rec = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12), _failed(19), _passed(26)], rec) == 0
    assert (sent.events(), rec.events()) == (["flip_write_failed"], ["flip_write_recovered"])


# ── a window expiry never closes anything ───────────────────────────────────────


def test_failures_out_of_the_window_are_still_read_back_to_the_paged_one(
    tmp_path: Path, store: _Store
) -> None:
    """The failures age out of the lookback: the scan reaches back to the incident's paged
    failure (verdict_id 120), so the domain is still judged, nothing closes, and only a
    PASS newer than it recovers."""
    _run(tmp_path, [_failed(5), _failed(12)])
    aged = [_failed(5, in_window=False), _failed(12, in_window=False)]
    db = _Db(aged)
    quiet = _Sent()
    assert _run(tmp_path, [], quiet, db=db) == 0
    assert db.reach == [120] and quiet.sent == [] and store.rows[1]["closing"] is False
    rec = _Sent()
    assert _run(tmp_path, [], rec, db=_Db([*aged, _passed(200)])) == 0
    assert rec.events() == ["flip_write_recovered"]


def test_with_no_open_incident_the_scan_reaches_nothing_extra(
    tmp_path: Path, store: _Store
) -> None:
    from sibyl.monitoring import flip_write_watch as W

    db = _Db([_failed(5)])
    _run(tmp_path, [], db=db)
    assert db.reach == [W._NO_REACH]


# ── the truth unavailable: exit 1, nothing sent ─────────────────────────────────


def test_a_store_read_error_sends_nothing_and_exits_1(tmp_path: Path, store: _Store) -> None:
    store.fail_read = True
    sent = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12)], sent) == 1
    assert sent.sent == [] and store.rows == {}
    assert "incident store could not be read" in _artifact(tmp_path)["error"]


def test_incidents_disabled_is_the_truth_unavailable(
    tmp_path: Path, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "0")
    sent = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12)], sent) == 1
    assert sent.sent == []


def test_an_unreadable_archive_is_the_detector_breaking(tmp_path: Path, store: _Store) -> None:
    assert _run(tmp_path, [], down=True) == 1


def test_a_detector_crash_writes_the_cache_and_exits_1(
    tmp_path: Path, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(rows: Any) -> Any:
        raise RuntimeError("detector bug")

    monkeypatch.setattr(S, "flip_streaks", boom)
    assert _run(tmp_path, [_failed(5), _failed(12)]) == 1
    assert "RuntimeError: detector bug" in _artifact(tmp_path)["error"]


def test_the_artifact_is_never_read_back(tmp_path: Path, store: _Store) -> None:
    """A write-only cache: garbage in it changes no decision."""
    (tmp_path / "watch.json").write_text('{"domains": {"weather": {"paged": true}}}')
    sent = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12)], sent) == DETECTED_EXIT_CODE
    assert sent.events() == ["flip_write_failed"]


# ── exit across domains, malformed evidence, the lookback ───────────────────────


def test_a_paging_domain_sorted_before_a_quiet_one_still_exits_detected(
    tmp_path: Path, store: _Store
) -> None:
    rows = [_failed(5, "crypto"), _failed(12, "crypto"), _failed(5)]
    assert _run(tmp_path, rows) == DETECTED_EXIT_CODE


def test_malformed_write_failure_rows_are_counted_and_warned(
    tmp_path: Path, store: _Store, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="flip_write_watch"):
        assert _run(tmp_path, [], malformed={"weather": 2}) == 0
    assert _artifact(tmp_path)["malformed_write_failures"] == {"weather": 2}
    assert any("cannot read" in r.getMessage() and "weather" in r.getMessage()
               for r in caplog.records)  # fmt: skip


@pytest.mark.parametrize("days", ["0", "-5"])
def test_the_lookback_must_be_positive(tmp_path: Path, days: str) -> None:
    with pytest.raises(SystemExit) as exc:
        S.main(["--artifact", str(tmp_path / "w.json"), "--lookback-days", days],
               _db=_Db([]), _notify=_Sent())  # fmt: skip
    assert exc.value.code == 2


# ── the unit and the registrations ──────────────────────────────────────────────


def test_the_unit_blesses_the_detection_code_and_alerts_on_its_own_failure() -> None:
    unit = (Path(__file__).resolve().parents[3] / "deploy" / "systemd-user"
            / "sibyl-flip-write-watch.service").read_text()  # fmt: skip
    (line,) = [ln for ln in unit.splitlines() if ln.startswith("SuccessExitStatus=")]
    blessed = set(line.split("=", 1)[1].split())
    # a detection is success; a crash (1) is NOT, so it fails the unit on its own ...
    assert str(DETECTED_EXIT_CODE) in blessed and "1" not in blessed
    # ... and a failed run (which sends nothing by construction) is SEEN: the instant alert
    assert "OnFailure=sibyl-alert@%N.service" in unit.splitlines()
    assert "scripts/flip_write_watch.py" in unit


@pytest.mark.parametrize("event", ["flip_write_failed", "flip_write_recovered"])
def test_both_events_are_registered_so_they_are_delivered_at_all(event: str) -> None:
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
