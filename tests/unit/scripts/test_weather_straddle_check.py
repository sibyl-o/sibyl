"""``scripts/weather_straddle_check.py``: the timer's wrapper around the straddle probe
(#2436). It prints the findings, pages CRITICAL (led by the hours left) and WARN, never
pages a NOTE, and maps the result onto the house exit contract: 0 clean, 42 detected and
paged, 1 broken (a probe that could not read or refused, or a page that was not delivered).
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

BASE = {
    "events_checked": 3,
    "hours_to_as_of": 6.5,
    "as_of_earliest": "2026-10-05T06:30:00+00:00",
    "rounds_basis": "state file: 1 recorded round(s) in /x.json",
}


def _finding(severity: Severity, **measured) -> Finding:
    return Finding(
        probe="weather_straddle",
        severity=severity,
        headline=f"{severity.label} headline",
        measured={**BASE, **measured},
        remedy="the runbook",
    )


def _events(n: int, prefix: str = "WX:DAILY_HIGH:2026-10-{:02d}:NY") -> list[dict]:
    return [
        {"event": prefix.format(d), "open_legs": [f"KXHIGHNY-26OCT{d:02d}-T74"]}
        for d in range(1, n + 1)
    ]


CRITICAL = _finding(Severity.CRITICAL, events_avoidable=1, avoidable_events=_events(1))
WARN = _finding(
    Severity.WARN,
    events_locked=1,
    events_lost=1,
    events_inferred_split=0,
    locked_events=[
        {"event": "WX:DAILY_HIGH:2026-09-26:MIA", "open_legs": ["KXHIGHMIA-26SEP26-T92"]}
    ],
    lost_events=[{"event": "WX:DAILY_HIGH:2026-09-27:CHI"}],
    inferred_split_events=[],
)
NOTE = _finding(Severity.NOTE, events_pending=1, pending_events=_events(1))
OK = _finding(Severity.OK)


class _Probe:
    name = "weather_straddle"
    summary = "stub"

    def __init__(self, findings=(), raises=None):
        self._findings, self._raises = list(findings), raises

    def run(self):
        if self._raises is not None:
            raise self._raises
        return self._findings


class _Pages(list):
    """The pages sent, and the notifier that sent them (``.notifier``)."""

    notifier: object


@pytest.fixture
def pages(monkeypatch):
    """The notifier's real signature; ``delivered`` is what notify_sync answers."""
    sent = _Pages()

    class _Notifier:
        delivered = True

        def notify_sync(self, event_type, message, details=None, *, severity=None):
            sent.append({"event_type": event_type, "message": message, "details": details,
                         "severity": severity})  # fmt: skip
            return self.delivered

    notifier = _Notifier()
    monkeypatch.setattr(mod, "_notifier", lambda: notifier)
    sent.notifier = notifier
    return sent


def _run(monkeypatch, probe, argv=()):
    monkeypatch.setattr(mod, "_make_probe", lambda: probe)
    return mod.main(list(argv))


def test_an_avoidable_event_pages_critical_led_by_the_hours_left_and_exits_42(
    monkeypatch, pages, capsys
):
    assert _run(monkeypatch, _Probe([CRITICAL])) == 42
    (page,) = pages
    assert page["severity"] == "critical" and page["event_type"] == "system"
    assert page["message"].startswith(
        "weather round in 6.5 h (earliest as_of 2026-10-05T06:30:00+00:00)"
    )
    # The names ride in the details the channel renders, never in the message the
    # incident signature is taken from (membership would split one episode).
    assert (
        "WX:DAILY_HIGH" not in page["message"]
        and "KXHIGH" not in page["message"].split("SELECT")[0]
    )
    assert (
        page["details"]["avoidable"] == "WX:DAILY_HIGH:2026-10-01:NY (open: KXHIGHNY-26OCT01-T74)"
    )
    assert "CRITICAL" in capsys.readouterr().out


def test_the_page_counts_the_events_it_does_not_name(monkeypatch, pages):
    many = _finding(Severity.CRITICAL, events_avoidable=12, avoidable_events=_events(10))
    assert _run(monkeypatch, _Probe([many])) == 42
    assert pages[0]["details"]["avoidable"].endswith("and 2 more")


def test_a_shared_event_pages_warning_naming_the_kind_and_basis(monkeypatch, pages):
    assert _run(monkeypatch, _Probe([WARN])) == 42
    (page,) = pages
    assert page["severity"] == "warning"
    assert "1 held by a recorded round" in page["message"]
    assert "1 in two recorded rounds of one challenger" in page["message"]
    assert "basis: state file: 1 recorded round(s)" in page["message"]
    assert "WX:DAILY_HIGH" not in page["message"].split("SELECT")[0]
    assert page["details"]["locked"] == "WX:DAILY_HIGH:2026-09-26:MIA (open: KXHIGHMIA-26SEP26-T92)"
    assert page["details"]["lost"] == "WX:DAILY_HIGH:2026-09-27:CHI"
    # A kind with no events is neither counted nor detailed.
    assert "split across the last trigger" not in page["message"]
    assert "inferred_split" not in page["details"]


def test_critical_and_warn_page_once_each(monkeypatch, pages):
    assert _run(monkeypatch, _Probe([CRITICAL, WARN])) == 42
    assert [p["severity"] for p in pages] == ["critical", "warning"]


def test_a_pending_note_is_printed_never_paged(monkeypatch, pages, capsys):
    assert _run(monkeypatch, _Probe([NOTE])) == 0
    assert pages == []
    assert "NOTE" in capsys.readouterr().out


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
    """On the host this runs on, a skip is a broken read, not an all-clear."""
    assert _run(monkeypatch, _Probe(raises=raises)) == 1
    assert pages == []
    assert any(r.levelname == "ERROR" for r in caplog.records)


def test_a_page_the_notifier_did_not_deliver_exits_1_and_still_prints(
    monkeypatch, pages, capsys, caplog
):
    """notify_sync answers False on a failed send (its HTTP errors do not raise): a
    detection nobody was told about must fail the unit, not bless it with 42."""
    pages.notifier.delivered = False
    assert _run(monkeypatch, _Probe([CRITICAL])) == 1
    assert "CRITICAL" in capsys.readouterr().out
    assert any("did not deliver" in r.getMessage() for r in caplog.records)


def test_a_page_that_raises_exits_1(monkeypatch):
    class _Broken:
        def notify_sync(self, *a, **k):
            raise ConnectionError("slack down")

    monkeypatch.setattr(mod, "_notifier", lambda: _Broken())
    assert _run(monkeypatch, _Probe([CRITICAL])) == 1


def test_one_undelivered_page_of_two_exits_1(monkeypatch, pages):
    answers = iter([True, False])
    monkeypatch.setattr(pages.notifier, "notify_sync",
                        lambda *a, **k: (pages.append(k), next(answers))[1])  # fmt: skip
    assert _run(monkeypatch, _Probe([CRITICAL, WARN])) == 1


def test_a_warn_page_counts_the_events_it_does_not_name(monkeypatch, pages):
    many = _finding(
        Severity.WARN, events_locked=12, events_lost=0, events_inferred_split=0,
        locked_events=[{"event": e["event"]} for e in _events(10)], lost_events=[],
        inferred_split_events=[],
    )  # fmt: skip
    assert _run(monkeypatch, _Probe([many])) == 42
    assert pages[0]["details"]["locked"].endswith("and 2 more")


class _Config:
    def __init__(self, *, enabled=True, urls=()):
        self.enabled, self.urls = enabled, list(urls)


@pytest.mark.parametrize(
    ("config", "token", "rc", "logged"),
    [
        (_Config(urls=["https://hooks.example.invalid/x"]), "", 42, None),  # a webhook URL
        (_Config(), "xoxb-present", 42, None),  # the severity's Slack channel and a token
        # neither: notify_sync would answer True, having sent nothing
        (_Config(), "", 1, "no critical page destination"),
        (
            _Config(enabled=False, urls=["https://hooks.example.invalid/x"]),
            "",
            1,
            "notifications are disabled",
        ),
    ],  # fmt: skip
    ids=["url", "slack-channel", "nowhere", "disabled"],
)
def test_a_page_with_no_destination_is_undelivered(
    monkeypatch, pages, caplog, config, token, rc, logged
):
    """notify_sync short-circuits to True when it has nowhere to send (its own check,
    mirrored): without this, a page to nowhere would exit 42 as delivered. Each cause
    is logged as itself."""
    pages.notifier.config = config
    monkeypatch.setenv("SLACK_BOT_TOKEN", token)
    monkeypatch.setattr("sibyl.monitoring.webhooks.channel_for_severity", lambda sev: "#ops")
    assert _run(monkeypatch, _Probe([CRITICAL])) == rc
    if logged is not None:
        messages = [r.getMessage() for r in caplog.records]
        assert pages == [] and any(logged in m for m in messages), messages


@pytest.mark.parametrize(
    ("finding", "rc"), [(CRITICAL, 1), (WARN, 42)], ids=["critical-has-none", "warning-has-one"]
)
def test_the_slack_channel_is_the_pages_own_severitys(monkeypatch, pages, caplog, finding, rc):
    """The channel is looked up for the page's severity: a critical page with no critical
    channel (and no webhook URL) is undelivered even when a warning channel exists."""
    pages.notifier.config = _Config()
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-present")
    monkeypatch.setattr(
        "sibyl.monitoring.webhooks.channel_for_severity",
        lambda sev: "#alerts" if sev == "warning" else None,
    )
    assert _run(monkeypatch, _Probe([finding])) == rc
    assert len(pages) == (1 if rc == 42 else 0)


@pytest.mark.parametrize(("moves", "rc"), [(True, 42), (False, 1)], ids=["sent", "sent-nothing"])
def test_a_true_answer_with_no_send_counted_is_undelivered(monkeypatch, pages, caplog, moves, rc):
    """notify() answers True after a failed Slack channel send when no webhook URL is
    configured (its legacy no-op success); only its own total_sent says a page went out."""
    stats = {"total_sent": 3, "total_failed": 0}
    original = pages.notifier.notify_sync

    def notify_sync(*a, **k):
        stats["total_failed" if not moves else "total_sent"] += 1
        return original(*a, **k)

    monkeypatch.setattr(pages.notifier, "notify_sync", notify_sync)
    pages.notifier.stats = stats
    assert _run(monkeypatch, _Probe([CRITICAL])) == rc
    if rc == 1:
        assert any("answered True but sent nothing" in r.getMessage() for r in caplog.records)


def test_the_send_counter_is_the_real_notifiers_own():
    """The wrapper reads ``stats["total_sent"]``: the real notifier's counter, by name."""
    from sibyl.monitoring.webhooks import WebhookConfig, WebhookNotifier

    notifier = WebhookNotifier(WebhookConfig(urls=[]))
    assert mod._sent_count(notifier) == 0


CLOCK = _finding(Severity.WARN, kind="clock", clock_source="calendar (systemctl: Failed)")
STATE = _finding(Severity.ERROR, kind="state", inferred_split_events=[])


def test_an_unknown_clock_pages_a_warning_naming_its_kind_and_exits_42(monkeypatch, pages):
    assert _run(monkeypatch, _Probe([CLOCK])) == 42
    (page,) = pages
    assert page["severity"] == "warning"
    assert page["message"].startswith("weather straddle (clock): WARN headline")


def test_an_unreadable_state_pages_as_broken_and_exits_1(monkeypatch, pages):
    """The instrument failed: paged so someone looks, and never blessed with 42."""
    assert _run(monkeypatch, _Probe([STATE])) == 1
    (page,) = pages
    assert page["severity"] == "warning"
    assert page["message"].startswith("weather straddle (BROKEN, state): ERROR headline")


def test_an_unreadable_state_beside_an_avoidable_event_pages_both_and_exits_1(monkeypatch, pages):
    assert _run(monkeypatch, _Probe([STATE, CRITICAL])) == 1
    assert [p["severity"] for p in pages] == ["warning", "critical"]


def test_an_unreadable_state_exits_1_even_unpaged(monkeypatch, pages):
    assert _run(monkeypatch, _Probe([STATE]), ["--no-alert"]) == 1
    assert pages == []
