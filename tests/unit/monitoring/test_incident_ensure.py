"""Tests for :func:`sibyl.monitoring.incident_projector_github.ensure_issue`.

``ensure_issue`` is the single chokepoint that ever calls
``GitHubClient.create_issue`` — idempotent across create-then-store-crash
(adopt-by-marker) and routing D4 reopen semantics (reopen-first on
auto_resolved recurrence, relates-to on operator_resolved recurrence).

All tests use lightweight fakes for ``client``/``store`` — no real gh CLI,
no real PG.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.monitoring.incident_github import GitHubError
from sibyl.monitoring.incident_projector_github import ensure_issue

SIG_HASH = "a" * 40  # 40 hex chars, like a real signature hash


def _incident(**overrides: Any) -> dict[str, Any]:
    base = {
        "id": 1,
        "signature_hash": SIG_HASH,
        "signature_debug": "kill_switch tripped domain=crypto reason=drawdown",
        "severity": "critical",
        "domain": "crypto",
        "state": "open",
        "close_reason": None,
        "gh_issue_number": None,
        "reopen_count": 0,
    }
    base.update(overrides)
    return base


def _store(**overrides: Any) -> MagicMock:
    store = MagicMock()
    store.get.return_value = _incident(**overrides.pop("incident", {}))
    store.most_recent_closed.return_value = overrides.pop("most_recent_closed", None)
    return store


def _client(**overrides: Any) -> MagicMock:
    client = MagicMock()
    client.list_open_incident_issues.return_value = overrides.pop("open_issues", [])
    client.create_issue.return_value = overrides.pop("create_issue_number", 100)
    return client


# ── (a) already projected ───────────────────────────────────────────────


def test_ensure_issue_returns_existing_number_without_create() -> None:
    store = _store(incident={"gh_issue_number": 77})
    client = _client()

    result = ensure_issue(client, store, 1)

    assert result == 77
    client.create_issue.assert_not_called()
    store.set_gh_issue_number.assert_not_called()


# ── (b) adopt by marker ─────────────────────────────────────────────────


def test_ensure_issue_adopts_existing_issue_by_marker() -> None:
    store = _store()
    client = _client()
    open_issues = [{"number": 42, "title": "x", "body": f"context\n\n<!-- sig:{SIG_HASH} -->"}]

    result = ensure_issue(client, store, 1, open_issues=open_issues)

    assert result == 42
    store.set_gh_issue_number.assert_called_once_with(1, 42)
    client.create_issue.assert_not_called()


def test_ensure_issue_adopt_calls_list_open_incident_issues_when_not_passed() -> None:
    store = _store()
    client = _client(open_issues=[{"number": 9, "title": "x", "body": f"<!-- sig:{SIG_HASH} -->"}])

    result = ensure_issue(client, store, 1)

    client.list_open_incident_issues.assert_called_once()
    assert result == 9
    store.set_gh_issue_number.assert_called_once_with(1, 9)


# ── (c) D4 auto_resolved → reopen first ─────────────────────────────────


def test_ensure_issue_d4_auto_resolved_reopens_prior_issue() -> None:
    store = _store(
        most_recent_closed={"id": 0, "gh_issue_number": 9, "close_reason": "auto_resolved"}
    )
    client = _client()

    result = ensure_issue(client, store, 1)

    client.reopen.assert_called_once()
    reopen_args = client.reopen.call_args[0]
    assert reopen_args[0] == 9
    store.set_gh_issue_number.assert_called_once_with(1, 9)
    store.increment_reopen_count.assert_called_once_with(1)
    client.create_issue.assert_not_called()
    assert result == 9


# ── (d) reopen raises → fall through to create ──────────────────────────


def test_ensure_issue_d4_reopen_failure_falls_through_to_create() -> None:
    store = _store(
        most_recent_closed={"id": 0, "gh_issue_number": 9, "close_reason": "auto_resolved"}
    )
    client = _client(create_issue_number=200)
    client.reopen.side_effect = GitHubError("issue deleted")

    result = ensure_issue(client, store, 1, allow_create=True)

    client.reopen.assert_called_once()
    client.create_issue.assert_called_once()
    store.set_gh_issue_number.assert_called_once_with(1, 200)
    store.increment_reopen_count.assert_not_called()
    assert result == 200


# ── (e) D4 operator_resolved → reopen (was: relates-to new issue) ────────


def test_ensure_issue_d4_operator_resolved_reopens_instead_of_creating() -> None:
    """The D4 policy change: a hand-closed signature that recurs reopens the
    SAME issue. Under locked D4 this created a new one linked ``Relates to
    #5`` — which is how operator diligence generated backlog (28 duplicate
    mints after an operator_resolved close, measured on the live PG)."""
    store = _store(
        most_recent_closed={"id": 0, "gh_issue_number": 5, "close_reason": "operator_resolved"}
    )
    client = _client(create_issue_number=300)

    result = ensure_issue(client, store, 1, allow_create=True)

    client.reopen.assert_called_once()
    assert client.reopen.call_args[0][0] == 5
    client.create_issue.assert_not_called()
    store.set_gh_issue_number.assert_called_once_with(1, 5)
    store.increment_reopen_count.assert_called_once_with(1)
    assert result == 5


def test_ensure_issue_d4_operator_resolved_reopen_failure_creates_with_relates() -> None:
    """``Relates to #N`` survives as the FALLBACK, not the happy path: when the
    prior issue cannot be reopened at all (deleted/transferred/locked), the
    created issue still links back so the trail is not lost."""
    store = _store(
        most_recent_closed={"id": 0, "gh_issue_number": 5, "close_reason": "operator_resolved"}
    )
    client = _client(create_issue_number=300)
    client.reopen.side_effect = GitHubError("issue deleted")

    result = ensure_issue(client, store, 1, allow_create=True)

    client.reopen.assert_called_once()
    client.create_issue.assert_called_once()
    assert "Relates to #5" in client.create_issue.call_args[0][1]
    store.set_gh_issue_number.assert_called_once_with(1, 300)
    store.increment_reopen_count.assert_not_called()
    assert result == 300


# ── (f) plain create ──────────────────────────────────────────────────


def test_ensure_issue_plain_create_stamps_labels_and_number() -> None:
    store = _store()
    client = _client(create_issue_number=55)

    result = ensure_issue(client, store, 1, allow_create=True)

    client.create_issue.assert_called_once()
    title, body, labels = client.create_issue.call_args[0]
    assert labels == ["incident", "sev/critical", "domain/crypto"]
    assert "[critical]" in title
    store.set_gh_issue_number.assert_called_once_with(1, 55)
    store.increment_reopen_count.assert_not_called()
    assert result == 55


def test_ensure_issue_plain_create_no_domain_label_when_domain_none() -> None:
    store = _store(incident={"domain": None})
    client = _client(create_issue_number=55)

    ensure_issue(client, store, 1, allow_create=True)

    _title, _body, labels = client.create_issue.call_args[0]
    assert labels == ["incident", "sev/critical"]


# ── (g) marker survives redaction ───────────────────────────────────────


def test_ensure_issue_body_marker_intact() -> None:
    store = _store()
    client = _client(create_issue_number=61)

    ensure_issue(client, store, 1, allow_create=True)

    _title, body, _labels = client.create_issue.call_args[0]
    assert f"<!-- sig:{SIG_HASH} -->" in body


# ── (h) no incident ──────────────────────────────────────────────────


def test_ensure_issue_returns_none_when_incident_missing() -> None:
    store = MagicMock()
    store.get.return_value = None
    client = _client()

    result = ensure_issue(client, store, 999)

    assert result is None
    client.create_issue.assert_not_called()
    client.list_open_incident_issues.assert_not_called()
    store.set_gh_issue_number.assert_not_called()


# ── (i) create raises → fail-soft None ──────────────────────────────────


def test_ensure_issue_create_failure_returns_none() -> None:
    store = _store()
    client = _client()
    client.create_issue.side_effect = GitHubError("rate limited")

    result = ensure_issue(client, store, 1, allow_create=True)

    assert result is None
    store.set_gh_issue_number.assert_not_called()


# ── redactor injection ───────────────────────────────────────────────


def test_ensure_issue_uses_injected_redactor() -> None:
    store = _store()
    client = _client(create_issue_number=61)
    calls: list[str] = []

    def fake_redactor(text: str) -> str:
        calls.append(text)
        return text

    ensure_issue(client, store, 1, redactor=fake_redactor, allow_create=True)

    assert len(calls) >= 2  # title + body context each pass through redactor


def test_ensure_issue_reopen_comment_mentions_recurrence() -> None:
    store = _store(
        most_recent_closed={"id": 0, "gh_issue_number": 9, "close_reason": "auto_resolved"}
    )
    client = _client()

    ensure_issue(client, store, 1)

    _number, comment = client.reopen.call_args[0]
    assert isinstance(comment, str) and comment  # non-empty comment string


# ── (j) D4 null issue number → falls through to create (Minor T4) ───────


def test_ensure_issue_auto_resolved_with_null_issue_number_falls_through_to_create() -> None:
    """A prior auto_resolved incident with gh_issue_number=None can't be reopened.

    Guards the ``prior["gh_issue_number"] is not None`` check in ensure_issue's
    D4 branch — without it, ``int(None)`` would raise instead of falling
    through to a normal create.
    """
    store = _store(
        most_recent_closed={"id": 0, "gh_issue_number": None, "close_reason": "auto_resolved"}
    )
    client = _client(create_issue_number=400)

    result = ensure_issue(client, store, 1, allow_create=True)

    client.reopen.assert_not_called()
    client.create_issue.assert_called_once()
    store.set_gh_issue_number.assert_called_once_with(1, 400)
    store.increment_reopen_count.assert_not_called()
    assert result == 400


# ── (k) allow_create=False gates create, ungated paths still work ───────


def test_ensure_issue_default_blocks_create_when_no_candidate() -> None:
    """The new default (allow_create omitted, i.e. False): no existing
    number, no adopt candidate, no D4 candidate -> None, create_issue never
    called. This is the live path's new baseline behavior."""
    store = _store()
    client = _client()

    result = ensure_issue(client, store, 1)

    assert result is None
    client.create_issue.assert_not_called()
    store.set_gh_issue_number.assert_not_called()


def test_ensure_issue_default_still_blocks_create_on_operator_resolved_reopen_failure() -> None:
    """allow_create=False (default) + an operator_resolved prior whose reopen
    FAILS: the Relates-to issue needs a create, which is gated off -> None.
    Reaching the reopen no longer means reaching the create."""
    store = _store(
        most_recent_closed={"id": 0, "gh_issue_number": 5, "close_reason": "operator_resolved"}
    )
    client = _client()
    client.reopen.side_effect = GitHubError("issue deleted")

    result = ensure_issue(client, store, 1)

    assert result is None
    client.create_issue.assert_not_called()
    store.set_gh_issue_number.assert_not_called()


def test_ensure_issue_repeated_gated_calls_on_operator_resolved_are_idempotent() -> None:
    """Repeated allow_create=False calls against an operator_resolved D4 prior
    must never CREATE, and must be idempotent in what they do mutate — the
    invariant above the create gate is "pure or idempotent-only", not "pure"
    (spec docs/superpowers/specs/2026-07-26-incident-sweep-only-create-design.md
    §5.1). The operator_resolved branch now reopens, exactly as the
    auto_resolved branch already did: reopening an already-open issue
    short-circuits to success in ``GitHubClient._run_idempotent_or_retry``, and
    the first call stamps ``gh_issue_number`` so a real store returns at the top
    of ``ensure_issue`` on the second. The MagicMock store here has no such
    memory, which is why the reopen is asserted twice rather than once."""
    store = _store(
        most_recent_closed={"id": 0, "gh_issue_number": 5, "close_reason": "operator_resolved"}
    )
    client = _client()

    first = ensure_issue(client, store, 1)
    second = ensure_issue(client, store, 1)

    assert first == 5
    assert second == 5
    client.create_issue.assert_not_called()
    client.comment.assert_not_called()
    assert client.reopen.call_count == 2
    assert {c[0][0] for c in client.reopen.call_args_list} == {5}
    assert store.set_gh_issue_number.call_args_list == [((1, 5),), ((1, 5),)]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
