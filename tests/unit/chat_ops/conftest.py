"""Hermetic isolation for chat_ops telegram tests.

The token / chat-id resolvers (``telegram_sender._resolve_token`` /
``_resolve_chat_id``) fall back to the OpenClaw config FILE via
``_openclaw_telegram()`` when no explicit arg or env var is set. On the gmk
self-hosted CI runners that file exists with a REAL bot token + allow-list, so
the "missing credentials" tests resolved a real token, proceeded to a live
network call, and tripped pytest-socket's ``getaddrinfo`` block — a flaky,
host-dependent failure (passes on a dev box with no OpenClaw config, fails on
gmk). Neutralize the config fallback and clear the credential env vars for every
chat_ops test so the suite is hermetic regardless of the host it runs on.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _hermetic_telegram(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # Point the OpenClaw config at a non-existent path so the resolvers fail-soft
    # to {} instead of reading the HOST's real token/allow-list. Patch the path
    # constant (not ``_openclaw_telegram`` itself) so the handful of tests that
    # exercise the fallback can still point ``_OPENCLAW_CONFIG`` at their own tmp
    # config — their per-test monkeypatch runs after this autouse fixture and wins.
    missing = tmp_path_factory.mktemp("noopenclaw") / "absent.json"
    monkeypatch.setattr(
        "sibyl.chat_ops.telegram_sender._OPENCLAW_CONFIG", str(missing), raising=False
    )
    # Also clear the credential env vars (the CI runner env may carry them), so
    # tests start from a clean "no credentials" baseline; tests that need creds
    # set them explicitly afterwards.
    for var in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_USER_ID", "SIBYL_TELEGRAM_USER_ID"):
        monkeypatch.delenv(var, raising=False)
