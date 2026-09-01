"""The daily doctor digest must reach a surface the operator actually reads.

This script was itself built to close a consumption gap — its docstring says so:
"nfl stopped producing predictions on 2026-07-08 and nobody noticed for seven
weeks. The detector already existed and already said so... The gap was
consumption, not detection."

It has the identical gap one level up. Verified on the live host 2026-09-01: the
digest printed "CRITICAL — 4 probe(s) reported / CRITICAL ledger / CRITICAL
parity", correctly naming crypto's dead decision path, and the unit reported
`Result=success ExecMainStatus=42`. Journald is not where a human looks, and the
exit contract deliberately keeps the unit green (a unit that reddens every time it
does its job gets muted — that reasoning is sound and is NOT changed here).

So the findings are routed into the incident store instead: the surface that mints
GitHub issues, which is the one the operator demonstrably reads and acts on.
"""

from __future__ import annotations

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
        "measured": {"rows": 10633},
        "inferred": "the decision path is dead",
        "remedy": "check the domain's paper daemon",
    }


class TestOnlyActionableFindingsAreQueued:
    """Exception-only. A queue that fills with routine output is a queue nobody
    clears, which recreates the muting this exists to break."""

    def test_a_critical_finding_is_queued(self):
        results = [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "crypto is dead")])]
        notifier = MagicMock()
        notifier.config.enabled = True
        with patch.object(dd, "_notifier", return_value=notifier):
            dd._queue_findings(results)
        assert notifier.notify_sync.call_count == 1
        assert notifier.notify_sync.call_args[0][0] == "doctor_finding"

    def test_an_ERROR_finding_is_queued(self):
        """ERROR outranks CRITICAL here — a broken instrument means the fire
        cannot be ruled out."""
        results = [_probe("units", "ERROR", [_finding("ERROR", "probe could not run")])]
        notifier = MagicMock()
        notifier.config.enabled = True
        with patch.object(dd, "_notifier", return_value=notifier):
            dd._queue_findings(results)
        assert notifier.notify_sync.call_count == 1

    def test_WARN_and_NOTE_are_NOT_queued(self):
        """They stay in the printed report. Queueing them would refill the very
        channel this is trying to make credible — the 2026-07 incident-tracker
        flood is the precedent."""
        results = [
            _probe("capacity", "WARN", [_finding("WARN", "memory caps unset")]),
            _probe("units", "NOTE", [_finding("NOTE", "a note")]),
        ]
        notifier = MagicMock()
        notifier.config.enabled = True
        with patch.object(dd, "_notifier", return_value=notifier):
            dd._queue_findings(results)
        notifier.notify_sync.assert_not_called()

    def test_an_all_clear_run_queues_nothing(self):
        results = [_probe("ledger", "OK"), _probe("units", "OK")]
        notifier = MagicMock()
        notifier.config.enabled = True
        with patch.object(dd, "_notifier", return_value=notifier):
            dd._queue_findings(results)
        notifier.notify_sync.assert_not_called()


class TestTheSameFindingCoalescesInsteadOfAccumulating:
    """The digest runs daily. One issue per finding, updated — not 365 issues.

    The incident store coalesces on a signature derived from the event payload, so
    the payload for an unchanged finding must be byte-identical across runs. This
    is the same argument the exit contract makes: anything that reappears every
    day without changing gets muted.
    """

    def test_an_unchanged_finding_produces_an_identical_payload(self):
        results = [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "crypto is dead")])]
        payloads = []
        for _ in range(2):
            notifier = MagicMock()
            notifier.config.enabled = True
            with patch.object(dd, "_notifier", return_value=notifier):
                dd._queue_findings(results)
            args, kwargs = notifier.notify_sync.call_args
            payloads.append((args, kwargs))
        assert payloads[0] == payloads[1], (
            "payload differs between runs — the incident store will mint a new "
            "issue every day instead of updating one"
        )

    def test_the_payload_names_the_probe_and_headline(self):
        """Those two are what make one finding distinguishable from another; a
        signature built from a timestamp or a row count would never coalesce."""
        results = [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "crypto is dead")])]
        notifier = MagicMock()
        notifier.config.enabled = True
        with patch.object(dd, "_notifier", return_value=notifier):
            dd._queue_findings(results)
        event_type, message = notifier.notify_sync.call_args[0][:2]
        assert event_type == dd.EVENT_DOCTOR_FINDING
        assert "ledger" in message and "crypto is dead" in message


class TestQueueingNeverBreaksTheDigest:
    """The digest's own job is to be the thing that still works."""

    def test_a_webhook_failure_is_swallowed(self):
        results = [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "crypto is dead")])]
        notifier = MagicMock()
        notifier.config.enabled = True
        notifier.notify_sync.side_effect = RuntimeError("boom")
        with patch.object(dd, "_notifier", return_value=notifier):
            dd._queue_findings(results)  # must not raise

    def test_a_disabled_notifier_says_so_rather_than_failing_silently(self, caplog):
        """A digest that 'queued' into a disabled notifier is the exact silence
        this exists to break — the watchdog learned the same lesson."""
        results = [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "crypto is dead")])]
        notifier = MagicMock()
        notifier.config.enabled = False
        with patch.object(dd, "_notifier", return_value=notifier), caplog.at_level("ERROR"):
            dd._queue_findings(results)
        notifier.notify_sync.assert_not_called()
        assert any("no incident can be raised" in r.message for r in caplog.records)


class TestTheEventTypeIsRegisteredEndToEnd:
    """A producer whose event type is not registered is dropped on arrival — this
    repo's recurring failure, and the reason to assert the whole chain."""

    def test_the_event_is_a_known_webhook_type(self):
        from sibyl.monitoring.webhooks import ALL_EVENT_TYPES

        assert dd.EVENT_DOCTOR_FINDING in ALL_EVENT_TYPES

    def test_the_event_reaches_the_incident_store(self):
        """Assert the DECLARED membership, not the behaviour.

        `is_incident_event_type` fails OPEN by design — "so a new source is never
        lost" — which means it answers True for an unregistered type too. An
        assertion on it therefore passes whether or not the registration exists,
        and mutation-testing a typo'd key proved exactly that: it reddened
        nothing. The declaration is the thing with content here, so assert it.
        """
        from sibyl.monitoring.incident_policy import (
            INCIDENT_EVENT_TYPES,
            is_incident_event_type,
        )

        assert dd.EVENT_DOCTOR_FINDING in INCIDENT_EVENT_TYPES, (
            "doctor findings are not DECLARED as an incident source; they would "
            "still ride the fail-open path, but nothing records that this is "
            "intended and a later denylist entry would silently drop them"
        )
        assert is_incident_event_type(dd.EVENT_DOCTOR_FINDING)

    def test_the_event_carries_a_severity_the_gate_accepts(self):
        from sibyl.monitoring.webhooks import DEFAULT_SEVERITY, SEVERITY_CRITICAL

        assert DEFAULT_SEVERITY.get(dd.EVENT_DOCTOR_FINDING) == SEVERITY_CRITICAL


@pytest.mark.parametrize("severity", ["CRITICAL", "ERROR"])
def test_queueing_is_wired_into_main(severity, tmp_path, monkeypatch):
    """The producer must actually be called by the entrypoint. Every test above
    calls `_queue_findings` directly, which proves nothing about whether the
    script ever invokes it — the exact shape of six prior incidents here."""
    monkeypatch.setattr(dd, "ARTIFACT_DIR", tmp_path)
    results = [_probe("ledger", severity, [_finding(severity, "crypto is dead")])]
    proc = MagicMock(stdout=__import__("json").dumps(results), stderr="", returncode=0)
    with (
        patch.object(dd.subprocess, "run", return_value=proc),
        patch.object(dd, "_queue_findings") as queued,
    ):
        dd.main()
    queued.assert_called_once()
