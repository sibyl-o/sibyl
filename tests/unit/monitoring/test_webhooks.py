"""Tests for webhook notification system."""

from __future__ import annotations

import json
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sibyl.monitoring.webhooks import (
    ALL_EVENT_TYPES,
    EVENT_CIRCUIT_BREAKER,
    EVENT_KILL_SWITCH,
    EVENT_MODEL_DEGRADATION,
    WebhookConfig,
    WebhookNotifier,
    _detect_format,
    _format_discord,
    _format_generic,
    _format_slack,
    format_payload,
)

# ============================================================
# Configuration
# ============================================================


class TestWebhookConfig:
    def test_defaults(self):
        cfg = WebhookConfig()
        assert cfg.urls == []
        assert cfg.enabled is True
        assert cfg.timeout_s == 5.0
        assert cfg.large_trade_threshold_cents == 500
        assert cfg.notify_events == ALL_EVENT_TYPES

    def test_custom(self):
        cfg = WebhookConfig(
            urls=["https://example.com/hook"],
            enabled=False,
            timeout_s=2.0,
            large_trade_threshold_cents=1000,
        )
        assert len(cfg.urls) == 1
        assert cfg.enabled is False


# ============================================================
# Format detection
# ============================================================


class TestDetectFormat:
    def test_slack(self):
        assert _detect_format("https://hooks.slack.com/services/T00/B00/xxx") == "slack"

    def test_discord(self):
        assert _detect_format("https://discord.com/api/webhooks/123/abc") == "discord"

    def test_discordapp(self):
        assert _detect_format("https://discordapp.com/api/webhooks/123/abc") == "discord"

    def test_generic(self):
        assert _detect_format("https://example.com/webhook") == "generic"


# ============================================================
# Payload formatting
# ============================================================


class TestFormatSlack:
    def test_has_text(self):
        payload = _format_slack("kill_switch", "test", {})
        assert "text" in payload
        assert "KILL_SWITCH" in payload["text"]

    def test_includes_message(self):
        payload = _format_slack("system", "hello world", {})
        assert "hello world" in payload["text"]

    def test_includes_details(self):
        payload = _format_slack("system", "msg", {"key": "val"})
        assert "key: val" in payload["text"]


class TestFormatDiscord:
    def test_has_embeds(self):
        payload = _format_discord("kill_switch", "test", {})
        assert "embeds" in payload
        assert len(payload["embeds"]) == 1

    def test_embed_title(self):
        payload = _format_discord("large_trade", "msg", {})
        assert "Large Trade" in payload["embeds"][0]["title"]

    def test_color(self):
        payload = _format_discord("kill_switch", "msg", {})
        assert payload["embeds"][0]["color"] == 0xFF0000

    def test_fields_from_details(self):
        payload = _format_discord("system", "msg", {"key": "val"})
        fields = payload["embeds"][0]["fields"]
        assert len(fields) == 1
        assert fields[0]["name"] == "key"


class TestFormatGeneric:
    def test_has_required_fields(self):
        payload = _format_generic("kill_switch", "msg", {"a": 1})
        assert payload["event_type"] == "kill_switch"
        assert payload["message"] == "msg"
        assert payload["details"] == {"a": 1}
        assert "timestamp" in payload
        assert payload["source"] == "sibyl"


class TestFormatPayload:
    def test_slack_url(self):
        payload = format_payload("https://hooks.slack.com/services/T/B/X", "system", "hi", {})
        assert "text" in payload

    def test_discord_url(self):
        payload = format_payload("https://discord.com/api/webhooks/123/abc", "system", "hi", {})
        assert "embeds" in payload

    def test_generic_url(self):
        payload = format_payload("https://example.com/hook", "system", "hi", {})
        assert "event_type" in payload


# ============================================================
# Factory
# ============================================================


class TestFromEnv:
    def test_no_env(self):
        with patch.dict(os.environ, {}, clear=True):
            n = WebhookNotifier.from_env()
            assert n.config.urls == []
            assert n.config.enabled is True

    def test_urls_from_env(self):
        with patch.dict(
            os.environ,
            {"SIBYL_WEBHOOK_URLS": "https://a.com,https://b.com"},
            clear=True,
        ):
            n = WebhookNotifier.from_env()
            assert len(n.config.urls) == 2

    # SLACK_WEBHOOK_URL is scrubbed by the root conftest autouse fixture, so these
    # re-set it via monkeypatch.setenv (the endorsed pattern that runs after the
    # scrub and wins) rather than patch.dict.
    def test_slack_webhook_url_fallback(self, monkeypatch):
        # The gmk split-brain: only SLACK_WEBHOOK_URL is set (no SIBYL_WEBHOOK_URLS),
        # so from_env() callers used to resolve to zero URLs and silently no-op.
        monkeypatch.delenv("SIBYL_WEBHOOK_URLS", raising=False)
        monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/x")
        n = WebhookNotifier.from_env()
        assert n.config.urls == ["https://hooks.slack.com/services/T/B/x"]

    def test_sibyl_urls_take_precedence_over_slack_fallback(self, monkeypatch):
        monkeypatch.setenv("SIBYL_WEBHOOK_URLS", "https://a.com")
        monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.com/services/T/B/x")
        n = WebhookNotifier.from_env()
        assert n.config.urls == ["https://a.com"]

    def test_blank_slack_webhook_url_is_ignored(self, monkeypatch):
        monkeypatch.delenv("SIBYL_WEBHOOK_URLS", raising=False)
        monkeypatch.setenv("SLACK_WEBHOOK_URL", "  ")
        n = WebhookNotifier.from_env()
        assert n.config.urls == []

    def test_disabled(self):
        with patch.dict(
            os.environ,
            {"SIBYL_WEBHOOK_ENABLED": "false"},
            clear=True,
        ):
            n = WebhookNotifier.from_env()
            assert n.config.enabled is False

    def test_timeout(self):
        with patch.dict(
            os.environ,
            {"SIBYL_WEBHOOK_TIMEOUT": "10"},
            clear=True,
        ):
            n = WebhookNotifier.from_env()
            assert n.config.timeout_s == 10.0

    def test_threshold(self):
        with patch.dict(
            os.environ,
            {"SIBYL_WEBHOOK_LARGE_TRADE_CENTS": "1000"},
            clear=True,
        ):
            n = WebhookNotifier.from_env()
            assert n.config.large_trade_threshold_cents == 1000


# ============================================================
# Notify
# ============================================================


class TestNotify:
    @pytest.fixture()
    def notifier(self):
        return WebhookNotifier(WebhookConfig(urls=["https://test.com/hook"]))

    @pytest.fixture()
    def disabled_notifier(self):
        return WebhookNotifier(WebhookConfig(enabled=False))

    @pytest.fixture()
    def empty_notifier(self):
        return WebhookNotifier(WebhookConfig(urls=[]))

    @pytest.mark.asyncio()
    async def test_disabled_returns_true(self, disabled_notifier):
        result = await disabled_notifier.notify("system", "test")
        assert result is True

    @pytest.mark.asyncio()
    async def test_no_urls_returns_true(self, empty_notifier):
        result = await empty_notifier.notify("system", "test")
        assert result is True

    @pytest.mark.asyncio()
    async def test_filtered_event(self):
        n = WebhookNotifier(
            WebhookConfig(
                urls=["https://test.com"],
                notify_events=frozenset({"kill_switch"}),
            )
        )
        result = await n.notify("system", "should be filtered")
        assert result is True

    @pytest.mark.asyncio()
    async def test_success(self, notifier):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = "ok"

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)

        mock_httpx = MagicMock()
        mock_httpx.AsyncClient = MagicMock(return_value=mock_client)
        mock_httpx.TimeoutException = TimeoutError

        with patch.dict("sys.modules", {"httpx": mock_httpx}):
            result = await notifier.notify("system", "test", {"key": "val"})
            assert result is True
            assert notifier._total_sent == 1

    @pytest.mark.asyncio()
    async def test_failure_persists(self, notifier, tmp_path):
        notifier.config.fallback_path = str(tmp_path / "failed.jsonl")

        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_resp.text = "error"

        mock_client = AsyncMock()
        mock_client.post = AsyncMock(return_value=mock_resp)
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)

        mock_httpx = MagicMock()
        mock_httpx.AsyncClient = MagicMock(return_value=mock_client)
        mock_httpx.TimeoutException = TimeoutError

        with patch.dict("sys.modules", {"httpx": mock_httpx}):
            result = await notifier.notify("system", "test")
            assert result is False
            assert notifier._total_failed == 1

        # Check fallback file was written
        fallback = tmp_path / "failed.jsonl"
        assert fallback.exists()
        entry = json.loads(fallback.read_text().strip())
        assert entry["event_type"] == "system"

    @pytest.mark.asyncio()
    async def test_httpx_not_installed(self, notifier, tmp_path):
        notifier.config.fallback_path = str(tmp_path / "failed.jsonl")
        with patch.dict("sys.modules", {"httpx": None}):
            # _send_one will fail because import httpx raises ImportError
            result = await notifier.notify("system", "test")
            assert result is False


# ============================================================
# Convenience methods
# ============================================================


class TestConvenienceMethods:
    @pytest.fixture()
    def notifier(self):
        n = WebhookNotifier(WebhookConfig(urls=["https://test.com/hook"]))
        n.notify = AsyncMock(return_value=True)
        return n

    @pytest.mark.asyncio()
    async def test_notify_kill_switch(self, notifier):
        await notifier.notify_kill_switch("drawdown", 9000)
        notifier.notify.assert_called_once()
        args = notifier.notify.call_args
        assert args[0][0] == EVENT_KILL_SWITCH
        assert "drawdown" in args[0][1]

    @pytest.mark.asyncio()
    async def test_notify_large_trade_above_threshold(self, notifier):
        notifier.config.large_trade_threshold_cents = 500
        await notifier.notify_large_trade("BTC-YES", "BUY", 60, 10)
        # 60 * 10 = 600 > 500, should notify
        notifier.notify.assert_called_once()

    @pytest.mark.asyncio()
    async def test_notify_large_trade_below_threshold(self, notifier):
        notifier.config.large_trade_threshold_cents = 500
        result = await notifier.notify_large_trade("BTC-YES", "BUY", 10, 2)
        # 10 * 2 = 20 < 500, should NOT notify
        notifier.notify.assert_not_called()
        assert result is True

    @pytest.mark.asyncio()
    async def test_notify_circuit_breaker(self, notifier):
        await notifier.notify_circuit_breaker("CVaRGate", "Exceeded limit")
        notifier.notify.assert_called_once()
        assert notifier.notify.call_args[0][0] == EVENT_CIRCUIT_BREAKER

    @pytest.mark.asyncio()
    async def test_notify_model_degradation(self, notifier):
        await notifier.notify_model_degradation("crypto_v16b", "auc", 0.75, 0.85)
        notifier.notify.assert_called_once()
        assert notifier.notify.call_args[0][0] == EVENT_MODEL_DEGRADATION


# ============================================================
# Sync wrapper
# ============================================================


class TestNotifySync:
    def test_sync_disabled(self):
        n = WebhookNotifier(WebhookConfig(enabled=False))
        assert n.notify_sync("system", "test") is True

    def test_sync_no_urls(self):
        n = WebhookNotifier(WebhookConfig(urls=[]))
        assert n.notify_sync("system", "test") is True


# ============================================================
# Stats
# ============================================================


class TestStats:
    def test_initial_stats(self):
        n = WebhookNotifier(WebhookConfig(urls=["https://a.com", "https://b.com"]))
        s = n.stats
        assert s["total_sent"] == 0
        assert s["total_failed"] == 0
        assert s["total_deduped"] == 0
        assert s["dedup_cache_size"] == 0
        assert s["urls_configured"] == 2


# ─────────────────────────────────────────────────────────────────────
# Tier-2 audit (2026-05-21): dedup layer. Suppresses duplicate alerts
# within dedup_ttl_s; CRITICAL severity bypasses so kill-switch trips
# always page through.
# ─────────────────────────────────────────────────────────────────────


class TestDedup:
    """Dedup behavior isolated from network sends via no-URL config."""

    def _notifier(self, **overrides):
        return WebhookNotifier(WebhookConfig(urls=[], **overrides))

    def test_dedup_key_stable_for_same_message_prefix(self):
        n = self._notifier()
        k1 = n._dedup_key("kill_switch", "critical", "halt: btc-1234 vol spike")
        k2 = n._dedup_key("kill_switch", "critical", "halt: btc-1234 vol spike")
        assert k1 == k2

    def test_dedup_key_differs_on_event_severity_or_message(self):
        n = self._notifier()
        base = n._dedup_key("kill_switch", "critical", "halt: btc-1234")
        assert base != n._dedup_key("position_limit", "critical", "halt: btc-1234")
        assert base != n._dedup_key("kill_switch", "warning", "halt: btc-1234")
        assert base != n._dedup_key("kill_switch", "critical", "halt: eth-9999")

    def test_long_message_truncated_to_200_for_hash(self):
        """Two messages with same 200-char prefix collide intentionally."""
        n = self._notifier()
        prefix = "x" * 200
        k1 = n._dedup_key("e", "warning", prefix + " AT 10:00:01")
        k2 = n._dedup_key("e", "warning", prefix + " AT 10:00:02")
        assert k1 == k2

    @pytest.mark.asyncio
    async def test_notify_suppresses_duplicate_within_ttl(self):
        n = self._notifier(dedup_ttl_s=300.0)
        await n.notify("kill_switch", "halt", severity="warning")
        await n.notify("kill_switch", "halt", severity="warning")
        await n.notify("kill_switch", "halt", severity="warning")
        assert n.stats["total_deduped"] == 2

    @pytest.mark.asyncio
    async def test_critical_severity_bypasses_dedup(self):
        n = self._notifier()
        await n.notify("kill_switch", "halt", severity="critical")
        await n.notify("kill_switch", "halt", severity="critical")
        await n.notify("kill_switch", "halt", severity="critical")
        assert n.stats["total_deduped"] == 0

    @pytest.mark.asyncio
    async def test_disabled_dedup_does_not_suppress(self):
        n = self._notifier(dedup_enabled=False)
        await n.notify("kill_switch", "halt", severity="warning")
        await n.notify("kill_switch", "halt", severity="warning")
        assert n.stats["total_deduped"] == 0

    @pytest.mark.asyncio
    async def test_ttl_expiry_allows_resend(self, monkeypatch):
        """After dedup_ttl_s elapses, the same alert can fire again."""
        import time

        n = self._notifier(dedup_ttl_s=300.0)

        fake_time = [0.0]
        monkeypatch.setattr(time, "monotonic", lambda: fake_time[0])

        await n.notify("kill_switch", "halt", severity="warning")
        fake_time[0] = 100.0
        await n.notify("kill_switch", "halt", severity="warning")
        assert n.stats["total_deduped"] == 1
        fake_time[0] = 500.0
        await n.notify("kill_switch", "halt", severity="warning")
        assert n.stats["total_deduped"] == 1  # third send not dedup'd

    # ─── γ-2: chat_action hook integration ──────────────────────────

    @pytest.mark.asyncio
    async def test_chat_action_hook_called_on_warning(self):
        """γ-2: warning severity fires the chat-action hook AFTER dedup check."""
        calls = []

        def hook(event_type, message, severity, details):
            calls.append({"event_type": event_type, "severity": severity})
            return 12345  # mock action_id

        n = WebhookNotifier(WebhookConfig(urls=[]), chat_action_hook=hook)
        await n.notify("model_degradation", "drift detected", severity="warning")
        assert len(calls) == 1
        assert calls[0]["event_type"] == "model_degradation"
        assert calls[0]["severity"] == "warning"
        assert n.stats["total_chat_actions"] == 1

    @pytest.mark.asyncio
    async def test_chat_action_hook_skipped_for_critical(self):
        """γ-2: critical bypasses chat_action by default (pages directly)."""
        calls = []

        def hook(event_type, message, severity, details):
            calls.append(severity)
            return 1

        n = WebhookNotifier(WebhookConfig(urls=[]), chat_action_hook=hook)
        await n.notify("kill_switch", "halt", severity="critical")
        assert calls == []
        assert n.stats["total_chat_actions"] == 0

    @pytest.mark.asyncio
    async def test_chat_action_hook_skipped_for_info(self):
        """γ-2: info severity is below the default chat-action threshold."""
        calls = []

        def hook(event_type, message, severity, details):
            calls.append(severity)
            return 1

        n = WebhookNotifier(WebhookConfig(urls=[]), chat_action_hook=hook)
        await n.notify("system", "fyi", severity="info")
        assert calls == []

    @pytest.mark.asyncio
    async def test_chat_action_hook_failure_does_not_break_notify(self):
        """γ-2: hook exceptions are swallowed; webhook path keeps running."""

        def hook(event_type, message, severity, details):
            raise RuntimeError("PG outage simulated")

        n = WebhookNotifier(WebhookConfig(urls=[]), chat_action_hook=hook)
        result = await n.notify("model_degradation", "drift", severity="warning")
        assert result is True
        assert n.stats["total_chat_actions"] == 0

    @pytest.mark.asyncio
    async def test_chat_action_dedup_also_suppresses_chat_action(self):
        """γ-2: a deduplicated alert MUST NOT open a duplicate chat_action."""
        calls = []

        def hook(event_type, message, severity, details):
            calls.append(severity)
            return 1

        n = WebhookNotifier(WebhookConfig(urls=[]), chat_action_hook=hook)
        await n.notify("model_degradation", "drift", severity="warning")
        await n.notify("model_degradation", "drift", severity="warning")
        await n.notify("model_degradation", "drift", severity="warning")
        assert len(calls) == 1
        assert n.stats["total_chat_actions"] == 1
        assert n.stats["total_deduped"] == 2

    @pytest.mark.asyncio
    async def test_chat_action_severities_override(self):
        """γ-2: operators can extend chat_action_severities to include critical."""
        calls = []

        def hook(event_type, message, severity, details):
            calls.append(severity)
            return 1

        cfg = WebhookConfig(
            urls=[],
            chat_action_severities=frozenset({"warning", "critical"}),
        )
        n = WebhookNotifier(cfg, chat_action_hook=hook)
        await n.notify("kill_switch", "halt", severity="critical")
        assert calls == ["critical"]

    @pytest.mark.asyncio
    async def test_lazy_prune_keeps_cache_bounded(self, monkeypatch):
        import time

        n = self._notifier(dedup_ttl_s=10.0)
        fake_time = [0.0]
        monkeypatch.setattr(time, "monotonic", lambda: fake_time[0])

        for i in range(50):
            await n.notify("kill_switch", f"halt-{i}", severity="warning")
        assert n.stats["dedup_cache_size"] == 50

        fake_time[0] = 100.0
        await n.notify("kill_switch", "halt-new", severity="warning")
        assert n.stats["dedup_cache_size"] == 1


# ============================================================
# Event-type registry honesty (2026-07-16)
# ============================================================


class TestEventTypeRegistry:
    """Unregistered event types must fail LOUDLY, not vanish as success.

    Seven live alert paths (paper_daemon_down/…recovered, memory_pressure,
    positions_reconcile_drift, ledger_drift, stan_convergence_failure,
    dispatch_draft_stale) passed types missing from ALL_EVENT_TYPES;
    ``notify()`` silently skipped them and returned True, so every one —
    including the paper-daemon CRITICAL pager — was dark while its caller
    stamped 'delivered'.
    """

    @pytest.mark.asyncio()
    async def test_unregistered_type_returns_false_and_warns(self, caplog):
        n = WebhookNotifier(WebhookConfig(urls=["https://test.com/hook"]))
        with patch.object(WebhookNotifier, "_send_one", new=AsyncMock(return_value=True)) as send:
            with caplog.at_level("WARNING"):
                ok = await n.notify("definitely_not_registered", "boom")
        assert ok is False
        send.assert_not_called()
        assert any("not a registered event type" in r.message for r in caplog.records)

    @pytest.mark.asyncio()
    async def test_formerly_dark_types_now_registered_and_delivered(self):
        from sibyl.monitoring import webhooks as wh

        for event_type in (
            wh.EVENT_PAPER_DAEMON_DOWN,
            wh.EVENT_PAPER_DAEMON_RECOVERED,
            wh.EVENT_POSITIONS_RECONCILE_DRIFT,
            wh.EVENT_LEDGER_DRIFT,
            wh.EVENT_STAN_CONVERGENCE_FAILURE,
            wh.EVENT_DISPATCH_DRAFT_STALE,
            wh.EVENT_MEMORY_PRESSURE,
        ):
            assert event_type in ALL_EVENT_TYPES
            n = WebhookNotifier(WebhookConfig(urls=["https://test.com/hook"]))
            with patch.object(
                WebhookNotifier, "_send_one", new=AsyncMock(return_value=True)
            ) as send:
                ok = await n.notify(event_type, "test message")
            assert ok is True, event_type
            send.assert_called_once()

    def test_paper_daemon_down_defaults_critical(self):
        from sibyl.monitoring.webhooks import severity_for

        assert severity_for("paper_daemon_down") == "critical"
        assert severity_for("ledger_drift") == "critical"
        assert severity_for("paper_daemon_recovered") == "info"

    @pytest.mark.asyncio()
    async def test_operator_optout_still_silent_success(self):
        """Registered-but-filtered types keep the opt-out semantics."""
        n = WebhookNotifier(
            WebhookConfig(
                urls=["https://test.com/hook"],
                notify_events=frozenset({EVENT_KILL_SWITCH}),
            )
        )
        with patch.object(WebhookNotifier, "_send_one", new=AsyncMock(return_value=True)) as send:
            ok = await n.notify("system", "filtered by operator")
        assert ok is True
        send.assert_not_called()


def test_sec_scout_registered_and_non_critical():
    """OPS 2026-07: SEC-scout findings got their own event type + non-critical
    default. The old bug reused ``risk_breach`` (DEFAULT_SEVERITY critical), so a
    filing notice paged the operator, bypassed webhook dedup, AND flooded the
    incident tracker as a CRITICAL risk_breach."""
    from sibyl.monitoring import webhooks as wh

    assert wh.EVENT_SEC_SCOUT in wh.ALL_EVENT_TYPES
    assert wh.severity_for(wh.EVENT_SEC_SCOUT) in ("warning", "info")
    assert wh.severity_for(wh.EVENT_SEC_SCOUT) != "critical"
