"""Tests for Sentry observability init + secret scrubbing.

The scrubber is security-critical (Sibyl is dense with exchange/LLM/DB secrets
that can surface in stack-frame locals), so it gets the most coverage. ``init_sentry``
is exercised via an injected fake SDK so the tests never require ``sentry-sdk`` to be
installed and never open a network connection.
"""

from __future__ import annotations

import pytest

import sibyl.observability as obs
from sibyl.observability import _scrub_event, init_sentry


@pytest.fixture(autouse=True)
def _reset_init_flag():
    """init_sentry uses a module-level idempotency flag; isolate each test."""
    obs._INITIALIZED = False
    yield
    obs._INITIALIZED = False


class TestScrubEvent:
    def test_redacts_denylisted_key_in_extra(self):
        event = {"extra": {"KALSHI_PRIVATE_KEY": "-----BEGIN KEY-----", "ticker": "AAPL"}}
        scrubbed = _scrub_event(event, None)
        assert scrubbed["extra"]["KALSHI_PRIVATE_KEY"] == "[redacted]"
        assert scrubbed["extra"]["ticker"] == "AAPL"

    def test_redacts_generic_substring_keys(self):
        event = {"extra": {"db_password": "hunter2", "auth_token": "t", "symbol": "ES"}}
        scrubbed = _scrub_event(event, None)
        assert scrubbed["extra"]["db_password"] == "[redacted]"
        assert scrubbed["extra"]["auth_token"] == "[redacted]"
        assert scrubbed["extra"]["symbol"] == "ES"

    def test_redacts_secret_in_exception_frame_locals(self):
        event = {
            "exception": {
                "values": [
                    {
                        "stacktrace": {
                            "frames": [{"vars": {"PUBLIC_API_SECRET": "abc123", "qty": "10"}}]
                        }
                    }
                ]
            }
        }
        scrubbed = _scrub_event(event, None)
        frame = scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]
        assert frame["vars"]["PUBLIC_API_SECRET"] == "[redacted]"
        assert frame["vars"]["qty"] == "10"

    def test_case_insensitive_match(self):
        event = {"extra": {"openai_api_key": "x", "Api_Key": "y", "DATABASE_URI": "z"}}
        scrubbed = _scrub_event(event, None)
        assert scrubbed["extra"]["openai_api_key"] == "[redacted]"
        assert scrubbed["extra"]["Api_Key"] == "[redacted]"
        assert scrubbed["extra"]["DATABASE_URI"] == "[redacted]"

    def test_leaves_benign_event_unchanged(self):
        event = {"message": "order filled", "extra": {"price_cents": 4500, "side": "buy"}}
        assert _scrub_event(event, None) == event


class TestInitSentryGating:
    def test_noop_returns_false_when_dsn_unset(self, monkeypatch):
        monkeypatch.delenv("SENTRY_DSN", raising=False)
        assert init_sentry() is False

    def test_noop_returns_false_when_dsn_blank(self, monkeypatch):
        monkeypatch.setenv("SENTRY_DSN", "   ")
        assert init_sentry() is False

    def test_inits_once_and_is_idempotent(self, monkeypatch):
        monkeypatch.setenv("SENTRY_DSN", "https://abc@o1.ingest.sentry.io/1")
        monkeypatch.setenv("SENTRY_RELEASE", "test-release")
        monkeypatch.setenv("SENTRY_ENVIRONMENT", "test-env")

        class FakeSdk:
            def __init__(self):
                self.init_calls: list[dict] = []

            def init(self, **kwargs):
                self.init_calls.append(kwargs)

        fake = FakeSdk()
        assert init_sentry(sdk_module=fake) is True
        assert init_sentry(sdk_module=fake) is True  # second call must no-op
        assert len(fake.init_calls) == 1

        kwargs = fake.init_calls[0]
        assert kwargs["dsn"] == "https://abc@o1.ingest.sentry.io/1"
        assert kwargs["send_default_pii"] is False
        assert kwargs["before_send"] is _scrub_event
        assert kwargs["environment"] == "test-env"
        assert kwargs["release"] == "test-release"

    def test_traces_sample_rate_read_from_env(self, monkeypatch):
        monkeypatch.setenv("SENTRY_DSN", "https://abc@o1.ingest.sentry.io/1")
        monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.25")

        captured: dict = {}

        class FakeSdk:
            def init(self, **kwargs):
                captured.update(kwargs)

        assert init_sentry(sdk_module=FakeSdk()) is True
        assert captured["traces_sample_rate"] == 0.25
