"""The daily doctor digest must reach a surface the operator actually reads.

This script was itself built to close a consumption gap — its docstring says so:
"nfl stopped producing predictions on 2026-07-08 and nobody noticed for seven
weeks. The detector already existed and already said so... The gap was
consumption, not detection."

It has the identical gap one level up. Verified on the live host 2026-09-01: the
digest printed "CRITICAL — 4 probe(s) reported / CRITICAL ledger / CRITICAL
parity", correctly naming crypto's dead decision path, and the unit reported
`Result=success ExecMainStatus=42`. Journald is not where a human looks, and the
exit contract deliberately keeps the unit green for a DETECTION (a unit that
reddens every time it does its job gets muted — that reasoning is sound and is not
changed here).

So findings route into the incident store, which mints GitHub issues. Three
invariants make that safe, and each is pinned below:

* identity is STABLE, or a daily producer refills the channel it is trying to make
  credible (the 2026-07 flood, 48 issues);
* an all-clear is EVIDENCE, because silence from "fixed" and silence from "the
  digest broke" are the same silence;
* failing to DELIVER reddens the unit, or this reports its own failure into the
  journald nobody reads.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import doctor_digest as dd  # noqa: E402


def _probe(name: str, severity: str, findings: list[dict] | None = None) -> dict:
    return {"probe": name, "severity": severity, "findings": findings or []}


def _finding(severity: str, headline: str) -> dict:
    return {
        "severity": severity,
        "headline": headline,
        "inferred": "the decision path is dead",
        "remedy": "check the domain's paper daemon",
    }


def _live_notifier() -> MagicMock:
    n = MagicMock()
    n.config.enabled = True
    return n


def _sent(notifier, event_type: str) -> list:
    return [c for c in notifier.notify_sync.call_args_list if c[0][0] == event_type]


class TestIdentityIsStableAcrossRuns:
    """`incident_ingress` feeds the MESSAGE into
    `compute_signature(event_type, domain, entity, message)`, so whatever varies in
    the message mints a new issue while the old one stays open.

    The doctor's headline is exactly that — it carries a count: "1 domain(s) fresh
    only on SHADOW rows: crypto". A second domain joining is an UPDATE to that
    finding, not a new incident.
    """

    def test_a_changed_count_does_not_change_the_identity(self):
        day1 = [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "1 domain(s): crypto")])]
        day2 = [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "2 domain(s): crypto, nfl")])]
        messages = []
        for results in (day1, day2):
            n = _live_notifier()
            with patch.object(dd, "_notifier", return_value=n):
                dd._queue_findings(results)
            messages.append(_sent(n, dd.EVENT_DOCTOR_FINDING)[0][0][1])
        assert messages[0] == messages[1], (
            "the count reached the incident signature — a second domain would open "
            "a SECOND issue while the first stays open describing a state that no "
            "longer exists"
        )

    def test_changed_evidence_does_not_change_the_identity(self):
        """`inferred`/`remedy` are prose that may carry ages ('dead for 52 days')."""
        a = [_probe("ledger", "CRITICAL", [{**_finding("CRITICAL", "h"), "inferred": "52 days"}])]
        b = [_probe("ledger", "CRITICAL", [{**_finding("CRITICAL", "h"), "inferred": "53 days"}])]
        msgs = []
        for results in (a, b):
            n = _live_notifier()
            with patch.object(dd, "_notifier", return_value=n):
                dd._queue_findings(results)
            msgs.append(_sent(n, dd.EVENT_DOCTOR_FINDING)[0][0][1])
        assert msgs[0] == msgs[1]

    def test_ERROR_and_CRITICAL_are_DIFFERENT_identities(self):
        """The doctor ranks ERROR above CRITICAL — a broken instrument means the
        fire cannot be ruled out. Collapsing them would hide the rank that matters
        most in the only field triage sorts by."""
        assert dd._identity("ledger", "ERROR") != dd._identity("ledger", "CRITICAL")
        assert "ERROR" in dd._identity("ledger", "ERROR")

    def test_different_probes_are_different_identities(self):
        assert dd._identity("ledger", "CRITICAL") != dd._identity("parity", "CRITICAL")

    def test_the_mutable_evidence_still_travels_in_the_body(self):
        results = [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "1 domain(s): crypto")])]
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            dd._queue_findings(results)
        details = _sent(n, dd.EVENT_DOCTOR_FINDING)[0][1]["details"]
        assert details["headline"] == "1 domain(s): crypto"
        assert details["entity"] == "ledger"


class TestOnlyActionableFindingsAreQueued:
    def test_a_critical_finding_is_queued(self):
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            undelivered = dd._queue_findings(
                [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "x")])]
            )
        assert undelivered == 0
        assert len(_sent(n, dd.EVENT_DOCTOR_FINDING)) == 1

    def test_WARN_and_NOTE_are_NOT_queued(self):
        """They stay in the printed report. Queueing them refills the very channel
        this is making credible — the 2026-07 flood is the precedent."""
        results = [
            _probe("capacity", "WARN", [_finding("WARN", "memory caps unset")]),
            _probe("units", "NOTE", [_finding("NOTE", "a note")]),
        ]
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            dd._queue_findings(results)
        assert _sent(n, dd.EVENT_DOCTOR_FINDING) == []

    def test_a_run_is_capped_and_names_what_it_dropped(self, caplog):
        """A probe bug emitting one finding per row must not fire hundreds of
        webhooks. Dropped findings are NAMED, never silently truncated."""
        many = [_finding("CRITICAL", f"finding {i}") for i in range(dd._MAX_EVENTS_PER_RUN + 3)]
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n), caplog.at_level("ERROR"):
            undelivered = dd._queue_findings([_probe("ledger", "CRITICAL", many)])
        assert len(_sent(n, dd.EVENT_DOCTOR_FINDING)) == dd._MAX_EVENTS_PER_RUN
        assert undelivered == 3, "dropped findings must count as undelivered"
        assert any("exceed the per-run cap" in r.message for r in caplog.records)


class TestAnAllClearIsEvidenceNotSilence:
    """Quiet is not recovered — the doctrine `incident_store` cites for
    recovery-paired types, and it applies most to the instrument that watches the
    other instruments."""

    def test_an_ALL_CLEAR_run_emits_recovery(self):
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            dd._queue_findings([_probe("ledger", "OK"), _probe("parity", "OK")])
        assert _sent(n, dd.EVENT_DOCTOR_FINDING_RECOVERED), (
            "a run that found nothing must CLOSE on evidence, not leave the incident to TTL out"
        )

    def test_a_PARTIALLY_clear_run_emits_NO_recovery(self):
        """The invariant `test_recovery_pairs_are_full_clear_semantics` exists for.

        The ingress recovery branch closes EVERY active row of the paired fault,
        so a per-probe all-clear would close the still-open ledger incident the
        moment the units probe came back green. One persistent finding therefore
        holds every doctor incident open — the safe direction, since a lingering
        issue is visible and closable by hand while a premature close is the false
        all-clear this exists to eliminate.
        """
        results = [
            _probe("ledger", "CRITICAL", [_finding("CRITICAL", "still broken")]),
            _probe("parity", "OK"),
        ]
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            dd._queue_findings(results)
        assert _sent(n, dd.EVENT_DOCTOR_FINDING_RECOVERED) == [], (
            "a clean parity probe closed the live ledger incident"
        )

    def test_the_pairing_is_registered_so_TTL_cannot_close_it(self):
        from sibyl.monitoring.incident_policy import RECOVERY_PAIRS

        assert RECOVERY_PAIRS.get(dd.EVENT_DOCTOR_FINDING) == dd.EVENT_DOCTOR_FINDING_RECOVERED, (
            "unpaired, the type falls back to TTL close — a still-broken finding "
            "would look resolved the moment the digest stopped running"
        )


class TestFailingToDeliverRedensTheUnit:
    """The one thing that must NOT be swallowed.

    Detection staying green is right. But an actionable finding that never reached
    the queue leaves the run externally identical to "nothing found", with the only
    trace in the journald this exists to bypass.
    """

    def _run_main(self, tmp_path, monkeypatch, notifier):
        monkeypatch.setattr(dd, "ARTIFACT_DIR", tmp_path)
        # Every EXPECTED_PROBE must report, or the digest correctly rates the run
        # ERROR for the missing ones and the exit code stops being about delivery.
        results = [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "crypto is dead")])] + [
            _probe(name, "OK") for name in dd.EXPECTED_PROBES if name != "ledger"
        ]
        proc = MagicMock(stdout=json.dumps(results), stderr="", returncode=0)
        with (
            patch.object(dd.subprocess, "run", return_value=proc),
            patch.object(dd, "_notifier", return_value=notifier),
        ):
            return dd.main()

    def test_a_webhook_failure_reddens(self, tmp_path, monkeypatch):
        n = _live_notifier()
        n.notify_sync.side_effect = RuntimeError("boom")
        assert self._run_main(tmp_path, monkeypatch, n) == dd.BROKEN_EXIT_CODE

    def test_a_DISABLED_notifier_reddens(self, tmp_path, monkeypatch):
        n = MagicMock()
        n.config.enabled = False
        assert self._run_main(tmp_path, monkeypatch, n) == dd.BROKEN_EXIT_CODE

    def test_a_delivered_finding_keeps_the_detection_exit_code(self, tmp_path, monkeypatch):
        """The doctrine survives: detecting is not failing."""
        assert self._run_main(tmp_path, monkeypatch, _live_notifier()) == dd.DETECTED_EXIT_CODE

    def test_the_digest_still_prints_when_delivery_dies(self, tmp_path, monkeypatch, capsys):
        n = _live_notifier()
        n.notify_sync.side_effect = RuntimeError("boom")
        self._run_main(tmp_path, monkeypatch, n)
        assert "ledger" in capsys.readouterr().out


class TestTheEventTypesAreRegisteredEndToEnd:
    """A producer whose event type is not registered is dropped on arrival."""

    def test_both_events_are_known_webhook_types(self):
        from sibyl.monitoring.webhooks import ALL_EVENT_TYPES

        assert dd.EVENT_DOCTOR_FINDING in ALL_EVENT_TYPES
        assert dd.EVENT_DOCTOR_FINDING_RECOVERED in ALL_EVENT_TYPES

    def test_the_finding_is_DECLARED_an_incident_source(self):
        """Assert declared membership, not behaviour: `is_incident_event_type`
        fails OPEN ("so a new source is never lost") and therefore answers True
        for an unregistered type too — mutation-testing a typo'd key against it
        reddened nothing."""
        from sibyl.monitoring.incident_policy import INCIDENT_EVENT_TYPES

        assert dd.EVENT_DOCTOR_FINDING in INCIDENT_EVENT_TYPES

    def test_the_finding_carries_a_severity(self):
        from sibyl.monitoring.webhooks import DEFAULT_SEVERITY, SEVERITY_CRITICAL

        assert DEFAULT_SEVERITY.get(dd.EVENT_DOCTOR_FINDING) == SEVERITY_CRITICAL


@pytest.mark.parametrize("severity", ["CRITICAL", "ERROR"])
def test_queueing_is_wired_into_main(severity, tmp_path, monkeypatch):
    """Every test above calls `_queue_findings` directly, which proves nothing
    about whether the script ever invokes it — the shape of six prior incidents."""
    monkeypatch.setattr(dd, "ARTIFACT_DIR", tmp_path)
    results = [_probe("ledger", severity, [_finding(severity, "crypto is dead")])]
    proc = MagicMock(stdout=json.dumps(results), stderr="", returncode=0)
    with (
        patch.object(dd.subprocess, "run", return_value=proc),
        patch.object(dd, "_queue_findings", return_value=0) as queued,
    ):
        dd.main()
    queued.assert_called_once()
