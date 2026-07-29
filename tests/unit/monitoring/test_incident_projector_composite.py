"""Tests for :class:`sibyl.monitoring.incident_projector_composite.CompositeProjector`.

The single load-bearing property: one projector raising must NEVER stop a
sibling projector from running — in EITHER direction. A naive
``try: for p in projectors: p.project(action) / except Exception: log``
(one try wrapped around the WHOLE loop) would still call every projector
before the one that raises, but silently skip every projector AFTER it —
and because GitHubProjector is always listed first (spec §5.0), a
one-directional test ("second raises, does first still run?") would PASS
against that broken version. Both directions must be tested.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import MagicMock

from sibyl.monitoring.incident_ingress import IncidentIngress
from sibyl.monitoring.incident_projector_composite import CompositeProjector
from sibyl.monitoring.incident_slack import SlackClient, SlackError, SlackProjector
from sibyl.monitoring.incident_store import IncidentUpsert


def test_first_projector_raises_second_still_runs() -> None:
    first = MagicMock()
    first.project.side_effect = RuntimeError("boom")
    second = MagicMock()

    CompositeProjector([first, second]).project({"action": "open", "incident_id": 1})

    first.project.assert_called_once()
    second.project.assert_called_once()


def test_second_projector_raises_first_still_ran() -> None:
    """This is the direction a broken single-outer-try implementation would
    still pass on its own (first already ran before second's raise) — but
    it's the REQUIRED companion to the test above, and together they prove
    genuine per-item isolation, not just loop-order luck."""
    first = MagicMock()
    second = MagicMock()
    second.project.side_effect = RuntimeError("boom")

    CompositeProjector([first, second]).project({"action": "open", "incident_id": 1})

    first.project.assert_called_once()
    second.project.assert_called_once()


def test_composite_itself_never_raises() -> None:
    both_raise = [MagicMock(), MagicMock()]
    for p in both_raise:
        p.project.side_effect = RuntimeError("boom")

    # Must not raise.
    CompositeProjector(both_raise).project({"action": "open", "incident_id": 1})


def test_projectors_called_in_list_order() -> None:
    order: list[str] = []

    class Recorder:
        def __init__(self, name: str) -> None:
            self.name = name

        def project(self, action: dict) -> None:
            order.append(self.name)

    CompositeProjector([Recorder("first"), Recorder("second")]).project({"action": "open"})

    assert order == ["first", "second"]


def test_action_dict_passed_through_unmodified_to_every_projector() -> None:
    first = MagicMock()
    second = MagicMock()
    action = {"action": "recurrence", "incident_id": 7, "occurrence_count": 3}

    CompositeProjector([first, second]).project(action)

    first.project.assert_called_once_with(action)
    second.project.assert_called_once_with(action)


class _Recorder:
    """Test helper: records calls to project() without raising."""

    def __init__(self, name: str, calls: list[str]) -> None:
        self.name = name
        self.calls = calls

    def project(self, action: dict) -> None:
        self.calls.append(self.name)


class _Raiser:
    """Test helper: raises RuntimeError on project()."""

    def project(self, action: dict) -> None:
        raise RuntimeError("boom")


class TestCompositeReturn:
    """Tests for CompositeProjector's boolean return value."""

    def test_all_succeed_returns_true(self) -> None:
        calls: list[str] = []
        comp = CompositeProjector([_Recorder("a", calls), _Recorder("b", calls)])
        assert comp.project({"action": "open"}) is True

    def test_any_child_raises_returns_false_but_still_runs_rest(self) -> None:
        calls: list[str] = []
        comp = CompositeProjector([_Raiser(), _Recorder("b", calls)])
        assert comp.project({"action": "open"}) is False
        assert calls == ["b"]  # the raiser did not short-circuit the loop

    def test_last_child_raises_returns_false(self) -> None:
        calls: list[str] = []
        comp = CompositeProjector([_Recorder("a", calls), _Raiser()])
        assert comp.project({"action": "open"}) is False
        assert calls == ["a"]


class TestEndToEndDeliveryFailurePropagation:
    """Integration-of-units test (P1c.1 panel-mandated): proves the property
    the panel found broken end-to-end, not just at a single mocked layer.

    Before the fix, GitHubProjector/SlackProjector both caught every
    exception internally and returned None, so CompositeProjector's
    per-child try/except never fired, `all_ok` stayed True unconditionally,
    and IncidentIngress cleared the durable pending_escalation marker even
    when delivery had actually failed — the P1c.1 retry mechanism was dead
    code in production wiring (only test fakes ever raised). This test
    wires a REAL SlackClient (with a poster that raises) through a REAL
    SlackProjector, fans it through a REAL CompositeProjector alongside a
    healthy sibling, and drives the whole thing via a REAL IncidentIngress
    to confirm the marker survives.
    """

    def test_end_to_end_slack_failure_keeps_escalation_marker_pending(self) -> None:
        def failing_poster(payload: dict) -> dict:
            raise SlackError("channel_not_found")

        slack_store = MagicMock()
        slack_store.get.return_value = {
            "id": 1,
            "signature_debug": "ledger_drift domain=crypto",
            "severity": "critical",
            "domain": "crypto",
            "gh_issue_number": None,
            "muted_until": None,
        }
        slack_client = SlackClient("xoxb-fake", "C123", poster=failing_poster)
        slack_projector = SlackProjector(slack_client, slack_store)
        # Stands in for GitHubProjector: a healthy sibling that must still
        # run even though Slack raises (CompositeProjector's core contract).
        healthy_sibling = MagicMock()

        composite = CompositeProjector([healthy_sibling, slack_projector])

        ts = datetime(2026, 7, 29, 12, 0, tzinfo=UTC)
        ingress_store = MagicMock()
        ingress_store.active_incident.return_value = None  # no inhibitor active
        ingress_store.record.return_value = IncidentUpsert(
            id=1,
            occurrence_count=3,
            inserted=False,
            pending_escalation=True,
            last_escalated_at=ts,
            severity="critical",
        )
        ingress_store.claim_projection_slot.return_value = True

        # MERGE ADAPTATION (P1c.1 × #1544): this drives the REAL IncidentIngress,
        # whose new step-2b allowlist (is_incident_event_type) drops `risk_breach`
        # BEFORE record() — the original event_type would be dropped and the
        # escalation projection under test would never run. Use `ledger_drift`, an
        # INCIDENT_EVENT_TYPES-allowlisted type (matches the other transition-gate
        # tests), so the composite delivery-failure path is genuinely exercised.
        IncidentIngress(ingress_store, composite).handle(
            event_type="ledger_drift",
            message="breach",
            severity="critical",
            domain="crypto",
            entity=None,
            details={},
        )

        healthy_sibling.project.assert_called_once()  # sibling wasn't skipped
        # The load-bearing assertion: a real delivery failure, surfaced
        # through the real composite, must leave the marker uncleared.
        ingress_store.clear_pending_escalation.assert_not_called()
