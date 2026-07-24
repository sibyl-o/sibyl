"""Tests for :mod:`sibyl.dispatch.pr_merge_consumer`.

Verifies the confirmed→merge / denied→close routing, PR-number parsing,
and that every consumed action is marked consumed (idempotency) — with an
injected gh runner and a fake ChatActions, no GitHub or DB.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock

from sibyl.chat_ops.actions import ChatAction
from sibyl.dispatch import pr_merge_consumer as pmc


def _action(action_id: int, status: str, payload: dict) -> ChatAction:
    now = datetime.now(UTC)
    return ChatAction(
        action_id=action_id,
        kind="PR",
        payload=payload,
        requested_by="auto-dev",
        requested_at=now,
        expires_at=now,
        status=status,
        resolved_by="telegram:@dro",
    )


def _fake_chat_actions(actions):
    ca = MagicMock()
    ca.consumable.return_value = actions
    return ca


def _recording_gh(
    state: str = "OPEN", action_rc: int = 0, action_err: str = "", ub_rc: int = 0, ub_err: str = ""
):
    """Fake gh: answers the `pr view --json state` preflight with ``state``;
    `update-branch` returns ``ub_rc``/``ub_err``; merge/close returns ``action_rc``."""
    calls: list[list[str]] = []

    def run(args):
        calls.append(args)
        if args[1] == "view":
            return (0, json.dumps({"state": state}), "")
        if args[1] == "update-branch":
            return (ub_rc, "", ub_err)
        return (action_rc, "" if action_rc else "ok", action_err)  # merge / close

    run.calls = calls  # type: ignore[attr-defined]
    return run


def _action_verbs(calls):
    """The non-preflight gh verbs, e.g. ['merge'] or ['close']."""
    return [c[1] for c in calls if c[1] != "view"]


# ── PR-number parsing ─────────────────────────────────────────────────


def test_pr_number_from_url() -> None:
    assert pmc._pr_number({"pr_url": "https://github.com/sibyl-o/sibyl/pull/643"}) == "643"


def test_pr_number_explicit_field_wins() -> None:
    assert pmc._pr_number({"pr_number": 99, "pr_url": "…/pull/643"}) == "99"


def test_pr_number_none_when_unresolvable() -> None:
    assert pmc._pr_number({"pr_url": "not-a-pr-url"}) is None


# ── confirmed → merge ─────────────────────────────────────────────────


def test_confirmed_merges_squash_and_marks_consumed() -> None:
    gh = _recording_gh()
    ca = _fake_chat_actions(
        [_action(7, "confirmed", {"pr_url": "https://github.com/sibyl-o/sibyl/pull/643"})]
    )
    counts = pmc.consume_pending_prs(chat_actions=ca, gh_runner=gh)
    assert counts == {"merged": 1, "closed": 0, "errors": 0}
    # preflight (view) → update-branch (rebase onto base) → merge
    assert _action_verbs(gh.calls) == ["update-branch", "merge"]
    ca.mark_consumed.assert_called_once()
    assert ca.mark_consumed.call_args.kwargs["outcome"]["merged"] is True


def test_confirmed_update_branch_conflict_is_needs_manual_no_merge() -> None:
    """A stale PR that update-branch can't auto-resolve → clear error, and
    we do NOT attempt the doomed merge."""
    gh = _recording_gh(ub_rc=1, ub_err="merge conflict between base and head")
    ca = _fake_chat_actions(
        [_action(21, "confirmed", {"pr_url": "https://github.com/sibyl-o/sibyl/pull/648"})]
    )
    counts = pmc.consume_pending_prs(chat_actions=ca, gh_runner=gh)
    assert counts == {"merged": 0, "closed": 0, "errors": 1}
    assert "merge" not in _action_verbs(gh.calls)  # never attempted the merge
    assert "manual rebase" in ca.mark_consumed.call_args.kwargs["outcome"]["error"]


# ── denied → close ────────────────────────────────────────────────────


def test_denied_closes_and_marks_consumed() -> None:
    gh = _recording_gh()
    ca = _fake_chat_actions(
        [_action(8, "denied", {"pr_url": "https://github.com/sibyl-o/sibyl/pull/644"})]
    )
    counts = pmc.consume_pending_prs(chat_actions=ca, gh_runner=gh)
    assert counts == {"merged": 0, "closed": 1, "errors": 0}
    assert _action_verbs(gh.calls) == ["close"]
    assert ca.mark_consumed.call_args.kwargs["outcome"]["closed"] is True


# ── idempotency vs out-of-band PR state ───────────────────────────────


def test_confirmed_already_merged_is_idempotent_no_merge_call() -> None:
    gh = _recording_gh(state="MERGED")
    ca = _fake_chat_actions(
        [_action(11, "confirmed", {"pr_url": "https://github.com/sibyl-o/sibyl/pull/646"})]
    )
    counts = pmc.consume_pending_prs(chat_actions=ca, gh_runner=gh)
    assert counts == {"merged": 1, "closed": 0, "errors": 0}
    assert _action_verbs(gh.calls) == []  # never tried to re-merge
    assert ca.mark_consumed.call_args.kwargs["outcome"]["already"] is True


def test_denied_already_closed_is_idempotent_no_close_call() -> None:
    gh = _recording_gh(state="CLOSED")
    ca = _fake_chat_actions(
        [_action(12, "denied", {"pr_url": "https://github.com/sibyl-o/sibyl/pull/647"})]
    )
    counts = pmc.consume_pending_prs(chat_actions=ca, gh_runner=gh)
    assert counts == {"merged": 0, "closed": 1, "errors": 0}
    assert _action_verbs(gh.calls) == []


# ── error paths ───────────────────────────────────────────────────────


def test_missing_pr_number_counts_error_but_still_consumes() -> None:
    gh = _recording_gh()
    ca = _fake_chat_actions([_action(9, "confirmed", {"pr_url": "garbage"})])
    counts = pmc.consume_pending_prs(chat_actions=ca, gh_runner=gh)
    assert counts["errors"] == 1
    assert gh.calls == []  # never reached gh
    # still marked consumed so it doesn't loop forever
    ca.mark_consumed.assert_called_once()
    assert "error" in ca.mark_consumed.call_args.kwargs["outcome"]


def test_gh_merge_failure_raises_and_counts_error() -> None:
    # rc != 0 now raises in _process_pr → outer handler records the error
    # (matches promote/halt consumers; no silent "consumed-but-failed").
    gh = _recording_gh(action_rc=1, action_err="merge conflict")
    ca = _fake_chat_actions(
        [_action(10, "confirmed", {"pr_url": "https://github.com/sibyl-o/sibyl/pull/645"})]
    )
    counts = pmc.consume_pending_prs(chat_actions=ca, gh_runner=gh)
    assert counts == {"merged": 0, "closed": 0, "errors": 1}
    outcome = ca.mark_consumed.call_args.kwargs["outcome"]
    assert "error" in outcome
    assert "merge conflict" in outcome["error"]
