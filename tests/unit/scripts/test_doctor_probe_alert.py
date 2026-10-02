"""The generic doctor pager: run ONE probe, page a human on a finding, keep the exit contract.

The daily doctor digest prints to the journal and pages nobody, and its worst-of exit code
lets one broken probe mask another's CRITICAL. So a probe whose finding must reach a human
runs alone under ``scripts/doctor_probe_alert.py``:

    0   clean (OK / NOTE)
    42  a WARN or CRITICAL finding, and the page was delivered
    1   broken: the probe crashed, was skipped or is unknown, or the page was not delivered

These tests drive ``main()``, the consumer, including once through the REAL venue-rules probe
reading a drifted snapshot.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from sibyl.doctor.probe import Finding, Severity, SkipProbe

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO / "scripts"))
import doctor_probe_alert as alert  # noqa: E402


class _Probe:
    name = "fake"
    summary = "a probe whose answer the test controls"

    def __init__(self, severities=(), *, raises=None):
        self._severities = severities
        self._raises = raises

    def run(self):
        for i, sev in enumerate(self._severities):
            yield Finding(
                probe=self.name,
                severity=sev,
                headline=f"finding {i}",
                measured={"n": i + 1},
            )
        if self._raises is not None:
            raise self._raises


class _Notifier:
    """The real notifier's contract: ``stats["total_sent"]`` moves only when a page went out.

    ``notify_sync``'s return value is NOT that signal. The real one returns True when
    disabled, with no destination, for a filtered event type and for a dedup-suppressed
    repeat (webhooks.py), so ``sends`` and ``result`` are independent here."""

    def __init__(self, result=True, raises=None, sends=None):
        self.result = result
        self.raises = raises
        self.sends = result if sends is None else sends
        self.calls = []
        self._sent = 0

    @property
    def stats(self):
        return {"total_sent": self._sent, "total_deduped": 0}

    def notify_sync(self, event_type, message, details=None, *, severity=None):
        self.calls.append((event_type, message, details, severity))
        if self.raises is not None:
            raise self.raises
        if self.sends:
            self._sent += 1
        return self.result


def _main(monkeypatch, probe, notifier=None):
    notifier = notifier or _Notifier()
    monkeypatch.setattr(alert, "_probe_for", lambda name: probe)
    monkeypatch.setattr(alert, "_notifier", lambda: notifier)
    return alert.main(["--probe", probe.name]), notifier


@pytest.mark.parametrize(
    "severities", [(Severity.OK,), (Severity.NOTE,), (Severity.OK, Severity.NOTE)]
)
def test_a_clean_run_exits_0_and_pages_no_one(monkeypatch, severities):
    rc, notifier = _main(monkeypatch, _Probe(severities))
    assert rc == 0
    assert notifier.calls == []


@pytest.mark.parametrize(
    ("severities", "page_severity"),
    [
        ((Severity.CRITICAL,), "critical"),
        ((Severity.WARN,), "warning"),
        ((Severity.OK, Severity.WARN, Severity.CRITICAL), "critical"),
    ],
)
def test_a_finding_exits_42_and_pages_naming_each_finding(monkeypatch, severities, page_severity):
    rc, notifier = _main(monkeypatch, _Probe(severities))
    assert rc == alert.DETECTED_EXIT_CODE == 42
    ((event, message, details, severity),) = notifier.calls
    assert event == "doctor_probe"
    assert severity == page_severity
    for i, sev in enumerate(severities):
        if sev >= Severity.WARN:
            assert f"[{sev.label}] finding {i}" in message
        else:
            assert f"finding {i}" not in message
    assert details["probe"] == "fake"


@pytest.mark.parametrize(
    "notifier",
    [
        _Notifier(result=False),
        _Notifier(raises=RuntimeError("slack down")),
        _Notifier(result=True, sends=False),
    ],
    ids=["notifier-returns-false", "notifier-raises", "notifier-says-true-but-sent-nothing"],
)
def test_an_undelivered_page_is_broken_not_found(monkeypatch, notifier):
    rc, _ = _main(monkeypatch, _Probe((Severity.CRITICAL,)), notifier)
    assert rc == 1


# ── P1 (panel 2026-09-30): delivery is what the REAL notifier counts, not what it returns ──

_URL = "https://hooks.example.test/sibyl"


def _real_notifier(monkeypatch, tmp_path, send_ok=None, **config):
    from sibyl.monitoring.webhooks import WebhookConfig, WebhookNotifier

    for var in (
        "SLACK_BOT_TOKEN",
        "SLACK_CHANNEL_PAGES",
        "SLACK_CHANNEL_OPS",
        "SLACK_CHANNEL_DIGEST",
    ):
        monkeypatch.delenv(var, raising=False)
    notifier = WebhookNotifier(
        WebhookConfig(fallback_path=str(tmp_path / "failed_webhooks.jsonl"), **config)
    )
    if send_ok is not None:

        async def _send_one(url, event_type, message, details):
            return send_ok

        monkeypatch.setattr(notifier, "_send_one", _send_one)
    return notifier


@pytest.mark.parametrize(
    ("config", "send_ok", "expected"),
    [
        ({"enabled": False, "urls": [_URL]}, True, 1),
        ({"urls": []}, None, 1),
        ({"urls": [_URL], "notify_events": frozenset({"kill_switch"})}, True, 1),
        ({"urls": [_URL]}, False, 1),
        ({"urls": [_URL]}, True, 42),
    ],
    ids=["disabled", "no-destination", "event-filtered", "send-failed", "delivered"],
)
def test_42_means_the_real_notifier_sent_the_page(monkeypatch, tmp_path, config, send_ok, expected):
    notifier = _real_notifier(monkeypatch, tmp_path, send_ok, **config)
    rc, _ = _main(monkeypatch, _Probe((Severity.CRITICAL,)), notifier)
    assert rc == expected
    assert notifier.stats["total_sent"] == (1 if expected == 42 else 0)


def test_a_dedup_suppressed_repeat_was_delivered_earlier_and_stays_42(monkeypatch, tmp_path):
    # A WARN page (severity warning) is deduped within the TTL; CRITICAL bypasses dedup.
    notifier = _real_notifier(monkeypatch, tmp_path, True, urls=[_URL])
    assert _main(monkeypatch, _Probe((Severity.WARN,)), notifier)[0] == 42
    assert _main(monkeypatch, _Probe((Severity.WARN,)), notifier)[0] == 42
    assert (notifier.stats["total_sent"], notifier.stats["total_deduped"]) == (1, 1)


# ── P2, P3, P4: a check that did not happen is never clean and never "found" ────────


def test_a_silent_probe_is_broken_never_clean(monkeypatch):
    rc, notifier = _main(monkeypatch, _Probe(()))
    assert rc == 1
    ((event, message, _details, severity),) = notifier.calls
    assert (event, severity) == ("doctor_probe", "warning")
    assert "reported nothing" in message


@pytest.mark.parametrize(
    ("severities", "page_severity"),
    [
        ((Severity.ERROR,), "warning"),
        ((Severity.WARN, Severity.ERROR), "warning"),
        ((Severity.CRITICAL, Severity.ERROR), "critical"),
        ((Severity.ERROR, Severity.CRITICAL), "critical"),
    ],
)
def test_an_error_finding_is_broken_never_found(monkeypatch, severities, page_severity):
    # ERROR sorts above CRITICAL; it is a claim about the INSTRUMENT, so it must not
    # page as a detection and must not exit 42. A genuine CRITICAL beside it still pages
    # critical.
    rc, notifier = _main(monkeypatch, _Probe(severities))
    assert rc == 1
    ((_event, message, _details, severity),) = notifier.calls
    assert severity == page_severity
    i = severities.index(Severity.ERROR)
    assert f"finding {i}" in message and "could not run" in message
    for j, sev in enumerate(severities):
        if sev in (Severity.WARN, Severity.CRITICAL):
            assert f"[{sev.label}] finding {j}" in message


@pytest.mark.parametrize("severities", [(), (Severity.OK,)], ids=["alone", "after-an-ok-finding"])
def test_an_empty_skip_reason_is_still_a_skip(monkeypatch, severities):
    # An empty reason is falsey; after an OK finding, a truthiness test would exit CLEAN.
    rc, notifier = _main(monkeypatch, _Probe(severities, raises=SkipProbe("")))
    assert rc == 1
    ((_event, message, _details, severity),) = notifier.calls
    assert severity == "warning" and "could not run to completion: skipped" in message


def test_an_unknown_probe_pages_that_it_is_not_registered(monkeypatch, capsys, request):
    # #2446: main()'s logging.basicConfig is a no-op when the root logger already holds a
    # handler. An earlier test on the same xdist worker can leave one bound to its own
    # captured (now closed) stream, so main()'s ERROR printed "--- Logging error ---" and a
    # Traceback into THIS test's stderr. An empty root logger for the test makes main()
    # configure its own handler, as it does in production; monkeypatch restores the list.
    # basicConfig also sets the root LEVEL (INFO): restored through setLevel, which
    # clears the loggers' level caches, so no later test on the worker inherits it.
    monkeypatch.setattr(logging.root, "handlers", [])
    request.addfinalizer(lambda level=logging.root.level: logging.root.setLevel(level))
    notifier = _Notifier()

    def unknown(name):
        raise KeyError(name)

    monkeypatch.setattr(alert, "_probe_for", unknown)
    monkeypatch.setattr(alert, "_notifier", lambda: notifier)
    assert alert.main(["--probe", "no_such_probe"]) == 1
    ((event, message, _details, severity),) = notifier.calls
    assert (event, severity) == ("doctor_probe", "warning")
    assert "'no_such_probe' is not registered" in message
    assert "Traceback" not in capsys.readouterr().err


def test_the_2446_isolation_leaves_the_root_logger_as_it_found_it(capsys):
    """#2394 round 3 pin: the test above drives main() with an EMPTY root logger (so
    main()'s basicConfig really configures, setting the root level to INFO), and then
    hands back the root logger's handler list AND its level. Run here with a stand-in
    pytest ``request`` and its own MonkeyPatch, from a WARNING root: drop the empty list
    and basicConfig is a no-op (the level stays WARNING); drop the finalizer and INFO
    leaks to every later test on the worker."""
    from types import SimpleNamespace

    level, handlers = logging.root.level, logging.root.handlers
    logging.root.setLevel(logging.WARNING)
    mp = pytest.MonkeyPatch()
    finalizers: list = []
    try:
        try:
            test_an_unknown_probe_pages_that_it_is_not_registered(
                mp, capsys, SimpleNamespace(addfinalizer=finalizers.append)
            )
            assert logging.root.level == logging.INFO  # main() configured its own handler
        finally:
            for fin in reversed(finalizers):
                fin()
            mp.undo()
        assert logging.root.level == logging.WARNING
        assert logging.root.handlers is handlers
    finally:
        logging.root.setLevel(level)


def test_no_alert_never_pages_and_keeps_the_exit_contract(monkeypatch):
    monkeypatch.setattr(alert, "_notifier", lambda: pytest.fail("--no-alert paged"))
    for severities, expected in (((Severity.OK,), 0), ((Severity.CRITICAL,), 42), ((), 1)):
        probe = _Probe(severities)
        monkeypatch.setattr(alert, "_probe_for", lambda name, p=probe: p)
        assert alert.main(["--probe", "fake", "--no-alert"]) == expected


@pytest.mark.parametrize(
    "probe",
    [
        _Probe((Severity.ERROR,)),
        _Probe(raises=RuntimeError("instrument broke")),
        _Probe((Severity.CRITICAL,), raises=RuntimeError("broke after a finding")),
        _Probe(raises=SkipProbe("no database here")),
    ],
    ids=["error-finding", "crash", "crash-after-a-finding", "skip"],
)
def test_no_alert_suppresses_the_page_only_a_broken_run_still_exits_1(monkeypatch, probe):
    # #2397 (tau's condition 1): a unit in its --no-alert baseline week must still FAIL when
    # the check did not happen, or the week's ERRORs are invisible in `sibyl doctor state`.
    monkeypatch.setattr(alert, "_notifier", lambda: pytest.fail("--no-alert paged"))
    monkeypatch.setattr(alert, "_probe_for", lambda name: probe)
    assert alert.main(["--probe", probe.name, "--no-alert"]) == alert.BROKEN_EXIT_CODE == 1


def test_an_unknown_probe_under_no_alert_is_broken_and_pages_no_one(monkeypatch):
    # #2397 round 1: a unit naming a probe the registry lacks must FAIL in its baseline week.
    def unknown(name):
        raise KeyError(name)

    monkeypatch.setattr(alert, "_notifier", lambda: pytest.fail("--no-alert paged"))
    monkeypatch.setattr(alert, "_probe_for", unknown)
    assert alert.main(["--probe", "no_such_probe", "--no-alert"]) == alert.BROKEN_EXIT_CODE == 1


@pytest.mark.parametrize(
    "probe",
    [
        _Probe(raises=RuntimeError("instrument broke")),
        _Probe((Severity.CRITICAL,), raises=RuntimeError("broke after a finding")),
        _Probe(raises=SkipProbe("no network here")),
    ],
    ids=["crash", "crash-after-a-finding", "skip"],
)
def test_a_probe_that_could_not_run_is_broken_never_clean(monkeypatch, probe):
    rc, _ = _main(monkeypatch, probe)
    assert rc == 1


def test_an_unknown_probe_is_broken_through_the_real_entrypoint():
    # A subprocess, so this also pins that main()'s return reaches the exit status.
    out = subprocess.run(
        [
            sys.executable,
            str(_REPO / "scripts" / "doctor_probe_alert.py"),
            "--probe",
            "no_such_probe",
        ],
        capture_output=True,
        text=True,
        cwd=_REPO,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(_REPO / "src")},
    )
    assert out.returncode == 1, out.stderr[-500:]
    assert "Traceback" not in out.stderr


def test_the_exit_codes_are_the_repo_contract():
    from sibyl.monitoring.exit_contract import BROKEN_EXIT_CODE, DETECTED_EXIT_CODE

    assert (alert.DETECTED_EXIT_CODE, alert.BROKEN_EXIT_CODE) == (
        DETECTED_EXIT_CODE,
        BROKEN_EXIT_CODE,
    )


# ── the consumer, driven end to end through the REAL venue-rules probe ──────────────


def _venue_leg(ticker, text):
    """A market as the venue serves it: strike fields that agree with its own text."""
    import re

    m = {"ticker": ticker, "rules_primary": text}
    between = re.search(r"\bis between (-?\d+)-(-?\d+)°", text)
    if between:
        m |= {"strike_type": "between", "floor_strike": int(between[1]), "cap_strike": int(between[2])}  # fmt: skip
    return m


def _fake_public_venue(snapshot):
    """The venue as the committed snapshot captured it (unchanged)."""
    listing = [
        {
            "ticker": s,
            "frequency": "daily",
            "settlement_sources": [{"name": n} for n in r["settlement_sources"]],
        }
        for s, r in snapshot["series"].items()
    ]

    def fetch(url):
        if "/series?" in url:
            return {"series": listing}
        ticker = url.split("series_ticker=")[1].split("&")[0]
        r = snapshot["series"].get(ticker)
        return (
            {"markets": [_venue_leg(r["sample_market"], r["rules_primary"])]}
            if r
            else {"markets": []}
        )

    return fetch


@pytest.mark.parametrize("drifted", [True, False], ids=["drifted-snapshot", "control-unchanged"])
def test_a_venue_rules_drift_reaches_a_human(monkeypatch, tmp_path, drifted):
    from sibyl.doctor.probes import venue_rules as vr
    from sibyl.domains.weather import venue_stations as vs

    real = vs.load_snapshot()
    snap = json.loads(json.dumps(real))
    if drifted:
        # The table believed O'Hare; the venue settles Chicago at Midway.
        s = snap["series"]["KXHIGHCHI"]
        s["rules_primary"] = s["rules_primary"].replace("(CLIMDW)", "(CLIORD)")
    path = tmp_path / "venue_rules_snapshot.json"
    path.write_text(json.dumps(snap))
    monkeypatch.setattr(vs, "SNAPSHOT_PATH", path)
    monkeypatch.setattr(vr, "_fetch_json_public", _fake_public_venue(real))
    monkeypatch.setattr(vr.time, "sleep", lambda s: None)
    notifier = _Notifier()
    monkeypatch.setattr(alert, "_notifier", lambda: notifier)

    rc = alert.main(["--probe", "venue_rules"])

    if drifted:
        assert rc == 42
        ((event, message, details, severity),) = notifier.calls
        assert (event, severity) == ("doctor_probe", "critical")
        assert "KXHIGHCHI" in message and "CRITICAL" in message
    else:
        assert rc == 0
        assert notifier.calls == []


def test_a_drift_seen_before_a_later_fetch_failure_still_reaches_a_human(monkeypatch):
    # R3 (panel 2026-09-30): Chicago drifts, then New York times out on every attempt.
    # The drift already observed must page (critical, naming the new station), and the
    # run is still broken (exit 1): the check did not finish.
    import urllib.error

    from sibyl.doctor.probes import venue_rules as vr
    from sibyl.domains.weather import venue_stations as vs

    real = vs.load_snapshot()
    venue = _fake_public_venue(real)
    chi = real["series"]["KXHIGHCHI"]

    def fetch(url):
        if "series_ticker=KXHIGHCHI&" in url:
            drifted = chi["rules_primary"].replace("(CLIMDW)", "(CLIORD)")
            return {"markets": [_venue_leg(chi["sample_market"], drifted)]}
        if "series_ticker=KXHIGHNY&" in url:
            raise urllib.error.URLError(TimeoutError("timed out"))
        return venue(url)

    monkeypatch.setattr(vr, "_fetch_json_public", fetch)
    monkeypatch.setattr(vr.time, "sleep", lambda s: None)
    notifier = _Notifier()
    monkeypatch.setattr(alert, "_notifier", lambda: notifier)

    assert alert.main(["--probe", "venue_rules"]) == 1
    ((_event, message, _details, severity),) = notifier.calls
    assert severity == "critical"
    assert "KXHIGHCHI" in message and "CLIORD" in message
    assert "could not run" in message


def test_a_removal_proven_by_the_listing_pages_even_when_markets_then_fail(monkeypatch):
    # Q2 (round 2): Chicago is absent from the listing, then a later markets read times out.
    import urllib.error

    from sibyl.doctor.probes import venue_rules as vr
    from sibyl.domains.weather import venue_stations as vs

    real = vs.load_snapshot()
    venue = _fake_public_venue(real)

    def fetch(url):
        if "/series?" in url:
            body = venue(url)
            return {"series": [s for s in body["series"] if s["ticker"] != "KXHIGHCHI"]}
        if "series_ticker=KXHIGHNY&" in url:
            raise urllib.error.URLError(TimeoutError("timed out"))
        return venue(url)

    monkeypatch.setattr(vr, "_fetch_json_public", fetch)
    monkeypatch.setattr(vr.time, "sleep", lambda s: None)
    notifier = _Notifier()
    monkeypatch.setattr(alert, "_notifier", lambda: notifier)
    # The listing floor needs the snapshot's count: add one inactive shell back.
    real_listing = venue("/series?")
    assert len(real_listing["series"]) == len(real["series"])

    def with_shell(url):
        out = fetch(url)
        if "/series?" in url:
            out["series"].append({"ticker": "HIGHNY", "frequency": "daily", "settlement_sources": []})  # fmt: skip
        return out

    monkeypatch.setattr(vr, "_fetch_json_public", with_shell)
    assert alert.main(["--probe", "venue_rules"]) == 1
    ((_event, message, _details, severity),) = notifier.calls
    assert severity == "critical"
    assert "KXHIGHCHI (removed_series)" in message and "could not run" in message


def test_the_page_is_deliverable_and_tracked():
    # An unregistered event type is refused by notify() and delivered NOWHERE.
    from sibyl.monitoring import incident_policy
    from sibyl.monitoring.webhooks import ALL_EVENT_TYPES, SEVERITY_CRITICAL, severity_for

    assert alert.EVENT_TYPE == "doctor_probe"
    assert "doctor_probe" in ALL_EVENT_TYPES
    assert severity_for("doctor_probe") == SEVERITY_CRITICAL
    assert "doctor_probe" in incident_policy.INCIDENT_EVENT_TYPES


@pytest.mark.parametrize(
    ("probe", "reason"),
    [
        (_Probe(raises=RuntimeError("instrument broke")), "instrument broke"),
        (_Probe(raises=SkipProbe("no network here")), "no network here"),
    ],
    ids=["crash", "skip"],
)
def test_a_probe_that_could_not_run_pages_a_warning_naming_why(monkeypatch, probe, reason):
    # A probe that silently breaks every day is the digest's failure again: it still exits 1,
    # but a human hears that the check did not happen.
    rc, notifier = _main(monkeypatch, probe)
    assert rc == 1
    ((event, message, _details, severity),) = notifier.calls
    assert (event, severity) == ("doctor_probe", "warning")
    assert reason in message and "could not run" in message


def test_a_crash_after_a_finding_still_pages_the_finding_as_critical(monkeypatch):
    rc, notifier = _main(monkeypatch, _Probe((Severity.CRITICAL,), raises=RuntimeError("late")))
    assert rc == 1
    ((_event, message, _details, severity),) = notifier.calls
    assert severity == "critical"
    assert "[CRITICAL] finding 0" in message and "could not run" in message
