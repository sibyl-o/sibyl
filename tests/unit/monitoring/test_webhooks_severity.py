"""Tests for severity routing in webhooks (Phase C).

The severity → channel mapping uses ``SLACK_CHANNEL_PAGES``,
``SLACK_CHANNEL_OPS``, ``SLACK_CHANNEL_DIGEST`` env vars + a bot token. We
mock httpx so no network is touched.
"""

from __future__ import annotations

import sys
import types
from unittest.mock import patch

import pytest

from sibyl.monitoring.webhooks import (
    EVENT_KILL_SWITCH,
    EVENT_LARGE_TRADE,
    EVENT_SYSTEM,
    SEVERITY_CRITICAL,
    SEVERITY_INFO,
    SEVERITY_WARNING,
    WebhookConfig,
    WebhookNotifier,
    channel_for_severity,
    severity_for,
)


def _make_mock_httpx(captured: list[dict]):
    """Return a fake httpx module that captures POST requests."""

    class FakeResp:
        def __init__(self, *, status_code=200, body=None):
            self.status_code = status_code
            self._body = body or {"ok": True}
            self.text = "ok"

        def json(self):
            return self._body

    class FakeClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def post(self, url, json=None, headers=None):
            captured.append({"url": url, "json": json, "headers": headers})
            return FakeResp()

    fake = types.SimpleNamespace(
        AsyncClient=FakeClient,
        TimeoutException=TimeoutError,
    )
    return fake


# ---------------------------------------------------------------------------
# Default severity mapping
# ---------------------------------------------------------------------------


class TestDefaultSeverity:
    def test_kill_switch_is_critical(self):
        assert severity_for(EVENT_KILL_SWITCH) == SEVERITY_CRITICAL

    def test_circuit_breaker_is_critical(self):
        from sibyl.monitoring.webhooks import EVENT_CIRCUIT_BREAKER

        assert severity_for(EVENT_CIRCUIT_BREAKER) == SEVERITY_CRITICAL

    def test_risk_breach_and_drawdown_critical(self):
        from sibyl.monitoring.webhooks import EVENT_DRAWDOWN, EVENT_RISK_BREACH

        assert severity_for(EVENT_DRAWDOWN) == SEVERITY_CRITICAL
        assert severity_for(EVENT_RISK_BREACH) == SEVERITY_CRITICAL

    def test_model_degradation_warning(self):
        from sibyl.monitoring.webhooks import EVENT_MODEL_DEGRADATION

        assert severity_for(EVENT_MODEL_DEGRADATION) == SEVERITY_WARNING

    def test_large_trade_warning(self):
        assert severity_for(EVENT_LARGE_TRADE) == SEVERITY_WARNING

    def test_system_info(self):
        assert severity_for(EVENT_SYSTEM) == SEVERITY_INFO

    def test_unknown_event_defaults_warning(self):
        assert severity_for("brand_new_event") == SEVERITY_WARNING


# ---------------------------------------------------------------------------
# Channel resolution
# ---------------------------------------------------------------------------


class TestChannelForSeverity:
    def test_critical_routes_to_pages(self, monkeypatch):
        monkeypatch.setenv("SLACK_CHANNEL_PAGES", "C_PAGES")
        monkeypatch.setenv("SLACK_CHANNEL_OPS", "C_OPS")
        monkeypatch.setenv("SLACK_CHANNEL_DIGEST", "C_DIGEST")
        assert channel_for_severity(SEVERITY_CRITICAL) == "C_PAGES"

    def test_warning_routes_to_ops(self, monkeypatch):
        monkeypatch.setenv("SLACK_CHANNEL_OPS", "C_OPS")
        assert channel_for_severity(SEVERITY_WARNING) == "C_OPS"

    def test_info_routes_to_digest(self, monkeypatch):
        monkeypatch.setenv("SLACK_CHANNEL_DIGEST", "C_DIGEST")
        assert channel_for_severity(SEVERITY_INFO) == "C_DIGEST"

    def test_unset_returns_none(self, monkeypatch):
        for v in ("SLACK_CHANNEL_PAGES", "SLACK_CHANNEL_OPS", "SLACK_CHANNEL_DIGEST"):
            monkeypatch.delenv(v, raising=False)
        assert channel_for_severity(SEVERITY_CRITICAL) is None
        assert channel_for_severity(SEVERITY_WARNING) is None
        assert channel_for_severity(SEVERITY_INFO) is None


# ---------------------------------------------------------------------------
# notify() routing behavior
# ---------------------------------------------------------------------------


class TestNotifyRouting:
    @pytest.mark.asyncio()
    async def test_critical_routes_to_pages_and_mentions_operator(self, monkeypatch):
        monkeypatch.setenv("SLACK_CHANNEL_PAGES", "C_PAGES")
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-stub")
        monkeypatch.setenv("OPERATOR_USER_ID", "U_OPERATOR")

        captured: list[dict] = []
        with patch.dict(sys.modules, {"httpx": _make_mock_httpx(captured)}):
            n = WebhookNotifier(WebhookConfig(urls=[]))
            ok = await n.notify(EVENT_KILL_SWITCH, "drawdown -8%")
            assert ok is True

        assert len(captured) == 1
        post = captured[0]
        assert post["url"] == "https://slack.com/api/chat.postMessage"
        assert post["json"]["channel"] == "C_PAGES"
        assert "<@U_OPERATOR>" in post["json"]["text"]
        # Authorization header sent
        assert post["headers"]["Authorization"].startswith("Bearer ")

    @pytest.mark.asyncio()
    async def test_warning_routes_to_ops_no_mention(self, monkeypatch):
        monkeypatch.setenv("SLACK_CHANNEL_OPS", "C_OPS")
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-stub")
        monkeypatch.setenv("OPERATOR_USER_ID", "U_OPERATOR")

        captured: list[dict] = []
        with patch.dict(sys.modules, {"httpx": _make_mock_httpx(captured)}):
            n = WebhookNotifier(WebhookConfig(urls=[]))
            await n.notify(EVENT_LARGE_TRADE, "BUY 10x AAPL @170")

        assert len(captured) == 1
        post = captured[0]
        assert post["json"]["channel"] == "C_OPS"
        assert "<@" not in post["json"]["text"]

    @pytest.mark.asyncio()
    async def test_info_routes_to_digest_no_mention(self, monkeypatch):
        monkeypatch.setenv("SLACK_CHANNEL_DIGEST", "C_DIGEST")
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-stub")
        monkeypatch.setenv("OPERATOR_USER_ID", "U_OPERATOR")

        captured: list[dict] = []
        with patch.dict(sys.modules, {"httpx": _make_mock_httpx(captured)}):
            n = WebhookNotifier(WebhookConfig(urls=[]))
            await n.notify(EVENT_SYSTEM, "service started")

        assert len(captured) == 1
        post = captured[0]
        assert post["json"]["channel"] == "C_DIGEST"
        assert "<@" not in post["json"]["text"]

    @pytest.mark.asyncio()
    async def test_a_REJECTED_channel_send_with_no_backup_url_reports_FAILURE(
        self, monkeypatch, tmp_path
    ):
        """Slack accepted the request and refused the message — that is a failure.

        `_send_to_channel` returns False for it (Slack answers 200 with
        ``ok: false``), the send is persisted to the fallback file and
        ``_total_failed`` is incremented — and then, with no backup URL to fall
        through to, control reached the legacy "no URLs configured" tail and
        returned True anyway. Every caller that counts this return value was told
        an alert landed that Slack had explicitly rejected.
        """
        monkeypatch.setenv("SLACK_CHANNEL_PAGES", "C_PAGES")
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-stub")

        class FakeResp:
            status_code = 200
            text = "ok"

            def json(self):
                return {"ok": False, "error": "channel_not_found"}

        class FakeClient:
            def __init__(self, timeout=None):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def post(self, url, json=None, headers=None):
                return FakeResp()

        fake = types.SimpleNamespace(AsyncClient=FakeClient, TimeoutException=TimeoutError)
        with patch.dict(sys.modules, {"httpx": fake}):
            n = WebhookNotifier(
                WebhookConfig(urls=[], fallback_path=str(tmp_path / "failed.jsonl"))
            )
            ok = await n.notify(EVENT_KILL_SWITCH, "drawdown -8%")

        assert ok is False, "a rejected Slack message was reported as delivered"
        assert n.stats["total_failed"] == 1

    @pytest.mark.asyncio()
    async def test_a_REJECTED_channel_send_still_falls_through_to_a_backup_url(
        self, monkeypatch, tmp_path
    ):
        """The over-correction guard: a backup URL that WORKS is still a success.

        The channel path deliberately falls through to the webhook URLs "as a
        backup if any are configured", so the rejection above must not redden a
        send that a configured backup completed.
        """
        monkeypatch.setenv("SLACK_CHANNEL_PAGES", "C_PAGES")
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-stub")

        class FakeResp:
            def __init__(self, url):
                self.status_code = 200
                self.text = "ok"
                self._url = url

            def json(self):
                if "slack.com" in self._url:
                    return {"ok": False, "error": "channel_not_found"}
                return {"ok": True}

        class FakeClient:
            def __init__(self, timeout=None):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def post(self, url, json=None, headers=None):
                return FakeResp(url)

        fake = types.SimpleNamespace(AsyncClient=FakeClient, TimeoutException=TimeoutError)
        with patch.dict(sys.modules, {"httpx": fake}):
            n = WebhookNotifier(
                WebhookConfig(
                    urls=["https://example.invalid/hook"],
                    fallback_path=str(tmp_path / "failed.jsonl"),
                )
            )
            ok = await n.notify(EVENT_KILL_SWITCH, "drawdown -8%")

        assert ok is True

    @pytest.mark.asyncio()
    async def test_missing_channel_falls_back_to_url_behavior(self, monkeypatch):
        """No SLACK_CHANNEL_* env → existing single-URL path is used."""
        for v in ("SLACK_CHANNEL_PAGES", "SLACK_CHANNEL_OPS", "SLACK_CHANNEL_DIGEST"):
            monkeypatch.delenv(v, raising=False)

        # Mock httpx so the URL POST succeeds.
        captured: list[dict] = []

        class FakeResp:
            status_code = 200
            text = "ok"

        class FakeClient:
            def __init__(self, timeout=None):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def post(self, url, json=None, **kwargs):
                captured.append({"url": url, "json": json})
                return FakeResp()

        fake = types.SimpleNamespace(AsyncClient=FakeClient, TimeoutException=TimeoutError)
        with patch.dict(sys.modules, {"httpx": fake}):
            n = WebhookNotifier(WebhookConfig(urls=["https://example.com/hook"]))
            ok = await n.notify(EVENT_KILL_SWITCH, "test")
            assert ok is True

        # Hit the legacy URL, not chat.postMessage.
        assert any("example.com/hook" in p["url"] for p in captured)
        assert not any("chat.postMessage" in p["url"] for p in captured)

    @pytest.mark.asyncio()
    async def test_existing_callers_without_severity_kwarg(self, monkeypatch):
        """Backwards compat: old callers don't pass severity= and still work."""
        # No channel env vars -> fallback to URL path.
        for v in ("SLACK_CHANNEL_PAGES", "SLACK_CHANNEL_OPS", "SLACK_CHANNEL_DIGEST"):
            monkeypatch.delenv(v, raising=False)

        captured: list[dict] = []

        class FakeResp:
            status_code = 200
            text = "ok"

        class FakeClient:
            def __init__(self, timeout=None):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return None

            async def post(self, url, json=None, **kwargs):
                captured.append(url)
                return FakeResp()

        fake = types.SimpleNamespace(AsyncClient=FakeClient, TimeoutException=TimeoutError)
        with patch.dict(sys.modules, {"httpx": fake}):
            n = WebhookNotifier(WebhookConfig(urls=["https://example.com/hook"]))
            # Old call style — only 3 positional args, no severity kwarg.
            ok = await n.notify("system", "back-compat test", {"k": "v"})
            assert ok is True

    @pytest.mark.asyncio()
    async def test_explicit_severity_override_wins(self, monkeypatch):
        """Caller-passed severity wins over the default mapping."""
        monkeypatch.setenv("SLACK_CHANNEL_PAGES", "C_PAGES")
        monkeypatch.setenv("SLACK_CHANNEL_OPS", "C_OPS")
        monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-stub")

        captured: list[dict] = []
        with patch.dict(sys.modules, {"httpx": _make_mock_httpx(captured)}):
            n = WebhookNotifier(WebhookConfig(urls=[]))
            # ``system`` is INFO by default; we force it to CRITICAL.
            await n.notify(EVENT_SYSTEM, "elevated alert", severity=SEVERITY_CRITICAL)

        assert len(captured) == 1
        assert captured[0]["json"]["channel"] == "C_PAGES"


class TestDarkAlertPathsClosed:
    """Deferred-graduations sweep (2026-07-30): four alert paths were
    silently un-pageable. These pin the fixes so they can't regress."""

    def test_festina_event_types_are_registered(self):
        """UNREGISTERED = undeliverable: notify() rejects unknown types and
        returns False, so `sibyl festina dormancy-check` alerted into the void
        — the exact 3-week silent-dormancy class the check exists to catch."""
        from sibyl.monitoring.webhooks import (
            ALL_EVENT_TYPES,
            EVENT_FESTINA_DORMANT,
            EVENT_FESTINA_EXECUTION_GAP,
        )

        assert EVENT_FESTINA_DORMANT in ALL_EVENT_TYPES
        assert EVENT_FESTINA_EXECUTION_GAP in ALL_EVENT_TYPES

    def test_festina_dormant_defaults_to_critical(self):
        """A dormant Festina book = the production strategy placing NOTHING,
        the same class as paper_daemon_down (critical). The narrower
        execution-gap stays warning."""
        from sibyl.monitoring.webhooks import (
            EVENT_FESTINA_DORMANT,
            EVENT_FESTINA_EXECUTION_GAP,
        )

        assert severity_for(EVENT_FESTINA_DORMANT) == SEVERITY_CRITICAL
        assert severity_for(EVENT_FESTINA_EXECUTION_GAP) == SEVERITY_WARNING

    def test_every_emitted_event_type_is_registered(self):
        """Generalized guard: any notify_sync/notify call site passing a bare
        string literal must use a registered type. Catches the NEXT festina
        (an emitter shipped without its registry entry) at test time instead
        of in production silence."""
        import re
        from pathlib import Path

        from sibyl.monitoring.webhooks import ALL_EVENT_TYPES

        root = Path(__file__).resolve().parents[3]
        pat = re.compile(r"""notify_sync\(\s*["']([a-z_]+)["']""")
        offenders: list[str] = []
        for sub in ("src/sibyl", "scripts"):
            for f in (root / sub).rglob("*.py"):
                for m in pat.finditer(f.read_text(encoding="utf-8", errors="ignore")):
                    if m.group(1) not in ALL_EVENT_TYPES:
                        offenders.append(f"{f.relative_to(root)}: {m.group(1)}")
        assert not offenders, (
            "notify_sync called with unregistered event type(s) — notify() "
            "returns False and the alert is SILENTLY undeliverable. Register "
            f"them in ALL_EVENT_TYPES + DEFAULT_SEVERITY: {offenders}"
        )
