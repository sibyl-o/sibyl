"""The incident hook fires on actionable severity in BOTH stacks, fail-soft."""

from __future__ import annotations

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
async def test_webhook_incident_hook_failure_never_breaks_notify():
    def hook(event_type, message, severity, details):
        raise RuntimeError("ingress down")

    n = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=hook)
    assert await n.notify("ledger_drift", "drift", severity="critical") is True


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
async def test_webhook_does_not_invoke_incident_hook_on_plain_info():
    """The bypass is scoped to RECOVERY events ONLY — an ordinary info alert
    stays notice-only and must never enter the incident source-of-truth.
    """
    calls = []

    def hook(event_type, message, severity, details):
        calls.append((event_type, severity))

    n = WebhookNotifier(WebhookConfig(urls=[]), incident_hook=hook)
    # Assert the return value too: this is a NEGATIVE assertion, so on its own an
    # empty `calls` could equally mean "notify early-returned before the bridge".
    # `is True` plus the positive test above (identical config, hook DOES fire)
    # pins that the bridge was reached and deliberately declined.
    assert await n.notify("large_trade", "filled", severity="info") is True
    assert calls == []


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
