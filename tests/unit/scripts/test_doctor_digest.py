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

So findings route into the incident store, which mints GitHub issues. Four
invariants make that safe, and each is pinned below:

* identity is STABLE, or a daily producer refills the channel it is trying to make
  credible (the 2026-07 flood, 48 issues);
* an all-clear is EVIDENCE, because silence from "fixed" and silence from "the
  digest broke" are the same silence;
* a probe that did not RUN is neither a finding nor a pass — it has zero findings,
  so it used to queue nothing AND vote for the all-clear, letting a broken
  instrument close the incidents it could no longer confirm;
* failing to DELIVER reddens the unit, or this reports its own failure into the
  journald nobody reads — and "delivery" is what the notifier's own predicate
  says it is, not what `config.enabled` says.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import doctor_digest as dd  # noqa: E402


def _probe(
    name: str,
    severity: str,
    findings: list[dict] | None = None,
    *,
    error: str | None = None,
    skipped: str | None = None,
) -> dict:
    """The shape `sibyl doctor run --json` actually emits (see cli/doctor_cli.py).

    `error` and `skipped` are part of that shape and were absent from this helper,
    which is one reason nothing here could see that a crashed probe queued nothing.
    """
    return {
        "probe": name,
        "severity": severity,
        "skipped": skipped,
        "error": error,
        "findings": findings or [],
    }


def _finding(severity: str, headline: str) -> dict:
    return {
        "severity": severity,
        "headline": headline,
        "inferred": "the decision path is dead",
        "remedy": "check the domain's paper daemon",
    }


def _live_notifier() -> MagicMock:
    """A notifier that CAN deliver and DOES.

    Deliberately explicit rather than relying on MagicMock's truthy default: the
    two attributes this stub gets wrong are exactly the two the real class was
    getting wrong, and a reader must be able to see which behaviour is asserted.
    Delivery-configuration questions are asked of the REAL class in
    `TestTheDeliveryPredicateIsTheRealOne` — a MagicMock cannot see
    `notify_sync`'s short-circuit, which is how that defect survived two rounds.
    """
    n = MagicMock()
    n.config.enabled = True
    n.can_deliver.return_value = True
    n.notify_sync.return_value = True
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

    def test_ERROR_and_CRITICAL_are_ONE_identity(self):
        """Severity is NOT part of the signature — reversed after panel review.

        The first draft put it there to preserve the doctor's ERROR-above-CRITICAL
        rank in the field triage sorts by. But identity is what decides whether a
        finding UPDATES an issue or MINTS one, and a probe sitting on a threshold
        oscillates: CRITICAL -> ERROR -> CRITICAL mints a sibling on every flip
        while the first stays open, describing a state that no longer exists.
        That is the 2026-07 flood arriving by a slower road.

        The rank is preserved where it belongs — in the body, at worst-severity —
        which `test_the_severity_still_travels_in_the_body` pins.
        """
        # Compare the identity actually SENT for the same probe at two
        # severities. Asserting `_identity("ledger") == _identity("ledger")`
        # would compare a call to itself — trivially true, and it passed happily
        # with severity restored to the signature when mutation-tested.
        sent = []
        for sev in ("CRITICAL", "ERROR"):
            n = _live_notifier()
            with patch.object(dd, "_notifier", return_value=n):
                dd._queue_findings([_probe("ledger", sev, [_finding(sev, "x")])])
            sent.append(_sent(n, dd.EVENT_DOCTOR_FINDING)[0][0][1])  # positional message
        assert sent[0] == sent[1], (
            "a probe oscillating CRITICAL<->ERROR must UPDATE one incident, "
            f"not mint a sibling on every flip: {sent}"
        )

    def test_different_probes_are_different_identities(self):
        assert dd._identity("ledger") != dd._identity("parity")

    def test_the_severity_still_travels_in_the_body(self):
        # Dropping severity from IDENTITY must not drop it from the ISSUE, and a
        # probe reporting both grades must surface the worse one.
        results = [_probe("ledger", "ERROR", [_finding("CRITICAL", "a"), _finding("ERROR", "b")])]
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            dd._queue_findings(results)
        details = _sent(n, dd.EVENT_DOCTOR_FINDING)[0][1]["details"]
        assert details["doctor_severity"] == "ERROR"
        assert details["finding_count"] == 2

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

    def test_many_findings_from_ONE_probe_are_a_single_event(self, caplog):
        """A probe bug emitting one finding per row is ONE issue, not hundreds.

        The signature is the probe, so those findings were always going to
        coalesce into a single incident. The first draft counted them as N events
        and charged them against a cap sized for distinct incidents — measuring
        the wrong thing, then reddening the unit over the miscount.
        """
        many = [_finding("CRITICAL", f"finding {i}") for i in range(dd._MAX_EVENTS_PER_RUN + 3)]
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n), caplog.at_level("ERROR"):
            undelivered = dd._queue_findings([_probe("ledger", "CRITICAL", many)])
        assert len(_sent(n, dd.EVENT_DOCTOR_FINDING)) == 1
        assert undelivered == 0
        details = _sent(n, dd.EVENT_DOCTOR_FINDING)[0][1]["details"]
        assert details["finding_count"] == dd._MAX_EVENTS_PER_RUN + 3
        assert "finding 12" in details["headline"], "no finding may vanish in the collapse"

    def test_too_many_PROBES_are_capped_and_named_but_do_not_redden(self, caplog):
        """The cap bounds distinct probes — the thing that actually mints issues.

        Overflow is a deliberate suppression, NOT a delivery failure. Counting it
        as one would leave a noisy probe reddening the unit on every run forever,
        and a permanently red unit gets muted.
        """
        results = [
            _probe(f"probe{i}", "CRITICAL", [_finding("CRITICAL", f"f{i}")])
            for i in range(dd._MAX_EVENTS_PER_RUN + 3)
        ]
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n), caplog.at_level("ERROR"):
            undelivered = dd._queue_findings(results)
        assert len(_sent(n, dd.EVENT_DOCTOR_FINDING)) == dd._MAX_EVENTS_PER_RUN
        assert undelivered == 0, "suppression is not a delivery failure"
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

    def test_a_delivery_that_REPORTS_failure_reddens(self, tmp_path, monkeypatch):
        """`notify_sync` returns False for a failed POST or a rejected Slack call.

        That return value was discarded, so a delivery that reported failure was
        indistinguishable from one that succeeded — the same silence a raised
        exception would have caused, arriving by the quieter road.
        """
        n = _live_notifier()
        n.notify_sync.return_value = False
        assert self._run_main(tmp_path, monkeypatch, n) == dd.BROKEN_EXIT_CODE

    def test_a_notifier_that_CANNOT_deliver_reddens(self, tmp_path, monkeypatch):
        """Reverses the earlier "not-configured is a deployment fact" carve-out.

        That carve-out was adopted on a factual premise — that gmk configures no
        delivery, so counting it would redden the unit every day. Measured on the
        host 2026-09-08: `SIBYL_WEBHOOK_URLS` is indeed unset in /etc/sibyl/env
        (the unit's only EnvironmentFile), but `SLACK_WEBHOOK_URL` IS set and
        `WebhookNotifier.from_env` falls back to it, so `config.urls` is non-empty
        and gmk delivers. `SLACK_BOT_TOKEN`, `SLACK_CHANNEL_PAGES` and
        `SIBYL_INCIDENTS_ENABLED` are set there too.

        With the daily-red risk gone, what remains is a host that reached no
        surface at all reporting success — which is the exact state this script
        exists to make impossible.
        """
        n = _live_notifier()
        n.can_deliver.return_value = False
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


class TestABrokenProbeIsNotACleanProbe:
    """`run_probes` isolates a crashing probe into `ProbeResult.error` with an
    EMPTY findings list, and a `SkipProbe` into `.skipped` the same way (see
    `doctor/probe.py`). Reading only `findings` therefore saw NOTHING from either.

    Which is the one state the incident queue most needs to surface: `Severity.ERROR`
    ranks ABOVE `CRITICAL` in this codebase precisely because a broken instrument
    means the fire cannot be ruled out, and `SkipProbe`'s own docstring says
    "Skipped is NOT a pass".
    """

    def test_a_CRASHED_probe_is_queued(self):
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            undelivered = dd._queue_findings([_probe("units", "ERROR", error="RuntimeError: boom")])
        assert undelivered == 0
        details = _sent(n, dd.EVENT_DOCTOR_FINDING)[0][1]["details"]
        assert details["probe"] == "units"
        assert details["doctor_severity"] == "ERROR"
        assert "RuntimeError: boom" in details["reason"]

    def test_a_SKIPPED_probe_is_queued(self):
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            dd._queue_findings([_probe("units", "OK", skipped="no systemd on this machine")])
        details = _sent(n, dd.EVENT_DOCTOR_FINDING)[0][1]["details"]
        assert details["doctor_severity"] == "SKIPPED"
        assert "no systemd" in details["reason"]

    def test_a_CRASHED_probe_does_NOT_emit_the_all_clear(self):
        """The amplification, and it is worse than "queues nothing".

        A crashed probe has no findings, so it landed in the CLEAN bucket and
        voted for the full-clear recovery — which the ingress turns into a close
        on EVERY active row of the paired fault. A broken instrument was able to
        close the very incidents it could no longer confirm.
        """
        results = [
            _probe("units", "ERROR", error="RuntimeError: boom"),
            _probe("ledger", "OK"),
            _probe("parity", "OK"),
        ]
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            dd._queue_findings(results)
        assert _sent(n, dd.EVENT_DOCTOR_FINDING_RECOVERED) == [], (
            "a probe that could not answer closed every open doctor incident"
        )

    def test_a_SKIPPED_probe_does_NOT_emit_the_all_clear(self):
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            dd._queue_findings(
                [_probe("units", "OK", skipped="no systemd"), _probe("ledger", "OK")]
            )
        assert _sent(n, dd.EVENT_DOCTOR_FINDING_RECOVERED) == []

    def test_a_crash_and_a_finding_from_ONE_probe_are_SEPARATE_incidents(self):
        """ "ledger crashed" and "ledger says crypto is dead" are different facts.

        Sharing an identity would let a repair to one close the other.
        """
        assert dd._broken_identity("ledger") != dd._identity("ledger")

    def test_a_fully_clean_run_still_emits_the_all_clear(self):
        """The guard must exclude broken probes WITHOUT disabling recovery."""
        n = _live_notifier()
        with patch.object(dd, "_notifier", return_value=n):
            dd._queue_findings([_probe("ledger", "OK"), _probe("parity", "OK")])
        assert _sent(n, dd.EVENT_DOCTOR_FINDING_RECOVERED)


class TestTheDeliveryPredicateIsTheRealOne:
    """Built with the REAL `WebhookNotifier`, on purpose.

    Every other test here drives a `MagicMock`, which cannot see the branch that
    actually decides whether anything is delivered — `notify_sync`'s short-circuit.
    That is why a guard reading `config.enabled` survived two panel rounds:
    `enabled` comes from `SIBYL_WEBHOOK_ENABLED` (default "1") and is True on a
    notifier that delivers nothing at all.
    """

    @pytest.fixture(autouse=True)
    def _no_ambient_slack(self, monkeypatch):
        # A developer's shell (or gmk) may export these; the matrix below sets
        # them deliberately, so an ambient value would silently flip cases.
        for var in (
            "SLACK_BOT_TOKEN",
            "SLACK_CHANNEL_PAGES",
            "SLACK_CHANNEL_OPS",
            "SLACK_CHANNEL_DIGEST",
        ):
            monkeypatch.delenv(var, raising=False)

    @staticmethod
    def _notifier(*, enabled=True, urls=(), hook=None):
        from sibyl.monitoring.webhooks import WebhookConfig, WebhookNotifier

        return WebhookNotifier(WebhookConfig(urls=list(urls), enabled=enabled), incident_hook=hook)

    def test_an_incident_hook_alone_IS_a_delivery_surface(self):
        """The bug, end to end: `urls=[]` + a live hook delivered NOTHING.

        `notify_sync` short-circuited before `notify()` — where the incident hook
        fires — so the CRITICAL reached neither the store nor a log line, and the
        run reported it delivered. The hook is the SYSTEM OF RECORD (webhooks.py
        says so in as many words); "no Slack configured" must not decide what the
        tracker remembers.
        """
        calls: list[tuple] = []
        n = self._notifier(urls=[], hook=lambda *a: calls.append(a))
        with patch.object(dd, "_notifier", return_value=n):
            undelivered = dd._queue_findings(
                [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "crypto is dead")])]
            )
        assert calls, "the incident hook was never reached"
        assert calls[0][0] == dd.EVENT_DOCTOR_FINDING
        assert undelivered == 0

    def test_no_surface_at_all_is_reported_as_UNDELIVERED(self):
        """enabled=True, no URLs, no hook, no Slack — and it used to pass silently.

        `config.enabled` is True here, which is the whole point: it is not a
        statement about delivery.
        """
        n = self._notifier(urls=[], hook=None)
        assert n.config.enabled is True
        assert n.can_deliver(dd.EVENT_DOCTOR_FINDING, "critical") is False
        with patch.object(dd, "_notifier", return_value=n):
            undelivered = dd._queue_findings(
                [_probe("ledger", "CRITICAL", [_finding("CRITICAL", "crypto is dead")])]
            )
        assert undelivered == 1

    @pytest.mark.parametrize(
        ("enabled", "urls", "with_hook", "env", "expected"),
        [
            (False, ["https://x.invalid/h"], True, {}, False),
            (True, [], False, {}, False),
            (True, [], True, {}, True),
            (True, ["https://x.invalid/h"], False, {}, True),
            (
                True,
                [],
                False,
                {"SLACK_BOT_TOKEN": "xoxb-t", "SLACK_CHANNEL_PAGES": "C1"},
                True,
            ),
            (True, [], False, {"SLACK_CHANNEL_PAGES": "C1"}, False),
            (True, [], False, {"SLACK_BOT_TOKEN": "xoxb-t"}, False),
        ],
    )
    def test_can_deliver_MIRRORS_the_branch_notify_sync_takes(
        self, enabled, urls, with_hook, env, expected, monkeypatch
    ):
        """The predicate and the branch it predicts, checked against each other.

        `can_deliver` is only worth having if it agrees with `notify_sync` in
        every configuration — a second copy of the condition that drifts is how
        this class of bug is written in the first place. The observable is
        whether `notify()` (which holds the incident-hook call and every send)
        was reached at all.
        """
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        n = self._notifier(
            enabled=enabled, urls=urls, hook=(lambda *a: None) if with_hook else None
        )

        reached: list[tuple] = []

        async def _fake_notify(*args, **kwargs):
            reached.append((args, kwargs))
            return True

        with patch.object(n, "notify", _fake_notify):
            n.notify_sync(dd.EVENT_DOCTOR_FINDING, "m", {}, severity="critical")

        predicted = n.can_deliver(dd.EVENT_DOCTOR_FINDING, "critical")
        assert predicted is expected
        assert bool(reached) is expected, (
            f"can_deliver said {predicted} but notify_sync {'did' if reached else 'did not'} "
            "reach notify() — the predicate and the branch have drifted"
        )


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
