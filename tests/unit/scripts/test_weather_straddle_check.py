"""``scripts/weather_straddle_check.py``: the timer's wrapper around the straddle probe
(#2436). It prints the findings, pages on CRITICAL and WARN with the hours left, and
maps the result onto the house exit contract: 0 clean, 42 detected, 1 broken.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from sibyl.doctor.probe import Finding, Severity, SkipProbe

REPO_ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location(
    "_weather_straddle_check", REPO_ROOT / "scripts" / "weather_straddle_check.py"
)
assert _spec is not None and _spec.loader is not None
mod = importlib.util.module_from_spec(_spec)
sys.modules["_weather_straddle_check"] = mod
_spec.loader.exec_module(mod)


def _finding(severity: Severity, **measured) -> Finding:
    return Finding(
        probe="weather_straddle",
        severity=severity,
        headline=f"{severity.label} headline",
        measured={"events_checked": 3, **measured},
        remedy="the runbook",
    )


CRITICAL = _finding(
    Severity.CRITICAL,
    events_partial=1,
    hours_to_as_of=6.83,
    as_of_earliest="2026-10-05T06:49:51+00:00",
    partial_events=[{"event": "WX:DAILY_HIGH:2026-10-03:NY", "unsettled_legs": ["KXHIGHNY-26OCT03-T74"]}],
)  # fmt: skip
WARN = _finding(
    Severity.WARN,
    events_split=1,
    last_as_of="2026-09-28T06:51:11+00:00",
    split_events=[{"event": "WX:DAILY_HIGH:2026-09-26:MIA"}],
)
OK = _finding(Severity.OK, events_partial=0, events_split=0)


class _Probe:
    name = "weather_straddle"
    summary = "stub"

    def __init__(self, findings=(), raises=None):
        self._findings, self._raises = list(findings), raises

    def run(self):
        if self._raises is not None:
            raise self._raises
        return self._findings


@pytest.fixture
def pages(monkeypatch):
    sent: list[dict] = []

    class _Notifier:
        @classmethod
        def from_env(cls):
            return cls()

        def notify_sync(self, event_type, message, details=None, *, severity=None):
            sent.append({"event_type": event_type, "message": message, "details": details,
                         "severity": severity})  # fmt: skip
            return True

    monkeypatch.setattr(mod, "_notifier", lambda: _Notifier.from_env())
    return sent


def _run(monkeypatch, probe, argv=()):
    monkeypatch.setattr(mod, "_make_probe", lambda: probe)
    return mod.main(list(argv))


def test_a_partial_event_pages_critical_with_the_hours_left_and_exits_42(
    monkeypatch, pages, capsys
):
    assert _run(monkeypatch, _Probe([CRITICAL])) == 42
    (page,) = pages
    assert page["severity"] == "critical" and page["event_type"] == "system"
    assert "6.8 h" in page["message"] and "WX:DAILY_HIGH:2026-10-03:NY" in page["message"]
    assert "2026-10-05T06:49:51+00:00" in page["message"]
    assert "CRITICAL" in capsys.readouterr().out


def test_a_split_event_pages_warning_and_exits_42(monkeypatch, pages):
    assert _run(monkeypatch, _Probe([WARN])) == 42
    (page,) = pages
    assert page["severity"] == "warning"
    assert "WX:DAILY_HIGH:2026-09-26:MIA" in page["message"]


def test_both_page_once_each(monkeypatch, pages):
    assert _run(monkeypatch, _Probe([CRITICAL, WARN])) == 42
    assert [p["severity"] for p in pages] == ["critical", "warning"]


def test_control_clean_exits_0_and_pages_nothing(monkeypatch, pages, capsys):
    assert _run(monkeypatch, _Probe([OK])) == 0
    assert pages == []
    assert "OK" in capsys.readouterr().out


def test_no_alert_still_exits_42_and_pages_nothing(monkeypatch, pages):
    assert _run(monkeypatch, _Probe([CRITICAL]), ["--no-alert"]) == 42
    assert pages == []


@pytest.mark.parametrize(
    "raises",
    [SkipProbe("database unreachable (OperationalError: refused)"), RuntimeError("boom")],
    ids=["skip", "crash"],
)
def test_a_probe_that_cannot_read_exits_1_never_0(monkeypatch, pages, raises, caplog):
    """On the host this runs on, a skip is a broken read, not an all-clear: exit 1
    fails the unit (42 and 0 are the only statuses it blesses)."""
    assert _run(monkeypatch, _Probe(raises=raises)) == 1
    assert pages == []
    assert any(r.levelname == "ERROR" for r in caplog.records)


def test_a_page_that_fails_to_send_keeps_the_exit_42(monkeypatch):
    class _Broken:
        def notify_sync(self, *a, **k):
            raise ConnectionError("slack down")

    monkeypatch.setattr(mod, "_notifier", lambda: _Broken())
    assert _run(monkeypatch, _Probe([CRITICAL])) == 42
