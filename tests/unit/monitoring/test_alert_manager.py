"""Tests for alert manager — dispatch, cooldown, webhooks."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from sibyl.monitoring.alert_manager import (
    Alert,
    AlertConfig,
    AlertLevel,
    AlertManager,
    _default_log_dir,
)

# ============================================================
# Initialization
# ============================================================


class TestInit:
    def test_default_config(self):
        mgr = AlertManager()
        assert mgr.config.enabled is True
        assert mgr.config.webhook_url is None
        assert mgr.config.alert_cooldown_seconds == 300

    def test_disabled_no_alerts(self):
        mgr = AlertManager(AlertConfig(enabled=False))
        result = mgr.alert(AlertLevel.INFO, "Test", "hello")
        assert result is None


# ============================================================
# Alert dispatch
# ============================================================


class TestDispatch:
    def test_info(self):
        mgr = AlertManager()
        result = mgr.alert(AlertLevel.INFO, "Test", "hello")
        assert result is not None
        assert result.level == AlertLevel.INFO
        assert result.title == "Test"

    def test_warning(self):
        mgr = AlertManager()
        result = mgr.alert(AlertLevel.WARNING, "Warn", "something")
        assert result is not None
        assert result.level == AlertLevel.WARNING

    def test_critical(self):
        mgr = AlertManager()
        result = mgr.alert(AlertLevel.CRITICAL, "Crit", "bad")
        assert result is not None
        assert result.level == AlertLevel.CRITICAL

    def test_returns_alert(self):
        mgr = AlertManager()
        result = mgr.alert(AlertLevel.INFO, "Test", "msg", {"key": "val"})
        assert isinstance(result, Alert)
        assert result.metadata == {"key": "val"}


# ============================================================
# Cooldown
# ============================================================


class TestCooldown:
    def test_suppresses_duplicate(self):
        mgr = AlertManager(AlertConfig(alert_cooldown_seconds=300))
        first = mgr.alert(AlertLevel.INFO, "Same Title", "first")
        second = mgr.alert(AlertLevel.INFO, "Same Title", "second")
        assert first is not None
        assert second is None  # Suppressed by cooldown

    def test_different_titles_ok(self):
        mgr = AlertManager(AlertConfig(alert_cooldown_seconds=300))
        a = mgr.alert(AlertLevel.INFO, "Title A", "a")
        b = mgr.alert(AlertLevel.INFO, "Title B", "b")
        assert a is not None
        assert b is not None

    def test_expires_allows_resend(self):
        mgr = AlertManager(AlertConfig(alert_cooldown_seconds=300))
        mgr.alert(AlertLevel.INFO, "Test", "first")
        # Manipulate last alert time to simulate cooldown expiry
        mgr._last_alert_time["Test"] = datetime.now(UTC) - timedelta(seconds=301)
        result = mgr.alert(AlertLevel.INFO, "Test", "after cooldown")
        assert result is not None

    def test_critical_bypasses_cooldown(self):
        """CRITICAL alerts should never be suppressed by cooldown."""
        mgr = AlertManager(AlertConfig(alert_cooldown_seconds=300))
        first = mgr.alert(AlertLevel.CRITICAL, "Kill Switch Activated", "first")
        second = mgr.alert(AlertLevel.CRITICAL, "Kill Switch Activated", "second")
        assert first is not None
        assert second is not None
        assert mgr._suppressed_alerts == 0

    def test_critical_bypasses_but_info_still_suppressed(self):
        """Verify non-CRITICAL alerts are still suppressed normally."""
        mgr = AlertManager(AlertConfig(alert_cooldown_seconds=300))
        mgr.alert(AlertLevel.INFO, "Same Title", "first")
        # INFO should be suppressed
        info_result = mgr.alert(AlertLevel.INFO, "Same Title", "second")
        assert info_result is None
        # CRITICAL with same title should still go through
        crit_result = mgr.alert(AlertLevel.CRITICAL, "Same Title", "critical one")
        assert crit_result is not None

    def test_warning_still_suppressed_by_cooldown(self):
        """WARNING alerts respect cooldown like INFO."""
        mgr = AlertManager(AlertConfig(alert_cooldown_seconds=300))
        first = mgr.alert(AlertLevel.WARNING, "Drawdown Warning", "first")
        second = mgr.alert(AlertLevel.WARNING, "Drawdown Warning", "second")
        assert first is not None
        assert second is None


# ============================================================
# Convenience methods
# ============================================================


class TestConvenience:
    def test_fill(self):
        mgr = AlertManager()
        result = mgr.alert_fill("KXNFL-KC", "yes", 62, 10, pnl_cents=80)
        assert result is not None
        assert "62¢" in result.message

    def test_risk_breach(self):
        mgr = AlertManager()
        result = mgr.alert_risk_breach("position_limits", "Too many contracts", "KXNFL-KC")
        assert result is not None
        assert result.level == AlertLevel.WARNING

    def test_kill_switch(self):
        mgr = AlertManager()
        result = mgr.alert_kill_switch("daily_loss", 88_000)
        assert result is not None
        assert result.level == AlertLevel.CRITICAL

    def test_drawdown_warning(self):
        mgr = AlertManager()
        result = mgr.alert_drawdown_warning(0.15, 85_000)
        assert result is not None
        assert "15.0%" in result.message


# ============================================================
# Webhook
# ============================================================


class TestWebhook:
    def test_no_url_no_call(self):
        """No webhook URL → no HTTP call."""
        mgr = AlertManager(AlertConfig(webhook_url=None))
        with patch("sibyl.monitoring.alert_manager.httpx", create=True) as mock_httpx:
            mgr.alert(AlertLevel.ERROR, "Test", "hello")
            mock_httpx.Client.assert_not_called()

    def test_url_set_posts_error(self):
        """With webhook URL, ERROR should POST the alert."""
        mgr = AlertManager(AlertConfig(webhook_url="https://hooks.example.com/test"))
        with patch("httpx.Client") as MockClient:
            mock_instance = MagicMock()
            MockClient.return_value.__enter__ = MagicMock(return_value=mock_instance)
            MockClient.return_value.__exit__ = MagicMock(return_value=False)
            mgr.alert(AlertLevel.ERROR, "Test", "hello")
            mock_instance.post.assert_called_once()

    def test_url_set_posts_critical(self):
        """With webhook URL, CRITICAL should POST the alert."""
        mgr = AlertManager(
            AlertConfig(
                webhook_url="https://hooks.example.com/test",
                log_dir="/tmp/sibyl-test-alerts",
            )
        )
        with patch("httpx.Client") as MockClient:
            mock_instance = MagicMock()
            MockClient.return_value.__enter__ = MagicMock(return_value=mock_instance)
            MockClient.return_value.__exit__ = MagicMock(return_value=False)
            with patch.object(mgr, "_write_critical_alert"):
                mgr.alert(AlertLevel.CRITICAL, "Test Crit", "hello")
            mock_instance.post.assert_called_once()

    def test_info_no_webhook(self):
        """INFO alerts should NOT send webhooks (saves semaphore capacity)."""
        mgr = AlertManager(AlertConfig(webhook_url="https://hooks.example.com/test"))
        with patch.object(mgr, "_send_webhook") as mock_send:
            mgr.alert(AlertLevel.INFO, "Test", "hello")
            mock_send.assert_not_called()

    def test_warning_no_webhook(self):
        """WARNING alerts should NOT send webhooks (saves semaphore capacity)."""
        mgr = AlertManager(AlertConfig(webhook_url="https://hooks.example.com/test"))
        with patch.object(mgr, "_send_webhook") as mock_send:
            mgr.alert(AlertLevel.WARNING, "Warn", "something")
            mock_send.assert_not_called()

    def test_error_swallowed(self):
        """Webhook errors should not propagate to caller."""
        mgr = AlertManager(AlertConfig(webhook_url="https://hooks.example.com/test"))
        with patch("httpx.Client", side_effect=Exception("network error")):
            # Should not raise — ERROR sends webhook but failure is handled
            result = mgr.alert(AlertLevel.ERROR, "Test", "hello")
            assert result is not None


# ============================================================
# Summary
# ============================================================


# ============================================================
# Failed alert JSONL fallback (Fix 2)
# ============================================================


class TestFailedAlertFallback:
    def test_failed_webhook_writes_jsonl(self, tmp_path):
        """After 3 failed webhook attempts, alert should be persisted to JSONL."""
        mgr = AlertManager(
            AlertConfig(
                webhook_url="https://hooks.example.com/test",
                log_dir=str(tmp_path),
            )
        )
        with patch("httpx.Client", side_effect=Exception("network error")):
            mgr.alert(AlertLevel.ERROR, "Test Fail", "should land in jsonl")

        jsonl_path = tmp_path / "failed_alerts.jsonl"
        assert jsonl_path.exists()
        lines = jsonl_path.read_text().strip().splitlines()
        assert len(lines) == 1
        payload = json.loads(lines[0])
        assert payload["title"] == "Test Fail"
        assert payload["level"] == "error"
        assert payload["message"] == "should land in jsonl"

    def test_multiple_failures_append(self, tmp_path):
        """Multiple failed webhooks append separate lines to JSONL."""
        mgr = AlertManager(
            AlertConfig(
                webhook_url="https://hooks.example.com/test",
                log_dir=str(tmp_path),
                alert_cooldown_seconds=0,
            )
        )
        with patch("httpx.Client", side_effect=Exception("fail")):
            mgr.alert(AlertLevel.ERROR, "Fail A", "first")
            mgr.alert(AlertLevel.ERROR, "Fail B", "second")

        jsonl_path = tmp_path / "failed_alerts.jsonl"
        lines = jsonl_path.read_text().strip().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[0])["title"] == "Fail A"
        assert json.loads(lines[1])["title"] == "Fail B"

    def test_failed_alert_counter(self, tmp_path):
        """Failed alerts should increment the _failed_alerts counter."""
        mgr = AlertManager(
            AlertConfig(
                webhook_url="https://hooks.example.com/test",
                log_dir=str(tmp_path),
            )
        )
        with patch("httpx.Client", side_effect=Exception("fail")):
            mgr.alert(AlertLevel.ERROR, "Counter Test", "bump")
        assert mgr._failed_alerts == 1

    def test_jsonl_includes_metadata(self, tmp_path):
        """Alert metadata should be preserved in the JSONL fallback."""
        mgr = AlertManager(
            AlertConfig(
                webhook_url="https://hooks.example.com/test",
                log_dir=str(tmp_path),
            )
        )
        with patch("httpx.Client", side_effect=Exception("fail")):
            mgr.alert(
                AlertLevel.CRITICAL,
                "Meta Test",
                "msg",
                {"reason": "daily_loss", "equity_cents": 88000},
            )

        jsonl_path = tmp_path / "failed_alerts.jsonl"
        payload = json.loads(jsonl_path.read_text().strip())
        assert payload["metadata"]["reason"] == "daily_loss"
        assert payload["metadata"]["equity_cents"] == 88000


# ============================================================
# Semaphore capacity and timeout (Fix 3)
# ============================================================


class TestWebhookSemaphore:
    def test_semaphore_capacity_is_three(self):
        """Webhook semaphore should allow 3 concurrent sends."""
        mgr = AlertManager()
        # BoundedSemaphore(3) allows 3 successful acquires
        assert mgr._webhook_semaphore.acquire(timeout=0)
        assert mgr._webhook_semaphore.acquire(timeout=0)
        assert mgr._webhook_semaphore.acquire(timeout=0)
        # 4th should fail immediately with timeout=0
        assert not mgr._webhook_semaphore.acquire(timeout=0)
        # Release all
        mgr._webhook_semaphore.release()
        mgr._webhook_semaphore.release()
        mgr._webhook_semaphore.release()

    def test_semaphore_timeout_writes_fallback(self, tmp_path):
        """When semaphore times out, alert should go to JSONL fallback."""
        mgr = AlertManager(
            AlertConfig(
                webhook_url="https://hooks.example.com/test",
                log_dir=str(tmp_path),
            )
        )
        # Exhaust the semaphore (capacity 3)
        mgr._webhook_semaphore.acquire(timeout=0)
        mgr._webhook_semaphore.acquire(timeout=0)
        mgr._webhook_semaphore.acquire(timeout=0)

        # Mock httpx so import works, but the actual send should never be
        # reached because the semaphore acquire should time out.
        # Patch acquire to immediately return False to simulate timeout.
        original_acquire = mgr._webhook_semaphore.acquire

        def mock_acquire(timeout=None):
            return False  # Simulate timeout

        mgr._webhook_semaphore.acquire = mock_acquire  # type: ignore[assignment]

        try:
            mgr.alert(AlertLevel.ERROR, "Timeout Test", "sem full")
        finally:
            mgr._webhook_semaphore.acquire = original_acquire  # type: ignore[assignment]
            mgr._webhook_semaphore.release()
            mgr._webhook_semaphore.release()
            mgr._webhook_semaphore.release()

        jsonl_path = tmp_path / "failed_alerts.jsonl"
        assert jsonl_path.exists()
        payload = json.loads(jsonl_path.read_text().strip())
        assert payload["title"] == "Timeout Test"
        assert mgr._failed_alerts == 1


# ============================================================
# Escalation tiers
# ============================================================


class TestEscalationTiers:
    """Verify the 4-tier alert escalation routing."""

    def test_info_log_only(self):
        """INFO alerts should only log, no webhook, no file, no counter."""
        mgr = AlertManager(AlertConfig(webhook_url="https://hooks.example.com/test"))
        with patch.object(mgr, "_send_webhook") as mock_wh:
            with patch.object(mgr, "_write_critical_alert") as mock_crit:
                result = mgr.alert(AlertLevel.INFO, "Info Test", "just info")
        assert result is not None
        mock_wh.assert_not_called()
        mock_crit.assert_not_called()
        assert mgr._warning_counter == 0

    def test_warning_increments_counter(self):
        """WARNING alerts should increment the warning counter."""
        mgr = AlertManager(AlertConfig(alert_cooldown_seconds=0))
        mgr.alert(AlertLevel.WARNING, "Warn1", "a")
        mgr.alert(AlertLevel.WARNING, "Warn2", "b")
        mgr.alert(AlertLevel.WARNING, "Warn3", "c")
        assert mgr._warning_counter == 3

    def test_warning_no_webhook(self):
        """WARNING alerts should NOT attempt webhook."""
        mgr = AlertManager(AlertConfig(webhook_url="https://hooks.example.com/test"))
        with patch.object(mgr, "_send_webhook") as mock_wh:
            mgr.alert(AlertLevel.WARNING, "Warn", "msg")
        mock_wh.assert_not_called()

    def test_error_sends_webhook(self):
        """ERROR alerts should send webhook."""
        mgr = AlertManager(AlertConfig(webhook_url="https://hooks.example.com/test"))
        with patch.object(mgr, "_send_webhook") as mock_wh:
            mgr.alert(AlertLevel.ERROR, "Err", "msg")
        mock_wh.assert_called_once()

    def test_error_no_critical_file(self):
        """ERROR alerts should NOT write to critical_alerts.jsonl."""
        mgr = AlertManager(AlertConfig(webhook_url="https://hooks.example.com/test"))
        with patch.object(mgr, "_send_webhook"):
            with patch.object(mgr, "_write_critical_alert") as mock_crit:
                mgr.alert(AlertLevel.ERROR, "Err", "msg")
        mock_crit.assert_not_called()

    def test_critical_sends_webhook_and_writes_file(self):
        """CRITICAL alerts should send webhook AND write to critical_alerts.jsonl."""
        mgr = AlertManager(AlertConfig(webhook_url="https://hooks.example.com/test"))
        with patch.object(mgr, "_send_webhook") as mock_wh:
            with patch.object(mgr, "_write_critical_alert") as mock_crit:
                mgr.alert(AlertLevel.CRITICAL, "Kill Switch", "tripped")
        mock_wh.assert_called_once()
        mock_crit.assert_called_once()

    def test_critical_writes_jsonl(self, tmp_path):
        """CRITICAL alerts should persist to critical_alerts.jsonl on disk."""
        mgr = AlertManager(AlertConfig(log_dir=str(tmp_path)))
        mgr.alert(AlertLevel.CRITICAL, "Kill Switch", "equity breach", {"equity_cents": 5000})

        jsonl_path = tmp_path / "critical_alerts.jsonl"
        assert jsonl_path.exists()
        lines = jsonl_path.read_text().strip().splitlines()
        assert len(lines) == 1
        payload = json.loads(lines[0])
        assert payload["level"] == "critical"
        assert payload["title"] == "Kill Switch"
        assert payload["message"] == "equity breach"
        assert payload["metadata"]["equity_cents"] == 5000

    def test_critical_no_webhook_still_writes_file(self, tmp_path):
        """CRITICAL should write to file even without webhook configured."""
        mgr = AlertManager(AlertConfig(webhook_url=None, log_dir=str(tmp_path)))
        mgr.alert(AlertLevel.CRITICAL, "No WH", "still persisted")

        jsonl_path = tmp_path / "critical_alerts.jsonl"
        assert jsonl_path.exists()
        payload = json.loads(jsonl_path.read_text().strip())
        assert payload["title"] == "No WH"

    def test_error_level_exists(self):
        """AlertLevel.ERROR should exist."""
        assert AlertLevel.ERROR == "error"
        assert AlertLevel.ERROR.value == "error"

    def test_warning_counter_in_summary(self):
        """Summary should include warning_counter."""
        mgr = AlertManager(AlertConfig(alert_cooldown_seconds=0))
        mgr.alert(AlertLevel.WARNING, "W1", "a")
        mgr.alert(AlertLevel.WARNING, "W2", "b")
        s = mgr.summary()
        assert s["warning_counter"] == 2


# ============================================================
# Summary
# ============================================================


class TestSummary:
    def test_summary_keys(self):
        mgr = AlertManager()
        s = mgr.summary()
        assert "enabled" in s
        assert "total_alerts" in s
        assert "suppressed_alerts" in s


# ============================================================
# Telegram fan-out
# ============================================================


class TestTelegram:
    def test_no_token_no_call(self, monkeypatch):
        """No env vars and no config → no httpx call even on CRITICAL."""
        monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
        monkeypatch.delenv("TELEGRAM_USER_ID", raising=False)
        mgr = AlertManager(AlertConfig())
        with patch("httpx.Client") as MockClient:
            mgr.alert(AlertLevel.CRITICAL, "Crit", "msg")
            MockClient.assert_not_called()

    def test_critical_sends_telegram(self):
        """Token + chat_id configured → telegram POST is made on CRITICAL."""
        mgr = AlertManager(
            AlertConfig(
                telegram_bot_token="testtoken",
                telegram_chat_id="123456",
            )
        )
        with patch("httpx.Client") as MockClient:
            mock_instance = MagicMock()
            MockClient.return_value.__enter__ = MagicMock(return_value=mock_instance)
            MockClient.return_value.__exit__ = MagicMock(return_value=False)
            mgr.alert(AlertLevel.CRITICAL, "Crit", "wiring")
            mock_instance.post.assert_called_once()
            url, kwargs = mock_instance.post.call_args.args[0], mock_instance.post.call_args.kwargs
            assert url == "https://api.telegram.org/bottesttoken/sendMessage"
            assert kwargs["json"]["chat_id"] == "123456"

    def test_error_skipped_when_min_critical(self):
        """min_level=CRITICAL → ERROR does NOT page telegram, but webhook still fires."""
        mgr = AlertManager(
            AlertConfig(
                webhook_url="https://hooks.example.com/test",
                telegram_bot_token="testtoken",
                telegram_chat_id="123456",
                telegram_min_level=AlertLevel.CRITICAL,
            )
        )
        with patch.object(mgr, "_send_telegram") as mock_tg:
            with patch.object(mgr, "_send_webhook") as mock_wh:
                mgr.alert(AlertLevel.ERROR, "Err", "msg")
        mock_tg.assert_not_called()
        mock_wh.assert_called_once()

    def test_error_sends_when_min_error(self):
        """min_level=ERROR → ERROR pages telegram."""
        mgr = AlertManager(
            AlertConfig(
                telegram_bot_token="testtoken",
                telegram_chat_id="123456",
                telegram_min_level=AlertLevel.ERROR,
            )
        )
        with patch.object(mgr, "_send_telegram") as mock_tg:
            mgr.alert(AlertLevel.ERROR, "Err", "msg")
        mock_tg.assert_called_once()

    def test_telegram_failure_swallowed(self):
        """httpx error → no exception, _failed_alerts incremented."""
        mgr = AlertManager(
            AlertConfig(
                telegram_bot_token="testtoken",
                telegram_chat_id="123456",
            )
        )
        with patch("httpx.Client", side_effect=Exception("network error")):
            result = mgr.alert(AlertLevel.CRITICAL, "Crit", "msg")
        assert result is not None  # alert() did not raise
        assert mgr._failed_alerts == 1

    def test_telegram_uses_env_vars(self, monkeypatch):
        """Config tokens None → env vars TELEGRAM_BOT_TOKEN / TELEGRAM_USER_ID are used."""
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "envtoken")
        monkeypatch.setenv("TELEGRAM_USER_ID", "envchat")
        mgr = AlertManager(AlertConfig())  # no config token / chat_id
        with patch("httpx.Client") as MockClient:
            mock_instance = MagicMock()
            MockClient.return_value.__enter__ = MagicMock(return_value=mock_instance)
            MockClient.return_value.__exit__ = MagicMock(return_value=False)
            mgr.alert(AlertLevel.CRITICAL, "Crit", "from env")
            mock_instance.post.assert_called_once()
            url = mock_instance.post.call_args.args[0]
            payload = mock_instance.post.call_args.kwargs["json"]
            assert "envtoken" in url
            assert payload["chat_id"] == "envchat"

    def test_telegram_payload_shape(self):
        """Body includes severity emoji, level tag, title, message, host."""
        mgr = AlertManager(
            AlertConfig(
                telegram_bot_token="testtoken",
                telegram_chat_id="123456",
            )
        )
        with patch("httpx.Client") as MockClient:
            mock_instance = MagicMock()
            MockClient.return_value.__enter__ = MagicMock(return_value=mock_instance)
            MockClient.return_value.__exit__ = MagicMock(return_value=False)
            mgr.alert(AlertLevel.CRITICAL, "Kill Switch", "daily_loss")
            text = mock_instance.post.call_args.kwargs["json"]["text"]
        assert "🚨" in text
        assert "[CRITICAL]" in text
        assert "Kill Switch" in text
        assert "daily_loss" in text
        assert "host=" in text


class TestDefaultLogDir:
    """The alerts log dir must resolve to data/logs, never the bare cwd.

    Regression (2026-06-04): the fallback was ``Path.cwd()``, so an
    AlertManager run without a configured ``log_dir`` scattered
    ``critical_alerts.jsonl`` / ``failed_alerts.jsonl`` into the repo root.
    """

    def test_uses_sibyl_data_dir_when_set(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path))
        assert _default_log_dir() == tmp_path / "logs"

    def test_falls_back_to_repo_data_logs_not_cwd(self, monkeypatch, tmp_path):
        # No SIBYL_DATA_DIR + a scratch cwd → must resolve to the repo's
        # data/logs (walk-up to pyproject.toml), NOT the cwd.
        monkeypatch.delenv("SIBYL_DATA_DIR", raising=False)
        monkeypatch.chdir(tmp_path)
        resolved = _default_log_dir()
        assert resolved.name == "logs"
        assert resolved.parent.name == "data"
        assert resolved != tmp_path / "data" / "logs"

    def test_unconfigured_manager_does_not_write_to_cwd(self, monkeypatch, tmp_path):
        # An AlertManager with no log_dir, run from a scratch cwd, must NOT
        # drop the jsonl into that cwd — it goes to <data>/logs.
        monkeypatch.setenv("SIBYL_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.chdir(tmp_path)
        mgr = AlertManager(AlertConfig())
        mgr._write_failed_alert({"title": "x", "reason": "test"})
        assert not (tmp_path / "failed_alerts.jsonl").exists()
        assert (tmp_path / "data" / "logs" / "failed_alerts.jsonl").exists()


# ============================================================
# Incident hook event_type canonicalization (Task 5)
# ============================================================


class TestIncidentHookEventType:
    """Verify convenience methods stamp explicit event_type in metadata."""

    def test_alert_kill_switch_stamps_event_type(self):
        calls = []
        am = AlertManager(AlertConfig(), incident_hook=lambda lvl, t, m, meta: calls.append(meta))
        am.alert_kill_switch("drawdown", 92000)
        assert calls[0]["event_type"] == "kill_switch"

    def test_alert_drawdown_warning_stamps_event_type(self):
        calls = []
        am = AlertManager(AlertConfig(), incident_hook=lambda lvl, t, m, meta: calls.append(meta))
        am.alert_drawdown_warning(0.08, 92000)
        assert calls[0]["event_type"] == "drawdown"

    def test_alert_risk_breach_stamps_event_type(self):
        calls = []
        am = AlertManager(AlertConfig(), incident_hook=lambda lvl, t, m, meta: calls.append(meta))
        am.alert_risk_breach("cvar", "limit hit", "KXBTC")
        assert calls[0]["event_type"] == "risk_breach"
