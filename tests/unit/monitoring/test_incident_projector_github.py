"""Tests for :class:`sibyl.monitoring.incident_projector_github.GitHubProjector`.

``GitHubProjector`` is the live drop-in replacement for ``DryRunProjector``
behind the same ``.project(action: dict)`` interface. It routes incident
actions to the ``ensure_issue`` chokepoint (already tested in
``test_incident_ensure.py``) plus comment/close — these tests focus purely on
the routing, patching ``ensure_issue`` so they stay independent of its
internals.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from sibyl.monitoring.incident_projector_github import GitHubProjector


def _projector(
    client: MagicMock | None = None, store: MagicMock | None = None
) -> tuple[GitHubProjector, MagicMock, MagicMock]:
    client = client if client is not None else MagicMock()
    store = store if store is not None else MagicMock()
    return GitHubProjector(client, store), client, store


# ── open ─────────────────────────────────────────────────────────────


def test_open_action_calls_ensure_issue() -> None:
    projector, client, store = _projector()

    with patch("sibyl.monitoring.incident_projector_github.ensure_issue") as mock_ensure:
        projector.project({"action": "open", "incident_id": 1, "inserted": True})

    mock_ensure.assert_called_once_with(client, store, 1)


# ── recurrence ───────────────────────────────────────────────────────


def test_recurrence_action_comments_when_ensure_issue_returns_number() -> None:
    projector, client, _store = _projector()

    with patch(
        "sibyl.monitoring.incident_projector_github.ensure_issue", return_value=7
    ) as mock_ensure:
        projector.project(
            {
                "action": "recurrence",
                "incident_id": 1,
                "inserted": False,
                "occurrence_count": 3,
            }
        )

    mock_ensure.assert_called_once_with(client, _store, 1)
    client.comment.assert_called_once()
    number, body = client.comment.call_args[0]
    assert number == 7
    assert "occurrence #3" in body


def test_recurrence_action_no_comment_when_ensure_issue_returns_none() -> None:
    projector, client, _store = _projector()

    with patch("sibyl.monitoring.incident_projector_github.ensure_issue", return_value=None):
        projector.project({"action": "recurrence", "incident_id": 1, "occurrence_count": 3})

    client.comment.assert_not_called()


# ── close ────────────────────────────────────────────────────────────


def test_close_action_closes_issue_when_gh_issue_number_present() -> None:
    store = MagicMock()
    store.get.return_value = {"gh_issue_number": 5, "close_reason": "auto_resolved"}
    projector, client, _store = _projector(store=store)

    projector.project({"action": "close", "incident_id": 1})

    store.get.assert_called_once_with(1)
    client.close.assert_called_once()
    number, body = client.close.call_args[0]
    assert number == 5
    assert "auto_resolved" in body


def test_close_action_no_close_when_gh_issue_number_none() -> None:
    store = MagicMock()
    store.get.return_value = {"gh_issue_number": None, "close_reason": None}
    projector, client, _store = _projector(store=store)

    projector.project({"action": "close", "incident_id": 1})

    client.close.assert_not_called()


def test_close_action_no_close_when_incident_missing() -> None:
    store = MagicMock()
    store.get.return_value = None
    projector, client, _store = _projector(store=store)

    projector.project({"action": "close", "incident_id": 1})

    client.close.assert_not_called()


# ── schedule_close / unknown → no-op ────────────────────────────────


def test_schedule_close_action_is_a_noop() -> None:
    projector, client, store = _projector()

    with patch("sibyl.monitoring.incident_projector_github.ensure_issue") as mock_ensure:
        projector.project({"action": "schedule_close", "incident_id": 1})

    mock_ensure.assert_not_called()
    client.comment.assert_not_called()
    client.close.assert_not_called()
    store.get.assert_not_called()


def test_unknown_action_is_a_noop_and_does_not_raise() -> None:
    projector, client, store = _projector()

    with patch("sibyl.monitoring.incident_projector_github.ensure_issue") as mock_ensure:
        projector.project({"action": "frobnicate", "incident_id": 1})

    mock_ensure.assert_not_called()
    client.comment.assert_not_called()
    client.close.assert_not_called()
    store.get.assert_not_called()


# ── fail-soft ────────────────────────────────────────────────────────


def test_project_swallows_raising_store_and_returns_none() -> None:
    store = MagicMock()
    store.get.side_effect = RuntimeError("db is down")
    projector, _client, _store = _projector(store=store)

    result = projector.project({"action": "close", "incident_id": 1})

    assert result is None


def test_project_swallows_raising_ensure_issue() -> None:
    projector, _client, _store = _projector()

    with patch(
        "sibyl.monitoring.incident_projector_github.ensure_issue",
        side_effect=RuntimeError("boom"),
    ):
        result = projector.project({"action": "open", "incident_id": 1})

    assert result is None


# ── redactor injection ───────────────────────────────────────────────


def test_project_uses_injected_redactor_for_comment() -> None:
    calls: list[str] = []

    def fake_redactor(text: str) -> str:
        calls.append(text)
        return text

    client = MagicMock()
    store = MagicMock()
    projector = GitHubProjector(client, store, redactor=fake_redactor)

    with patch("sibyl.monitoring.incident_projector_github.ensure_issue", return_value=7):
        projector.project({"action": "recurrence", "incident_id": 1, "occurrence_count": 2})

    assert len(calls) == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
