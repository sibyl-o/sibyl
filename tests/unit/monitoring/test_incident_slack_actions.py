"""Tests for :mod:`sibyl.monitoring.incident_slack_actions`.

``handle_incident_action`` is the mutation dispatcher behind every incident
Slack button — independently testable, no Bolt/Slack dependency. Never
raises; always returns a result dict.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

from sibyl.monitoring.incident_github import GitHubError
from sibyl.monitoring.incident_slack_actions import handle_incident_action

_FIXED_NOW = datetime(2026, 7, 26, 12, 0, tzinfo=UTC)


def _now() -> datetime:
    return _FIXED_NOW


# ── ack / snooze ──────────────────────────────────────────────────────────


def test_ack_mutes_for_one_hour() -> None:
    store = MagicMock()

    result = handle_incident_action(
        "incident_ack", 1, "U123", store=store, gh_client=None, now=_now
    )

    assert result["ok"] is True
    store.set_muted_until.assert_called_once_with(1, _FIXED_NOW + timedelta(hours=1))


def test_snooze_4h() -> None:
    store = MagicMock()
    handle_incident_action("incident_snooze_4h", 1, "U123", store=store, gh_client=None, now=_now)
    store.set_muted_until.assert_called_once_with(1, _FIXED_NOW + timedelta(hours=4))


def test_snooze_24h() -> None:
    store = MagicMock()
    handle_incident_action("incident_snooze_24h", 1, "U123", store=store, gh_client=None, now=_now)
    store.set_muted_until.assert_called_once_with(1, _FIXED_NOW + timedelta(hours=24))


def test_snooze_tomorrow_9am_server_local() -> None:
    from zoneinfo import ZoneInfo

    store = MagicMock()
    handle_incident_action(
        "incident_snooze_tomorrow", 1, "U123", store=store, gh_client=None, now=_now
    )
    (incident_id, until), _kwargs = store.set_muted_until.call_args
    assert incident_id == 1
    expected = datetime(2026, 7, 27, 9, 0, tzinfo=ZoneInfo("America/New_York"))
    assert until == expected


# ── resolve ───────────────────────────────────────────────────────────────


def test_resolve_closes_gh_issue_when_cas_wins() -> None:
    store = MagicMock()
    store.mark_operator_resolved.return_value = True
    store.get.return_value = {
        "gh_issue_number": 42,
        "state": "resolved",
        "close_reason": "operator_resolved",
    }
    gh_client = MagicMock()

    result = handle_incident_action(
        "incident_resolve", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    assert result["ok"] is True
    assert "resolved by" in result["text"].lower()
    store.mark_operator_resolved.assert_called_once_with(1)
    gh_client.close.assert_called_once()
    args = gh_client.close.call_args[0]
    assert args[0] == 42
    assert "U123" in args[1]


def test_resolve_skips_close_when_no_gh_issue() -> None:
    store = MagicMock()
    store.mark_operator_resolved.return_value = True
    store.get.return_value = {
        "gh_issue_number": None,
        "state": "resolved",
        "close_reason": "operator_resolved",
    }
    gh_client = MagicMock()

    handle_incident_action(
        "incident_resolve", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    gh_client.close.assert_not_called()


def test_resolve_when_cas_loses_reports_true_state_not_false_success() -> None:
    """Someone/something else (the sweep's own auto-close) already
    resolved this incident. The confirmation must report the TRUE state,
    not lie about the operator's click having done anything — AND (panel
    refinement, §10) the GitHub close must NOT be attempted: the sweep
    already closed the issue, so a "Resolved via Slack by <@U123>" comment
    here would misattribute the sweep's action to a human who clicked a
    stale notice."""
    store = MagicMock()
    store.mark_operator_resolved.return_value = False
    store.get.return_value = {
        "gh_issue_number": 42,
        "state": "resolved",
        "close_reason": "auto_resolved",
    }
    gh_client = MagicMock()

    result = handle_incident_action(
        "incident_resolve", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    assert result["ok"] is True
    assert "auto_resolved" in result["text"]
    assert "U123" not in result["text"] or "resolved by" not in result["text"].lower()
    gh_client.close.assert_not_called()


def test_resolve_still_attempts_gh_close_even_when_cas_loses() -> None:
    """A retry after a transient gh failure on a PREVIOUS Slack click must
    still be able to close the issue — the CAS having already flipped
    (changed=False) must not skip the close, or the issue is stuck open
    forever. Distinguished from the auto_resolved case above by
    close_reason='operator_resolved' — this row was ALREADY resolved by a
    prior Slack action (this same actor's earlier click, whose PG write
    succeeded but GitHub close failed), not by the sweep, so retrying the
    close here is a legitimate continuation of the SAME action, not a
    misattribution."""
    store = MagicMock()
    store.mark_operator_resolved.return_value = False
    store.get.return_value = {
        "gh_issue_number": 42,
        "state": "resolved",
        "close_reason": "operator_resolved",
    }
    gh_client = MagicMock()

    handle_incident_action(
        "incident_resolve", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    gh_client.close.assert_called_once()


def test_resolve_gh_close_failure_does_not_raise() -> None:
    store = MagicMock()
    store.mark_operator_resolved.return_value = True
    store.get.return_value = {
        "gh_issue_number": 42,
        "state": "resolved",
        "close_reason": "operator_resolved",
    }
    gh_client = MagicMock()
    gh_client.close.side_effect = GitHubError("rate limited")

    result = handle_incident_action(
        "incident_resolve", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    assert result["ok"] is True  # PG resolution still succeeded


def test_resolve_with_gh_client_none_still_reports_pg_success() -> None:
    """GitHub not configured in this process (gh_client=None) must not
    crash on None.close(...), AND must not turn an already-committed PG
    resolution into a reported failure — mark_operator_resolved has
    ALREADY succeeded by the time this guard is checked."""
    store = MagicMock()
    store.mark_operator_resolved.return_value = True
    store.get.return_value = {
        "gh_issue_number": 42,
        "state": "resolved",
        "close_reason": "operator_resolved",
    }

    result = handle_incident_action(
        "incident_resolve", 1, "U123", store=store, gh_client=None, now=_now
    )

    assert result["ok"] is True
    assert "resolved by" in result["text"].lower()


# ── pin ───────────────────────────────────────────────────────────────────


def test_pin_adds_follow_up_label() -> None:
    store = MagicMock()
    store.get.return_value = {"gh_issue_number": 42}
    gh_client = MagicMock()

    result = handle_incident_action(
        "incident_pin", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    assert result["ok"] is True
    gh_client.add_label.assert_called_once_with(42, "follow-up")


def test_pin_when_no_gh_issue_yet_returns_friendly_error_not_crash() -> None:
    store = MagicMock()
    store.get.return_value = {"gh_issue_number": None}
    gh_client = MagicMock()

    result = handle_incident_action(
        "incident_pin", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    assert result["ok"] is False
    assert "ticket" in result["error"].lower()
    gh_client.add_label.assert_not_called()


def test_pin_when_gh_client_is_none_returns_friendly_error() -> None:
    """GitHub not configured in the slack_app.py process's env — must not
    crash on None.add_label(...)."""
    store = MagicMock()
    store.get.return_value = {"gh_issue_number": 42}

    result = handle_incident_action(
        "incident_pin", 1, "U123", store=store, gh_client=None, now=_now
    )

    assert result["ok"] is False


def test_pin_gh_error_returns_friendly_error_not_crash() -> None:
    store = MagicMock()
    store.get.return_value = {"gh_issue_number": 42}
    gh_client = MagicMock()
    gh_client.add_label.side_effect = GitHubError("rate limited")

    result = handle_incident_action(
        "incident_pin", 1, "U123", store=store, gh_client=gh_client, now=_now
    )

    assert result["ok"] is False


# ── unknown action + never-raises ──────────────────────────────────────────


def test_unknown_action_id_returns_error_dict() -> None:
    store = MagicMock()
    result = handle_incident_action(
        "incident_bogus", 1, "U123", store=store, gh_client=None, now=_now
    )
    assert result["ok"] is False


def test_never_raises_even_on_unexpected_store_error() -> None:
    store = MagicMock()
    store.set_muted_until.side_effect = RuntimeError("db down")

    result = handle_incident_action(
        "incident_ack", 1, "U123", store=store, gh_client=None, now=_now
    )

    assert result["ok"] is False
