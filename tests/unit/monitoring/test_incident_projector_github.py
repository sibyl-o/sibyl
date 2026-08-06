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

from sibyl.monitoring.incident_projector_github import (
    GitHubProjector,
    _issue_body_context,
    _observed_values,
)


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


def test_open_action_handles_none_from_ensure_issue_cleanly() -> None:
    """When ensure_issue returns None (the new default behavior — allow_create
    defaults to False), the open branch must not raise, retry, or attempt to
    read a gh_issue_number from the return value. It has none to read."""
    projector, _client, _store = _projector()

    with patch(
        "sibyl.monitoring.incident_projector_github.ensure_issue", return_value=None
    ) as mock_ensure:
        projector.project({"action": "open", "incident_id": 1, "inserted": True})

    mock_ensure.assert_called_once()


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


def test_escalation_recurrence_comment_names_severity() -> None:
    """A recurrence action carrying Task 3's transition/severity fields must
    produce a distinct comment body naming the new severity, not the generic
    'Recurred' text."""
    projector, client, _store = _projector()

    with patch(
        "sibyl.monitoring.incident_projector_github.ensure_issue", return_value=7
    ) as mock_ensure:
        projector.project(
            {
                "action": "recurrence",
                "transition": "severity_escalated",
                "severity": "critical",
                "incident_id": 1,
                "inserted": False,
                "signature": "risk_breach|domain=crypto",
                "occurrence_count": 42,
            }
        )

    mock_ensure.assert_called_once_with(client, _store, 1)
    client.comment.assert_called_once()
    number, body = client.comment.call_args[0]
    assert number == 7
    assert body == "Escalated to critical (occurrence #42)."


def test_plain_recurrence_comment_unchanged() -> None:
    """An action WITHOUT the transition key (the pre-Task-3 shape, or any
    recurrence action that isn't an escalation) must render byte-identical
    to today's generic comment."""
    projector, client, _store = _projector()

    with patch("sibyl.monitoring.incident_projector_github.ensure_issue", return_value=7):
        projector.project(
            {
                "action": "recurrence",
                "incident_id": 1,
                "inserted": False,
                "occurrence_count": 42,
            }
        )

    number, body = client.comment.call_args[0]
    assert number == 7
    assert body == "Recurred (occurrence #42)."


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


# ── delivery-failure propagation (P1c.1 panel) ─────────────────────────
#
# GitHubProjector.project() used to catch-and-swallow everything internally,
# which meant CompositeProjector's per-child try/except could never observe
# a failure here (all_ok stayed True regardless), so IncidentIngress cleared
# the durable pending_escalation marker even when delivery actually failed.
# The panel's fix: this projector no longer catches at all — containment now
# lives one layer up (CompositeProjector / IncidentIngress._project). These
# two tests were rewritten from "swallows and returns None" to "propagates,"
# proving the exception now reaches the caller instead of vanishing here.


def test_project_raises_when_store_get_fails() -> None:
    store = MagicMock()
    store.get.side_effect = RuntimeError("db is down")
    projector, _client, _store = _projector(store=store)

    with pytest.raises(RuntimeError, match="db is down"):
        projector.project({"action": "open", "incident_id": 1})


def test_project_raises_when_ensure_issue_fails() -> None:
    projector, _client, _store = _projector()

    with patch(
        "sibyl.monitoring.incident_projector_github.ensure_issue",
        side_effect=RuntimeError("boom"),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            projector.project({"action": "open", "incident_id": 1})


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


# ---------------------------------------------------------------------------
# #1721 — the issue body must carry the RAW values, not the dedup key
# ---------------------------------------------------------------------------


def _inc_with_payload(payload: object) -> dict:
    return {
        "id": 1,
        "severity": "warning",
        "domain": None,
        "state": "open",
        # What the operator used to get: the canonicalized dedup key, with every
        # number collapsed to `<n>` by incident_signature.py.
        "signature_debug": (
            "model_degradation|||model discrimination degraded: "
            "pearson r=<n> (threshold=<n>), brier=<n>, n=<n>"
        ),
        "payload": payload,
    }


def test_issue_body_carries_raw_observed_values() -> None:
    """The numbers ARE the content for a measurement alert (#1721).

    `signature_debug` is built for HASHING — `r=0.005` and `r=0.033` must collapse
    onto one signature or every re-fire forks a row. Rendering it as the operator
    payload therefore strips exactly the information. The raw message was already
    persisted in `payload`; it was simply never read back.
    """
    raw = "Model discrimination degraded: Pearson r=0.005 (threshold=0.150), Brier=0.2943, n=20"
    body = _issue_body_context(_inc_with_payload({"message": raw, "details": {}}))
    assert "### Observed values" in body
    assert raw in body
    # The canonicalized signature is still present — the dedup key is unchanged.
    assert "pearson r=<n>" in body


def test_issue_body_omits_section_when_payload_unusable() -> None:
    """Fail-soft: a legacy/malformed payload renders exactly as before."""
    for bad in ({}, None, {"message": ""}, {"message": "   "}, {"message": 42}, "notadict"):
        body = _issue_body_context(_inc_with_payload(bad))
        assert "### Observed values" not in body
        assert "Severity: warning" in body


def test_observed_values_survives_a_missing_payload_key() -> None:
    """A row dict predating the payload column must not raise."""
    inc = _inc_with_payload({"message": "x"})
    del inc["payload"]
    assert _observed_values(inc) == ""


def test_observed_values_fence_cannot_be_broken_by_the_message() -> None:
    """Externally-sourced text must not escape its code fence.

    AlertManager uses free-text alert TITLES as the message, so a ``` in the
    content would close a 3-backtick fence early and spill the rest as markdown.
    """
    raw = "before ``` after ```` end"
    body = _issue_body_context(_inc_with_payload({"message": raw, "details": {}}))
    fence_line = next(ln for ln in body.splitlines() if ln.startswith("`"))
    # Fence must be strictly longer than the longest backtick run in the content.
    assert len(fence_line) > 4
    assert body.count(fence_line) == 2, "exactly one opening and one closing fence"
    assert raw in body


def test_observed_values_are_capped_for_the_github_body_limit() -> None:
    """The body has no cap anywhere else, and #1722 made unit-liveness messages
    enumerate the COMPLETE failed-unit set, so they grow with the fleet."""
    raw = "x" * 20000
    body = _issue_body_context(_inc_with_payload({"message": raw, "details": {}}))
    assert len(body) < 12000
    assert "more chars omitted" in body


def test_short_message_is_rendered_untruncated_with_a_plain_fence() -> None:
    """The common case must be untouched: no truncation marker, normal fence."""
    raw = "Model discrimination degraded: Pearson r=0.005 (threshold=0.150), n=20"
    body = _issue_body_context(_inc_with_payload({"message": raw, "details": {}}))
    assert "```\n" + raw + "\n```" in body
    assert "omitted" not in body


def test_recurrence_comment_carries_current_observed_values() -> None:
    """The issue body is written ONCE at creation, so without this the only
    numbers on the issue are whatever was true when it opened — actively
    misleading for a measurement alert whose reading has since moved.
    """
    store, client = MagicMock(), MagicMock()
    store.get.return_value = _inc_with_payload(
        {"message": "Pearson r=0.091 (threshold=0.150), n=46", "details": {}}
    )
    with patch("sibyl.monitoring.incident_projector_github.ensure_issue", return_value=77):
        GitHubProjector(client, store).project(
            {"action": "recurrence", "incident_id": 1, "occurrence_count": 4}
        )
    number, body = client.comment.call_args[0]
    assert number == 77
    assert "occurrence #4" in body
    assert "### Observed values (current)" in body
    assert "r=0.091" in body and "n=46" in body


def test_recurrence_comment_still_posts_when_the_lookup_fails() -> None:
    """A transient DB error on an OPTIONAL enrichment read must not suppress the
    comment. The projection slot is already claimed, so a raise here loses the
    hour's one recurrence notice rather than deferring it.
    """
    store, client = MagicMock(), MagicMock()
    store.get.side_effect = RuntimeError("connection reset")
    with patch("sibyl.monitoring.incident_projector_github.ensure_issue", return_value=77):
        GitHubProjector(client, store).project(
            {"action": "recurrence", "incident_id": 1, "occurrence_count": 4}
        )
    client.comment.assert_called_once()
    _number, body = client.comment.call_args[0]
    assert "occurrence #4" in body
    assert "Observed values" not in body
