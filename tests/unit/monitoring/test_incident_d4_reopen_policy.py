"""A hand-closed signature that recurs REOPENS its issue; it does not mint a new one.

Locked D4 (``docs/superpowers/specs/2026-07-25-incident-p1b-github-projection-design.md``
§3 D) reopened only on ``auto_resolved``; every other close routed a recurrence
to a NEW issue linked ``Relates to #N``. Measured 2026-09-16 against the live
PG on gmk (``docker exec sibyl-db-1 psql -U sibyl -d sibyl``), that inverted the
intent:

    select close_reason, count(*) from incidents
    where gh_issue_number is not null and state='resolved' group by 1;
      operator_resolved  116 | superseded  62 | ttl_expired  59 | auto_resolved  11

    -- new issue minted for a signature that already had one, by prior close:
      operator_resolved  28 | superseded  26 | ttl_expired  18

So the one reason that reopened covered 11 of 248 closes, and closing an issue
by hand was the act that guaranteed the next occurrence arrived as a NEW number
with none of the history. Operator diligence generated backlog.

The two halves of the policy that must not drift:

* ``operator_resolved`` and ``ttl_expired`` REOPEN. The alternative considered
  was a rate limit (suppress the create for N days after a close); rejected
  because it does not bound the series (the same signature still accumulates
  issues forever, just slower) and because the incident is invisible on GitHub
  during the cooldown — a backlog problem traded for a silence problem.
* ``superseded`` does NOT. ``run_supersede_sweep`` closes an incident precisely
  because a NEWER one of the same family strictly contains it, so the successor
  is live and reopening the subset would duplicate it.
"""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.monitoring.incident_github import GitHubError
from sibyl.monitoring.incident_projector_github import ensure_issue
from sibyl.monitoring.incident_reconcile import run_reconcile

SIG_HASH = "b" * 40


def _incident(**overrides: Any) -> dict[str, Any]:
    base = {
        "id": 1,
        "signature_hash": SIG_HASH,
        "signature_debug": "system|||paper books frozen=*",
        "severity": "warning",
        "domain": None,
        "state": "open",
        "close_reason": None,
        "gh_issue_number": None,
        "reopen_count": 0,
        "payload": {
            "message": (
                "2 paper book(s) FROZEN (no equity movement in 3d):\n"
                "- mm_economics: 1 distinct equity over 4115 pts\n"
                "- nhl: 1 distinct equity over 4319 pts"
            )
        },
    }
    base.update(overrides)
    return base


def _store(prior_close_reason: str | None, prior_issue: int | None = 5, **kw: Any) -> MagicMock:
    store = MagicMock()
    store.get.return_value = _incident(**kw)
    store.most_recent_closed.return_value = (
        None
        if prior_close_reason is None
        else {"id": 0, "gh_issue_number": prior_issue, "close_reason": prior_close_reason}
    )
    return store


def _client(create_number: int = 900) -> MagicMock:
    client = MagicMock()
    client.list_open_incident_issues.return_value = []
    client.create_issue.return_value = create_number
    return client


# ── the chosen behaviour, stated per close reason ───────────────────────


@pytest.mark.parametrize("close_reason", ["operator_resolved", "ttl_expired", "auto_resolved"])
def test_recurrence_of_a_closed_signature_reopens_and_never_creates(close_reason):
    store, client = _store(close_reason), _client()

    result = ensure_issue(client, store, 1, allow_create=True)

    assert result == 5
    client.reopen.assert_called_once()
    assert client.reopen.call_args[0][0] == 5
    client.create_issue.assert_not_called()
    store.set_gh_issue_number.assert_called_once_with(1, 5)
    store.increment_reopen_count.assert_called_once_with(1)


def test_a_hand_closed_signature_reopens_rather_than_rate_limiting():
    """The decision, stated as the thing it is NOT. A rate limit would have
    left ``result is None`` with no GitHub write at all during the cooldown —
    the incident silently absent from the tracker. It reopens instead."""
    store, client = _store("operator_resolved"), _client()

    result = ensure_issue(client, store, 1, allow_create=True)

    assert result is not None
    client.reopen.assert_called_once()


def test_superseded_does_not_reopen_but_still_links_back():
    """The successor incident is LIVE; reopening the subset would duplicate it.
    The LINK is unconditional though — only the reopen is a policy verdict."""
    store, client = _store("superseded"), _client(create_number=901)

    result = ensure_issue(client, store, 1, allow_create=True)

    client.reopen.assert_not_called()
    client.create_issue.assert_called_once()
    assert "Relates to #5" in client.create_issue.call_args[0][1]
    assert result == 901


def test_an_unknown_close_reason_does_not_reopen_but_leaves_a_trail(caplog):
    """Fail-closed on an unrecognised reason: a future close_reason must opt IN
    to reopening by getting an entry in ``_REOPEN_COMMENTS``, not inherit it.

    But it must not do so SILENTLY. Panel finding, 2026-09-16: a bare
    ``.get() -> None`` fall-through meant any future close reason (or a legacy
    ``close_reason IS NULL`` row) quietly reinstated the unlinked duplicate
    series this change exists to end, with nothing in the log and no link on
    the issue to notice it by."""
    store, client = _store("quarantined_by_some_future_sweep"), _client(create_number=902)

    with caplog.at_level(logging.INFO, logger="sibyl.monitoring.incident_projector_github"):
        result = ensure_issue(client, store, 1, allow_create=True)

    client.reopen.assert_not_called()
    assert result == 902
    assert "Relates to #5" in client.create_issue.call_args[0][1]
    assert "quarantined_by_some_future_sweep" in caplog.text


def test_reopen_comment_carries_the_current_severity():
    """A CREATE writes the current severity into the new issue's LABELS; a
    reopen updates no label, so a recurrence that escalated would land on an
    issue still labelled from its first filing. The comment carries it (panel
    finding, 2026-09-16); re-labelling is tracked separately."""
    store, client = _store("operator_resolved", severity="critical"), _client()

    ensure_issue(client, store, 1, allow_create=True)

    assert "Current severity: **critical**" in client.reopen.call_args[0][1]


# ── the reopen comment ──────────────────────────────────────────────────


def test_reopen_comment_names_the_hand_close_rather_than_the_auto_resolve():
    """The two reasons must not share wording: an operator reading "Recurred
    after auto-resolve." on an issue they closed themselves is told something
    false about who closed it."""
    op_store, op_client = _store("operator_resolved"), _client()
    ensure_issue(op_client, op_store, 1, allow_create=True)
    op_comment = op_client.reopen.call_args[0][1]

    auto_store, auto_client = _store("auto_resolved"), _client()
    ensure_issue(auto_client, auto_store, 1, allow_create=True)
    auto_comment = auto_client.reopen.call_args[0][1]

    assert "closed by hand" in op_comment
    assert "auto-resolve" not in op_comment
    assert "auto-resolve" in auto_comment


def test_reopen_comment_carries_the_current_observed_values():
    """A CREATE writes the current raw values into the new issue body (#1721).
    Replacing that create with a reopen must carry them too, or the operator
    reads whatever was true the first time this ever fired."""
    store, client = _store("operator_resolved"), _client()

    ensure_issue(client, store, 1, allow_create=True)

    comment = client.reopen.call_args[0][1]
    assert "### Observed values (current)" in comment
    assert "mm_economics: 1 distinct equity over 4115 pts" in comment


def test_reopen_comment_is_redacted():
    """Spec §3 F: redaction is mandatory on every off-box string. The comment
    now carries operator payload, so it can no longer skip the redactor."""
    store, client = _store("operator_resolved"), _client()
    seen: list[str] = []

    def fake_redactor(text: str) -> str:
        seen.append(text)
        return "REDACTED"

    ensure_issue(client, store, 1, redactor=fake_redactor, allow_create=True)

    assert client.reopen.call_args[0][1] == "REDACTED"
    assert any("mm_economics" in s for s in seen)


def test_reopen_comment_survives_a_payload_with_no_message():
    """Fail-soft, like ``_observed_values`` everywhere else: a legacy or
    malformed payload must leave the reopen working with a bare comment."""
    store, client = _store("operator_resolved", payload=None), _client()

    ensure_issue(client, store, 1, allow_create=True)

    comment = client.reopen.call_args[0][1]
    assert "closed by hand" in comment
    assert "Observed values" not in comment


# ── the fallbacks ───────────────────────────────────────────────────────


def test_reopen_failure_creates_an_issue_that_links_back():
    store, client = _store("operator_resolved"), _client(create_number=903)
    client.reopen.side_effect = GitHubError("issue was deleted")

    result = ensure_issue(client, store, 1, allow_create=True)

    assert "Relates to #5" in client.create_issue.call_args[0][1]
    assert result == 903
    store.increment_reopen_count.assert_not_called()


def test_a_prior_close_with_no_issue_number_cannot_be_reopened():
    store, client = _store("operator_resolved", prior_issue=None), _client(create_number=904)

    result = ensure_issue(client, store, 1, allow_create=True)

    client.reopen.assert_not_called()
    assert result == 904


# ── driven through the real entry point, not just the helper ────────────


def test_the_sweep_that_owns_creation_reopens_and_mints_no_new_issue():
    """``run_reconcile`` is the ONLY caller that passes ``allow_create=True``,
    so it is the only place in the system that can mint an issue. Drive it for
    real — a fake ``ensure_issue`` would prove nothing about the policy.

    ``stats["creates"]`` still counts 1. That counter is
    ``if n not in open_nums`` — "this pass surfaced an issue that was not
    already open" — so it counts a reopen too, and it did BEFORE this PR as
    well: the same recurrence used to return a brand-new number, equally absent
    from ``open_nums``. The per-sweep budget consumed is therefore unchanged by
    the policy change; only the GitHub write changed, from create to reopen.
    Asserted here so a future reading of the counter as "issues created" is
    caught by a test rather than by a wrong number in a log."""
    inc = _incident()
    store = MagicMock()
    store.incidents_needing_issue.return_value = [inc]
    store.get.return_value = inc
    store.most_recent_closed.return_value = {
        "id": 0,
        "gh_issue_number": 5,
        "close_reason": "operator_resolved",
    }
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []
    client = _client()

    stats = run_reconcile(store, client, max_creates=5)

    client.create_issue.assert_not_called()
    client.reopen.assert_called_once()
    assert stats["creates"] == 1  # budget consumed, but no new issue number
    store.set_gh_issue_number.assert_called_once_with(1, 5)


def test_the_sweep_creates_exactly_one_issue_when_there_is_no_prior():
    """The control: same sweep, no prior close, still creates. Proves the test
    above is measuring the policy and not a broken fixture."""
    inc = _incident()
    store = MagicMock()
    store.incidents_needing_issue.return_value = [inc]
    store.get.return_value = inc
    store.most_recent_closed.return_value = None
    store.active_with_issue.return_value = []
    store.closed_with_issue.return_value = []
    client = _client(create_number=905)

    stats = run_reconcile(store, client, max_creates=5)

    client.create_issue.assert_called_once()
    client.reopen.assert_not_called()
    assert stats["creates"] == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
