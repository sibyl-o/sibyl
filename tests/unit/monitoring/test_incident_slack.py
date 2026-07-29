"""Tests for :mod:`sibyl.monitoring.incident_slack`.

``SlackClient`` is a thin, synchronous wrapper over ``chat.postMessage``
(sync, not async — it must match the synchronous ``.project(action)``
interface every other projector in this system uses). ``SlackProjector``
posts a rich incident notice on open/recurrence, respecting ``muted_until``.
All tests inject a fake poster — no real network, no real Slack API.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.monitoring.incident_slack import SlackClient, SlackError, SlackProjector

SIG_HASH = "a" * 40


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
        "muted_until": None,
    }
    base.update(overrides)
    return base


def _store(**overrides: Any) -> MagicMock:
    store = MagicMock()
    store.get.return_value = _incident(**overrides.pop("incident", {}))
    return store


# ── SlackClient ──────────────────────────────────────────────────────────


def test_slack_client_post_success() -> None:
    calls = []

    def poster(payload: dict) -> dict:
        calls.append(payload)
        return {"status_code": 200, "body": {"ok": True}}

    client = SlackClient("xoxb-fake", "C123", poster=poster)
    client.post("hello", [{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}])

    assert len(calls) == 1
    assert calls[0]["channel"] == "C123"
    assert calls[0]["text"] == "hello"
    assert calls[0]["blocks"][0]["type"] == "section"


def test_slack_client_post_raises_on_http_error() -> None:
    client = SlackClient(
        "xoxb-fake", "C123", poster=lambda payload: {"status_code": 500, "body": {}}
    )
    with pytest.raises(SlackError):
        client.post("hello", [])


def test_slack_client_post_raises_on_ok_false() -> None:
    client = SlackClient(
        "xoxb-fake",
        "C123",
        poster=lambda payload: {
            "status_code": 200,
            "body": {"ok": False, "error": "not_in_channel"},
        },
    )
    with pytest.raises(SlackError):
        client.post("hello", [])


def test_slack_client_from_env_none_when_token_unset(monkeypatch) -> None:
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setenv("SLACK_CHANNEL_INCIDENTS", "C123")
    assert SlackClient.from_env() is None


def test_slack_client_from_env_none_when_channel_unset(monkeypatch) -> None:
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.delenv("SLACK_CHANNEL_INCIDENTS", raising=False)
    assert SlackClient.from_env() is None


def test_slack_client_from_env_returns_client_when_both_set(monkeypatch) -> None:
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.setenv("SLACK_CHANNEL_INCIDENTS", "C123")
    client = SlackClient.from_env()
    assert client is not None
    assert client.channel == "C123"


# ── SlackProjector: open ─────────────────────────────────────────────────


def test_open_action_always_posts() -> None:
    store = _store()
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "open", "incident_id": 1, "occurrence_count": 1}
    )

    client.post.assert_called_once()
    text, blocks = client.post.call_args[0]
    assert "critical" in text
    assert any(b.get("type") == "actions" for b in blocks)
    # incident text must be a section block, never a header (150-char cap trap)
    assert not any(b.get("type") == "header" for b in blocks)


def test_open_action_shows_pending_when_no_gh_issue() -> None:
    store = _store(incident={"gh_issue_number": None})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "open", "incident_id": 1, "occurrence_count": 1}
    )

    text, _blocks = client.post.call_args[0]
    assert "pending" in text.lower()


def test_open_action_shows_issue_link_when_present() -> None:
    store = _store(incident={"gh_issue_number": 42})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "open", "incident_id": 1, "occurrence_count": 1}
    )

    text, _blocks = client.post.call_args[0]
    assert "42" in text


def test_open_action_escapes_mrkdwn_special_chars() -> None:
    store = _store(incident={"signature_debug": "alert <!channel> & <script>"})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "open", "incident_id": 1, "occurrence_count": 1}
    )

    text, _blocks = client.post.call_args[0]
    assert "<!channel>" not in text
    assert "&lt;!channel&gt;" in text
    assert "&amp;" in text


def test_open_action_truncates_long_signature_debug() -> None:
    """Long signature_debug is capped at 200 chars.

    Padding uses short space-separated tokens — NOT a monotone char run —
    because redact()'s high-entropy catch-all collapses any >=40-char
    alnum run to '[redacted]' before truncation ever engages, which made
    an earlier version of this test vacuous (Task-3 review finding)."""
    sig = "zq " * 250  # 750 chars; survives redact() unchanged (runs of 2, space-broken)
    store = _store(incident={"signature_debug": sig})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "open", "incident_id": 1, "occurrence_count": 1}
    )

    text, _blocks = client.post.call_args[0]
    assert sig not in text  # the full 750-char string never appears
    # 200-char cap => at most floor(200/3)+1 = 67 "zq" tokens survive; with
    # NO cap all 250 would appear — falsifiable against cap removal. The
    # LOWER bound is the anti-vacuity tripwire (final-panel finding): if a
    # future redact() change ever collapses this padding the way the
    # original monotone padding collapsed, count drops to 0 and this test
    # must FAIL LOUDLY instead of silently guarding nothing again.
    assert 60 <= text.count("zq") <= 67


def test_truncation_never_produces_a_dangling_partial_entity() -> None:
    """Truncate the REDACTED text at 200 chars BEFORE escaping (not after,
    panel-flagged) — escaping first then truncating can cut a multi-char
    entity in half (e.g. leave a dangling '&a' where '&amp;' was meant).

    Padding is space-separated short tokens (survives redact() unchanged —
    see test above for why a monotone run would make this vacuous). Sweeps
    pad lengths 190-204 so the '<>&' specials cross the 200-char boundary:
    with the correct truncate-first order, each special either survives
    whole (escaped to a complete entity) or is dropped whole; with the
    buggy escape-first order, truncation at 200 lands inside a multi-char
    entity for several pad lengths in this range and the assertion below
    catches the dangling fragment."""
    import re

    for pad_len in range(190, 205):
        padding = ("ab " * 100)[:pad_len]  # space-broken, redact-survivable
        store = _store(incident={"signature_debug": padding + "<>&" + "z" * 20})
        client = MagicMock()

        SlackProjector(client, store).project(
            {"action": "open", "incident_id": 1, "occurrence_count": 1}
        )

        text, _blocks = client.post.call_args[0]
        # Every '&' in the FINAL posted text must begin a COMPLETE entity.
        for m in re.finditer("&", text):
            fragment = text[m.start() : m.start() + 6]
            assert fragment.startswith(("&amp;", "&lt;", "&gt;")), (
                f"dangling entity fragment at pad_len={pad_len}: {fragment!r}"
            )


# ── SlackProjector: recurrence + muted_until ──────────────────────────────


def test_recurrence_posts_when_not_muted() -> None:
    store = _store(incident={"muted_until": None})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "recurrence", "incident_id": 1, "occurrence_count": 3}
    )

    client.post.assert_called_once()
    text, _blocks = client.post.call_args[0]
    assert "3" in text


def test_escalation_recurrence_renders_transition_line() -> None:
    """A recurrence action carrying Task 3's transition/severity fields must
    render a distinct 'Escalated to <severity>' line, not just the generic
    'Recurred (occurrence #N)' notice."""
    store = _store(incident={"muted_until": None})
    client = MagicMock()

    SlackProjector(client, store).project(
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

    client.post.assert_called_once()
    text, _blocks = client.post.call_args[0]
    assert "Escalated to critical" in text
    assert "occurrence #42" in text


def test_plain_recurrence_slack_rendering_unchanged() -> None:
    """An action WITHOUT the transition key (plain recurrence) must keep
    today's exact generic notice — no 'Escalated' text anywhere, and the
    notice still leads with the existing 'Recurred (occurrence #N)' line."""
    store = _store(incident={"muted_until": None})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "recurrence", "incident_id": 1, "occurrence_count": 42}
    )

    text, _blocks = client.post.call_args[0]
    assert "Escalated" not in text
    assert text.startswith("Recurred (occurrence #42)\n")


def test_recurrence_skips_silently_when_muted_in_future() -> None:
    future = datetime.now(UTC) + timedelta(hours=1)
    store = _store(incident={"muted_until": future})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "recurrence", "incident_id": 1, "occurrence_count": 3}
    )

    client.post.assert_not_called()


def test_recurrence_posts_when_muted_until_in_past() -> None:
    past = datetime.now(UTC) - timedelta(hours=1)
    store = _store(incident={"muted_until": past})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "recurrence", "incident_id": 1, "occurrence_count": 3}
    )

    client.post.assert_called_once()


def test_recurrence_muted_until_naive_datetime_does_not_crash_or_hang_muted() -> None:
    """The panel's sharpest finding (§10): a naive (tz-unaware) muted_until
    would raise TypeError on `aware > naive` comparison. Since project() no
    longer catches internally (P1c.1 panel fix), that TypeError would
    propagate out to CompositeProjector and permanently starve Slack notices
    for every future recurrence of this incident (the naive value never
    heals itself) — a failure no mocked unit test injecting Python
    datetimes directly would normally catch. This test deliberately injects
    a NAIVE datetime (no tzinfo) to prove _is_muted's defensive
    normalization handles it instead of crashing."""
    naive_past = datetime(2020, 1, 1)  # far in the past, no tzinfo
    store = _store(incident={"muted_until": naive_past})
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "recurrence", "incident_id": 1, "occurrence_count": 3}
    )

    # Must NOT be treated as muted-forever (the failure mode a bare
    # TypeError swallowed by fail-soft would produce) — a naive datetime
    # far in the past normalizes to "not muted" and the notice posts.
    client.post.assert_called_once()


# ── SlackProjector: no-ops + fail-soft ─────────────────────────────────────


def test_schedule_close_action_is_a_noop() -> None:
    store = _store()
    client = MagicMock()

    SlackProjector(client, store).project({"action": "schedule_close", "incident_id": 1})

    client.post.assert_not_called()


def test_unknown_action_is_a_noop() -> None:
    store = _store()
    client = MagicMock()

    SlackProjector(client, store).project({"action": "frobnicate", "incident_id": 1})

    client.post.assert_not_called()


# SlackProjector.project() used to catch-and-swallow everything internally,
# which meant CompositeProjector's per-child try/except could never observe
# a failure here (all_ok stayed True regardless), so IncidentIngress cleared
# the durable pending_escalation marker even when delivery actually failed.
# The panel's fix: this projector no longer catches at all — containment now
# lives one layer up (CompositeProjector / IncidentIngress._project). These
# two tests were rewritten from "swallows, must not raise" to "propagates,"
# proving the exception now reaches the caller instead of vanishing here.
# The end-to-end containment property (raise here -> caught by
# CompositeProjector -> pending_escalation marker survives) is covered by
# test_incident_projector_composite.py's
# test_end_to_end_slack_failure_keeps_escalation_marker_pending.


def test_project_raises_when_client_post_fails() -> None:
    store = _store()
    client = MagicMock()
    client.post.side_effect = SlackError("rate limited")

    with pytest.raises(SlackError, match="rate limited"):
        SlackProjector(client, store).project(
            {"action": "open", "incident_id": 1, "occurrence_count": 1}
        )


def test_project_raises_when_store_get_fails() -> None:
    store = MagicMock()
    store.get.side_effect = RuntimeError("db down")
    client = MagicMock()

    with pytest.raises(RuntimeError, match="db down"):
        SlackProjector(client, store).project(
            {"action": "recurrence", "incident_id": 1, "occurrence_count": 1}
        )


def test_open_action_when_incident_missing_does_not_post() -> None:
    store = MagicMock()
    store.get.return_value = None
    client = MagicMock()

    SlackProjector(client, store).project(
        {"action": "open", "incident_id": 999, "occurrence_count": 1}
    )

    client.post.assert_not_called()
