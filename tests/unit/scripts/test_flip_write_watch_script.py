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
import sys
from contextlib import contextmanager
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
    sys.modules[spec.name] = mod  # a dataclass resolves its module through sys.modules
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
                 malformed: dict[str, int] | None = None, lock_ok: bool = True,
                 commit_error: Exception | None = None,
                 lock_error: Exception | None = None) -> None:  # fmt: skip
        self.rows, self.down, self.malformed = rows, down, malformed or {}
        self.reach: list[int] = []
        self.lock_ok = lock_ok
        self.locks: list[str] = []
        self.commit_error, self.lock_error = commit_error, lock_error

    def fetch_all_dicts(self, query: str, params: Any = None) -> list[dict[str, Any]]:
        if self.down:
            raise ConnectionError("could not connect to server")
        if "count(*)" in query:
            return [{"domain": d, "n": n} for d, n in self.malformed.items()]
        _days, _days2, floor = params
        self.reach.append(floor)
        return [
            {**{k: v for k, v in r.items() if k != "_in_window"}, "in_window": r["_in_window"]}
            for r in self.rows
            if r["_in_window"] or r["verdict_id"] >= floor
        ]

    @contextmanager
    def transaction(self) -> Any:
        """The run lock's transaction: ``pg_try_advisory_xact_lock`` answers ``lock_ok``."""
        db = self

        class _Cur:
            def execute(self, query: str, params: Any = None) -> None:
                assert "pg_try_advisory_xact_lock" in query, query
                db.locks.append(params[0])
                if db.lock_error is not None:
                    raise db.lock_error

            def fetchone(self) -> Any:
                return (db.lock_ok,)

        class _Conn:
            @contextmanager
            def cursor(self) -> Any:
                yield _Cur()

        yield _Conn()
        # ``Database.transaction`` COMMITs as the with-block exits: a dropped connection
        # raises HERE, after the whole run (dispatch included).
        if self.commit_error is not None:
            raise self.commit_error


class _Store:
    """``IncidentStore`` modelled: upsert-or-bump on the open signature (the payload
    refreshed on every re-fire, a re-fault cancels a scheduled close), a scheduled close,
    an operator's close, the sweep's close, and ``latest_incidents`` (per domain, the
    latest row, any state, with its ``close_reason``).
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
                        "count": 1, "closing": False, "state": "open", "payload": payload,
                        "close_reason": None}  # fmt: skip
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
        self.rows[incident_id].update(state="resolved", close_reason="operator_resolved")

    def sweep_close(self, incident_id: int) -> None:
        """The hysteresis sweep closing a row whose close was scheduled."""
        assert self.rows[incident_id]["closing"], "the sweep closes only a scheduled close"
        self.rows[incident_id].update(state="resolved", close_reason="auto_resolved")

    def latest_incidents(self, event_type: str) -> list[dict[str, Any]]:
        if self.fail_read:
            raise ConnectionError("incidents: statement timeout")
        latest: dict[Any, int] = {}
        for i, r in self.rows.items():
            if r["type"] == event_type:
                latest[r["domain"]] = max(i, latest.get(r["domain"], 0))
        return [{"id": i, "domain": d, "state": self.rows[i]["state"],
                 "active": self.rows[i]["state"] == "open", "closing": self.rows[i]["closing"],
                 "payload": self.rows[i]["payload"],
                 "close_reason": self.rows[i].get("close_reason")}
                for d, i in latest.items()]  # fmt: skip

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
    assert store.rows == {}
    assert _artifact(tmp_path)["domains"]["weather"]["page_sent"]["incident"] is False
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


def _sections(name: str) -> dict[str, list[str]]:
    """A unit file's sections and their non-comment lines (a line scan: presence only)."""
    path = Path(__file__).resolve().parents[3] / "deploy" / "systemd-user" / name
    out: dict[str, list[str]] = {}
    current = None
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            current = out.setdefault(line[1:-1], [])
        elif current is not None and line and not line.startswith("#"):
            current.append(line)
    return out


def test_the_service_runs_only_from_its_timer_never_at_boot() -> None:
    """tau, 2026-09-30, after #2448's deploy: ``sync_user_units`` AUTO-ENABLES a new
    service carrying ``WantedBy=default.target``, which linked the watch to every boot and
    login. At boot the database may not be up: exit 1, an OnFailure alert on every reboot.
    The service is timer-triggered, so it carries no ``[Install]`` (static); the timer does."""
    assert "Install" not in _sections("sibyl-flip-write-watch.service")
    assert _sections("sibyl-flip-write-watch.timer").get("Install") == ["WantedBy=timers.target"]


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


# ═══ Round 3's fold (tau, on the round-3 panel) ═══════════════════════════════════


def _incident(store: _Store, domain: str, recorded: Any, *, sig: str | None = None) -> int:
    """An active incident as the store holds it (a hand-placed or legacy one when
    ``recorded`` is not an int)."""
    i = len(store.rows) + 1
    details = {} if recorded is None else {"failure_verdict_id": recorded}
    store.rows[i] = {"sig": sig or f"s{i}", "type": "flip_write_failed", "domain": domain,
                     "count": 1, "closing": False, "state": "open",
                     "payload": {"message": "m", "details": details}}  # fmt: skip
    return i


def test_m1_one_domain_s_aged_incident_never_pulls_another_domain_s_aged_rows(
    tmp_path: Path, store: _Store
) -> None:
    """DeepSeek's CRITICAL: weather open and aged (recorded 500); crypto has two AGED
    failures (1001, 1002) and no incident. The global floor fetched crypto's aged rows too
    and paged a quiet domain. Per domain: crypto sends nothing."""
    _incident(store, "weather", 500)
    rows = [
        _failed(5, vid=500, in_window=False),
        _failed(6, "crypto", vid=1001, in_window=False),
        _failed(7, "crypto", vid=1002, in_window=False),
    ]
    sent = _Sent()
    assert _run(tmp_path, [], sent, db=_Db(rows)) == 0
    assert sent.sent == []


def test_m1_two_open_incidents_the_lower_one_still_re_pages(tmp_path: Path, store: _Store) -> None:
    """Recorded 50 (weather) and 300 (crypto). Weather's aged paged failure (50) plus a new
    failure in the window is a streak of 2 → re-page. A floor at the MAX (300) loses 50."""
    _incident(store, "weather", 50)
    _incident(store, "crypto", 300)
    rows = [_failed(5, vid=50, in_window=False), _failed(40, vid=400),
            _failed(30, "crypto", vid=300, in_window=False)]  # fmt: skip
    sent = _Sent()
    assert _run(tmp_path, [], sent, db=_Db(rows)) == DETECTED_EXIT_CODE
    assert [d["domain"] for e, _s, d, _m in sent.sent] == ["weather"]


def test_m2_a_later_domain_s_bad_data_sends_nothing_at_all(
    tmp_path: Path, store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two-phase: crypto would page, weather's decision raises → exit 1, NOTHING sent
    (the loop used to page crypto before weather broke the run)."""
    real = S._decide

    def decide(domain: str, streak: Any, incident: Any) -> Any:
        if domain == "weather":
            raise ValueError("bad data")
        return real(domain, streak, incident)

    monkeypatch.setattr(S, "_decide", decide)
    sent = _Sent()
    rows = [_failed(5, "crypto"), _failed(12, "crypto"), _failed(5), _failed(12)]
    assert _run(tmp_path, rows, sent) == 1
    assert sent.sent == [] and store.rows == {}
    assert "detector raised" in _artifact(tmp_path)["error"]


def test_m2_a_failed_re_read_after_dispatch_exits_1_saying_sends_may_have_happened(
    tmp_path: Path, store: _Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls = {"n": 0}
    real = store.latest_incidents

    def flaky(event_type: str) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise ConnectionError("incidents: gone")
        return real(event_type)

    monkeypatch.setattr(store, "latest_incidents", flaky)
    sent = _Sent()
    with caplog.at_level(logging.ERROR, logger="flip_write_watch"):
        assert _run(tmp_path, [_failed(5), _failed(12)], sent) == 1
    assert sent.events() == ["flip_write_failed"]  # it DID go out
    assert any("MAY have happened" in r.getMessage() for r in caplog.records)
    assert "may have happened" in _artifact(tmp_path)["error"]


def test_m3_a_run_already_holding_the_lock_means_this_one_sends_nothing(
    tmp_path: Path, store: _Store
) -> None:
    db = _Db([_failed(5), _failed(12)], lock_ok=False)
    sent = _Sent()
    assert _run(tmp_path, [], sent, db=db) == 1
    assert sent.sent == [] and store.rows == {} and db.reach == []  # not even read
    assert db.locks == [S.RUN_LOCK_KEY]
    assert "holds the run lock" in _artifact(tmp_path)["error"]


def test_m3_the_lock_is_taken_on_every_run(tmp_path: Path, store: _Store) -> None:
    db = _Db([_failed(5)])
    assert _run(tmp_path, [], db=db) == 0
    assert db.locks == [S.RUN_LOCK_KEY]


def _logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records]


def test_the_lock_s_commit_failing_after_a_dispatch_says_sends_may_have_happened(
    tmp_path: Path, store: _Store, caplog: pytest.LogCaptureFixture
) -> None:
    db = _Db(
        [_failed(5), _failed(12)], commit_error=ConnectionError("server closed the connection")
    )
    sent = _Sent()
    with caplog.at_level(logging.ERROR, logger="flip_write_watch"):
        assert _run(tmp_path, [], sent, db=db) == 1
    assert sent.events() == ["flip_write_failed"] and store.open_rows()  # it DID go out
    assert any("MAY have happened" in m for m in _logged(caplog))
    assert not any("nothing is sent" in m for m in _logged(caplog))
    assert "may have happened" in _artifact(tmp_path)["error"]


def test_control_the_lock_refused_says_nothing_is_sent(
    tmp_path: Path, store: _Store, caplog: pytest.LogCaptureFixture
) -> None:
    db = _Db([_failed(5), _failed(12)], lock_ok=False)
    with caplog.at_level(logging.ERROR, logger="flip_write_watch"):
        assert _run(tmp_path, [], db=db) == 1
    assert any("nothing is sent" in m for m in _logged(caplog))
    assert not any("MAY have happened" in m for m in _logged(caplog))


def test_control_the_lock_s_commit_failing_with_nothing_to_send_says_nothing_is_sent(
    tmp_path: Path, store: _Store, caplog: pytest.LogCaptureFixture
) -> None:
    db = _Db([_failed(12)], commit_error=ConnectionError("server closed the connection"))
    sent = _Sent()
    with caplog.at_level(logging.ERROR, logger="flip_write_watch"):
        assert _run(tmp_path, [], sent, db=db) == 1
    assert sent.sent == []  # a streak of 1: nothing to send
    assert any("nothing is sent" in m for m in _logged(caplog))
    assert not any("MAY have happened" in m for m in _logged(caplog))
    # Only taking the lock may say the lock could not be taken; this ran under it.
    assert "could not be taken" not in _artifact(tmp_path)["error"]


def test_the_lock_s_select_raising_says_the_lock_could_not_be_taken(
    tmp_path: Path, store: _Store
) -> None:
    db = _Db([_failed(5), _failed(12)], lock_error=ConnectionError("server closed the connection"))
    sent = _Sent()
    assert _run(tmp_path, [], sent, db=db) == 1
    assert sent.sent == [] and store.rows == {} and db.reach == []  # not even read
    assert _artifact(tmp_path)["error"].startswith("the run lock could not be taken")


def test_m4_an_unreadable_watermark_refuses_recovery_and_warns_naming_the_incident(
    tmp_path: Path, store: _Store, caplog: pytest.LogCaptureFixture
) -> None:
    inc = _incident(store, "weather", None)
    sent = _Sent()
    with caplog.at_level(logging.WARNING, logger="flip_write_watch"):
        assert _run(tmp_path, [_failed(5), _passed(12)], sent) == 0
    assert sent.sent == [] and store.rows[inc]["closing"] is False
    assert any("no readable failure watermark" in r.getMessage() and f" {inc} " in r.getMessage()
               for r in caplog.records)  # fmt: skip


def test_m4_an_unreadable_watermark_still_pages_fail_open(tmp_path: Path, store: _Store) -> None:
    _incident(store, "weather", "not-a-number")
    sent = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12)], sent) == DETECTED_EXIT_CODE
    assert sent.events() == ["flip_write_failed"]


def test_m4_a_digit_string_watermark_is_read(tmp_path: Path, store: _Store) -> None:
    _incident(store, "weather", "120")
    sent = _Sent()
    assert _run(tmp_path, [_failed(5), _failed(12)], sent) == DETECTED_EXIT_CODE
    assert sent.sent == []  # 120 is already paged: standing


def test_m4b_an_unreadable_watermark_reads_its_domain_s_whole_history(
    tmp_path: Path, store: _Store
) -> None:
    """Nothing of that domain ages out while a human looks (verdict_id >= 0)."""
    _incident(store, "weather", None)
    db = _Db([_failed(5, vid=50, in_window=False), _failed(6, vid=60, in_window=False)])
    assert _run(tmp_path, [], db=db) == DETECTED_EXIT_CODE  # both aged failures read
    assert db.reach == [0]


def test_m6_a_page_in_the_store_that_slack_refused_warns_once(
    tmp_path: Path, store: _Store, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    from sibyl.monitoring import webhooks

    monkeypatch.setattr(webhooks.WebhookNotifier, "notify_sync", lambda self, *a, **k: False)
    with caplog.at_level(logging.WARNING, logger="flip_write_watch"):
        assert _run(tmp_path, [_failed(5), _failed(12)]) == DETECTED_EXIT_CODE
    assert _recorded(store) == 120  # it landed
    assert _artifact(tmp_path)["domains"]["weather"]["page_sent"] == {
        "slack": False,
        "incident": True,
    }
    warned = [r for r in caplog.records if "Slack did not take it" in r.getMessage()]
    assert len(warned) == 1 and "weather" in warned[0].getMessage()


def test_extract_entity_is_public_and_the_old_name_is_the_same() -> None:
    from sibyl.monitoring import incident_ingress as I

    assert I._extract_entity is I.extract_entity
    assert I.extract_entity({"model": "weather_blend_x"}) == "weather_blend_x"
