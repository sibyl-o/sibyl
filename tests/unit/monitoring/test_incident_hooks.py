"""The incident hook fires on actionable severity in BOTH stacks, fail-soft."""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock, patch

import pytest

from sibyl.monitoring.alert_manager import AlertConfig, AlertLevel, AlertManager
from sibyl.monitoring.incident_projector_dryrun import DryRunProjector
from sibyl.monitoring.incident_projector_github import GitHubProjector
from sibyl.monitoring.webhooks import WebhookConfig, WebhookNotifier


@pytest.mark.asyncio
async def test_webhook_invokes_incident_hook_on_critical():
    calls = []

    def hook(event_type, message, severity, details):
        calls.append((event_type, severity))

    n = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=hook)
    await n.notify("ledger_drift", "drift", severity="critical")
    assert calls == [("ledger_drift", "critical")]


@pytest.mark.asyncio
async def test_webhook_incident_hook_failure_never_breaks_notify(monkeypatch):
    """The doctrine is "never BREAK the webhook" — not "never report".

    Both halves are pinned here, because the distinction is the whole point. A
    raising hook must not propagate and must not abort the notification path
    below it: the Slack projection is still worth having when the record write
    failed. What it must NOT do is stamp success. The return value used to be
    completely independent of the hook's outcome on every path — this one fell
    through to the legacy no-URL `return True` — so a caller counting returns
    could not see a failed system-of-record write. `doctor_digest` renders
    exactly that count as "N incident(s) could not be delivered to the incident
    queue", and on a hook-only host it counted zero while PG received nothing.

    A successful webhook does not launder it either: the POST below SUCCEEDS
    here and the result is still False, because Slack is the projection and PG
    `incidents` is the record.
    """
    # An ambient channel would route this critical away from the URL path.
    for var in ("SLACK_CHANNEL_PAGES", "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    def hook(event_type, message, severity, details):
        raise RuntimeError("ingress down")

    posted: list[str] = []

    class _Resp:
        status_code = 200
        text = "ok"

    class _Client:
        def __init__(self, timeout=None):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None, headers=None):
            posted.append(url)
            return _Resp()

    fake_httpx = types.SimpleNamespace(AsyncClient=_Client, TimeoutException=TimeoutError)

    n = WebhookNotifier(WebhookConfig(urls=["https://example.invalid/hook"]), incident_hook=hook)
    with patch.dict(sys.modules, {"httpx": fake_httpx}):
        ok = await n.notify("ledger_drift", "drift", severity="critical")

    assert posted == ["https://example.invalid/hook"], (
        "the hook's failure aborted the send path — the doctrine it must preserve"
    )
    assert ok is False, "a failed system-of-record write reported as delivered"


@pytest.mark.asyncio
async def test_webhook_hook_only_host_reports_a_RAISING_hook_as_undelivered(monkeypatch):
    """The configuration where the hook is the ONLY surface — no URLs, no channel.

    This is the path `can_deliver` newly admits (a live hook counts as a delivery
    surface because it is the system of record). Its failure is therefore total:
    nothing reached PG, and there is no Slack projection to notice from.
    """
    for var in ("SLACK_CHANNEL_PAGES", "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    def hook(event_type, message, severity, details):
        raise RuntimeError("ingress down")

    n = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=hook)
    assert await n.notify("ledger_drift", "drift", severity="critical") is False


def test_notify_sync_carries_the_hook_failure_to_a_non_async_caller(monkeypatch):
    """Deliberately NOT an async test — the sync wrapper is the reporting path.

    `notify_sync` only returns a real result when no loop is running: inside one
    it schedules a fire-and-forget task and returns True, which no return value
    could carry. `doctor_digest` runs from a systemd unit with no loop, so it is
    on the branch that can report — but only if `notify()` gives it something to
    report, which before this it never did for a hook failure.
    """
    for var in ("SLACK_CHANNEL_PAGES", "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    def hook(event_type, message, severity, details):
        raise RuntimeError("ingress down")

    n = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=hook)
    assert n.can_deliver("ledger_drift", "critical") is True
    assert n.notify_sync("ledger_drift", "drift", severity="critical") is False


@pytest.mark.asyncio
async def test_webhook_hook_only_host_still_reports_SUCCESS_when_the_hook_works(monkeypatch):
    """The over-correction guard, and the legacy no-op it must not disturb.

    A working hook with nothing else configured is a SUCCESSFUL delivery — the
    record got it — and a notifier with no hook and nothing configured has not
    suffered a failed send either. Returning False for either would make every
    such caller log a phantom error, which is the behaviour the no-URL tail was
    written to prevent.
    """
    for var in ("SLACK_CHANNEL_PAGES", "SLACK_BOT_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    n = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=lambda *a: None)
    assert await n.notify("ledger_drift", "drift", severity="critical") is True

    bare = WebhookNotifier(WebhookConfig(urls=[]))
    assert await bare.notify("ledger_drift", "drift", severity="critical") is True


@pytest.mark.asyncio
async def test_webhook_invokes_incident_hook_on_info_recovery_event():
    """A recovery event must reach the ingress DESPITE being info severity.

    `paper_daemon_down` is a key of `RECOVERY_PAIRS`, and `ttl_due_closes`
    EXCLUDES every such key ("quiet != recovered"). So the paired recovery event
    is the ONLY path that ever closes those rows. Recoveries are sent at `info`
    by design, and `incident_severities` is {critical, warning} — gating the hook
    on it dropped them here and made every paper_daemon_down incident immortal
    (#1610/#1611 sat open 5 days with recovery_pending_since NULL, while the
    watchdog had logged "recovery notified" and its send had truly succeeded).
    """
    calls = []

    def hook(event_type, message, severity, details):
        calls.append((event_type, severity))

    n = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=hook)
    assert await n.notify("paper_daemon_recovered", "back up", severity="info") is True
    assert calls == [("paper_daemon_recovered", "info")]


@pytest.mark.asyncio
async def test_webhook_forwards_every_registered_event_regardless_of_severity():
    """#1726: the webhook no longer filters for the incident bridge.

    This test REPLACES `test_webhook_does_not_invoke_incident_hook_on_plain_info`,
    which pinned the old contract (a webhook-level `incident_severities` gate).
    That gate is gone: it was notification policy sitting upstream of the system
    of record, and it is what dropped info-severity recoveries and made
    recovery-paired incidents immortal (#1723).

    The guarantee that test protected — a plain info alert must not become an
    incident — is NOT dropped. It moved one layer down, to the authority that
    owns severity policy, and is pinned by
    `test_incident_ingress.py::test_info_severity_is_ignored`
    (`store.record.assert_not_called()`). Enforcing it in two places is exactly
    the duplication that produced the bug.
    """
    calls = []

    def hook(event_type, message, severity, details):
        calls.append((event_type, severity))

    n = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=hook)
    assert await n.notify("large_trade", "filled", severity="info") is True
    assert calls == [("large_trade", "info")]


@pytest.mark.asyncio
async def test_webhook_forwards_to_incident_bridge_despite_notify_events_and_dedup():
    """#1726: notification-shaping gates must not gate the system of record.

    Two gates used to sit ABOVE the bridge and `return True`, so each silently
    suppressed an SoR write while reporting success:
      * `notify_events` — narrowing it for Slack hygiene redefined what the
        tracker remembers;
      * the 5-min dedup — `dedup_bypass_severities` is {"critical"}, and
        recoveries are `info`, so a duplicate recovery was eaten and its paired
        fault stayed open forever.
    """
    calls = []

    def hook(event_type, message, severity, details):
        calls.append((event_type, severity))

    # notify_events deliberately EXCLUDES the event: Slack stays silent, the
    # system of record must not.
    cfg = WebhookConfig(urls=[], notify_events=frozenset({"kill_switch"}))
    n = WebhookNotifier(cfg, incident_hook=hook)
    assert await n.notify("paper_daemon_recovered", "back up", severity="info") is True
    assert calls == [("paper_daemon_recovered", "info")]

    # Same message twice inside dedup_ttl_s: the second is deduped for Slack,
    # but must STILL reach the bridge — this is the latent immortal-incident bug.
    calls.clear()
    n2 = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=hook)
    await n2.notify("paper_daemon_recovered", "identical", severity="info")
    await n2.notify("paper_daemon_recovered", "identical", severity="info")
    assert calls == [
        ("paper_daemon_recovered", "info"),
        ("paper_daemon_recovered", "info"),
    ], "a deduped-for-Slack recovery must still reach the incident bridge"


def test_alert_manager_invokes_incident_hook():
    calls = []

    def hook(level, title, message, metadata):
        calls.append((level, title))

    am = AlertManager(AlertConfig(), incident_hook=hook)
    am.alert(AlertLevel.CRITICAL, "Kill Switch Activated", "drawdown", {"domain": "crypto"})
    assert calls == [("critical", "Kill Switch Activated")]


def test_alert_manager_incident_hook_failure_never_breaks_alert():
    def hook(level, title, message, metadata):
        raise RuntimeError("ingress down")

    am = AlertManager(AlertConfig(), incident_hook=hook)
    # Returns the Alert, does not raise.
    assert am.alert(AlertLevel.CRITICAL, "t", "m", None) is not None


def test_build_ingress_returns_none_when_flag_unset(monkeypatch):
    monkeypatch.delenv("SIBYL_INCIDENTS_ENABLED", raising=False)
    from sibyl.monitoring.incident_hook import build_ingress

    assert build_ingress() is None


def test_build_ingress_returns_none_when_flag_false(monkeypatch):
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "0")
    from sibyl.monitoring.incident_hook import build_ingress

    assert build_ingress() is None


def test_get_ingress_none_when_flag_off(monkeypatch):
    monkeypatch.delenv("SIBYL_INCIDENTS_ENABLED", raising=False)
    from sibyl.monitoring import incident_hook as ih

    ih.reset_ingress()
    assert ih.get_ingress() is None


def test_get_ingress_none_when_pg_unreachable(monkeypatch):
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    from sibyl.monitoring import incident_hook as ih

    ih.reset_ingress()
    # Force the bounded probe to fail.
    monkeypatch.setattr(ih, "_pg_reachable", lambda: False)
    assert ih.get_ingress() is None


def test_get_ingress_singleton_cached(monkeypatch):
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    from sibyl.monitoring import incident_hook as ih

    ih.reset_ingress()
    monkeypatch.setattr(ih, "_pg_reachable", lambda: True)
    a = ih.get_ingress()
    b = ih.get_ingress()
    assert a is not None and a is b  # built once, cached


@pytest.mark.asyncio
async def test_from_env_auto_attaches_ingress(monkeypatch):
    from sibyl.monitoring import incident_hook as ih
    from sibyl.monitoring.webhooks import WebhookNotifier

    sentinel = object()
    monkeypatch.setattr(ih, "get_ingress", lambda: type("I", (), {"webhook_hook": sentinel})())
    n = WebhookNotifier.from_env()
    assert n._incident_hook is sentinel


def test_from_env_auto_attach_is_fail_soft(monkeypatch):
    """A broken incident ingress must never break notifier construction (I2)."""
    from sibyl.monitoring import incident_hook as ih
    from sibyl.monitoring.webhooks import WebhookNotifier

    def _raise():
        raise RuntimeError("ingress import/build broke")

    monkeypatch.setattr(ih, "get_ingress", _raise)
    n = WebhookNotifier.from_env()  # must not raise
    assert n._incident_hook is None


# ── Task 6: projector selection (SIBYL_INCIDENTS_GITHUB) ────────────────────


def test_select_projector_dryrun_when_flag_unset(monkeypatch):
    monkeypatch.delenv("SIBYL_INCIDENTS_GITHUB", raising=False)
    from sibyl.monitoring.incident_hook import _select_projector

    assert isinstance(_select_projector(store=object()), DryRunProjector)


def test_select_projector_github_when_flag_on_and_token_present(monkeypatch):
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    from sibyl.monitoring.incident_hook import _select_projector

    fake_client = object()
    with patch(
        "sibyl.monitoring.incident_github.GitHubClient.from_env",
        return_value=fake_client,
    ):
        projector = _select_projector(store=object())
    assert isinstance(projector, GitHubProjector)
    assert projector._client is fake_client


def test_select_projector_dryrun_when_flag_on_but_no_token(monkeypatch, caplog):
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    from sibyl.monitoring.incident_hook import _select_projector

    with (
        patch("sibyl.monitoring.incident_github.GitHubClient.from_env", return_value=None),
        caplog.at_level("WARNING"),
    ):
        projector = _select_projector(store=object())
    assert isinstance(projector, DryRunProjector)
    assert any("no GH token" in r.message for r in caplog.records)


def test_select_projector_dryrun_when_from_env_raises(monkeypatch, caplog):
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    from sibyl.monitoring.incident_hook import _select_projector

    def _raise():
        raise RuntimeError("gh token lookup broke")

    with (
        patch("sibyl.monitoring.incident_github.GitHubClient.from_env", side_effect=_raise),
        caplog.at_level("WARNING"),
    ):
        projector = _select_projector(store=object())  # must not raise
    assert isinstance(projector, DryRunProjector)


def test_build_ingress_selects_github_projector_end_to_end(monkeypatch):
    """Integration: flag+PG+token all satisfied -> the built ingress carries a
    GitHubProjector, not the default DryRunProjector."""
    monkeypatch.setenv("SIBYL_INCIDENTS_ENABLED", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    from sibyl.monitoring import incident_hook as ih

    ih.reset_ingress()
    fake_store = object()
    fake_client = object()
    with (
        patch.object(ih, "_pg_reachable", return_value=True),
        patch("sibyl.monitoring.incident_store.IncidentStore", return_value=fake_store),
        patch(
            "sibyl.monitoring.incident_github.GitHubClient.from_env",
            return_value=fake_client,
        ),
    ):
        ingress = ih.build_ingress()
    ih.reset_ingress()
    assert ingress is not None
    assert isinstance(ingress._projector, GitHubProjector)
    assert ingress._projector._client is fake_client
    assert ingress._store is fake_store


# ---------------------------------------------------------------------------
# P1c: SlackProjector wiring via CompositeProjector
# ---------------------------------------------------------------------------


def test_select_projector_github_only_unchanged_when_slack_unset(monkeypatch) -> None:
    """REGRESSION GUARD: today's live production config is GITHUB=1,
    SLACK unset. This must return a BARE GitHubProjector — never wrapped in
    a single-element CompositeProjector — so this change is a no-op for the
    currently-live, currently-recording-real-GitHub-issues system."""
    from sibyl.monitoring.incident_hook import _select_projector
    from sibyl.monitoring.incident_projector_github import GitHubProjector

    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GH_TOKEN", "gh-fake")
    monkeypatch.delenv("SIBYL_INCIDENTS_SLACK", raising=False)

    store = MagicMock()
    result = _select_projector(store)

    assert type(result) is GitHubProjector


def test_select_projector_slack_only(monkeypatch) -> None:
    from sibyl.monitoring.incident_hook import _select_projector
    from sibyl.monitoring.incident_slack import SlackProjector

    monkeypatch.delenv("SIBYL_INCIDENTS_GITHUB", raising=False)
    monkeypatch.setenv("SIBYL_INCIDENTS_SLACK", "1")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.setenv("SLACK_CHANNEL_INCIDENTS", "C123")

    store = MagicMock()
    result = _select_projector(store)

    assert type(result) is SlackProjector


def test_select_projector_both_github_and_slack_builds_composite(monkeypatch) -> None:
    from sibyl.monitoring.incident_hook import _select_projector
    from sibyl.monitoring.incident_projector_composite import CompositeProjector
    from sibyl.monitoring.incident_projector_github import GitHubProjector
    from sibyl.monitoring.incident_slack import SlackProjector

    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GH_TOKEN", "gh-fake")
    monkeypatch.setenv("SIBYL_INCIDENTS_SLACK", "1")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-fake")
    monkeypatch.setenv("SLACK_CHANNEL_INCIDENTS", "C123")

    store = MagicMock()
    result = _select_projector(store)

    assert isinstance(result, CompositeProjector)
    # GitHubProjector MUST be first (spec §5.0 — protects against a stale
    # "pending" Slack notice racing the GitHub adopt-by-marker step).
    assert type(result._projectors[0]) is GitHubProjector
    assert type(result._projectors[1]) is SlackProjector


def test_select_projector_neither_configured_falls_back_to_dryrun(monkeypatch) -> None:
    from sibyl.monitoring.incident_hook import _select_projector
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector

    monkeypatch.delenv("SIBYL_INCIDENTS_GITHUB", raising=False)
    monkeypatch.delenv("SIBYL_INCIDENTS_SLACK", raising=False)

    store = MagicMock()
    result = _select_projector(store)

    assert type(result) is DryRunProjector


def test_select_projector_slack_on_but_no_token_falls_back_gracefully(monkeypatch) -> None:
    """SIBYL_INCIDENTS_SLACK on but SLACK_BOT_TOKEN/SLACK_CHANNEL_INCIDENTS
    unset must degrade Slack to absent (not crash, not disable GitHub too)."""
    from sibyl.monitoring.incident_hook import _select_projector
    from sibyl.monitoring.incident_projector_github import GitHubProjector

    monkeypatch.setenv("SIBYL_INCIDENTS_GITHUB", "1")
    monkeypatch.setenv("SIBYL_INCIDENTS_GH_TOKEN", "gh-fake")
    monkeypatch.setenv("SIBYL_INCIDENTS_SLACK", "1")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_CHANNEL_INCIDENTS", raising=False)

    store = MagicMock()
    result = _select_projector(store)

    # Slack degraded to absent; GitHub (independently configured) is
    # unaffected — proves the two projector types fail independently.
    assert type(result) is GitHubProjector
