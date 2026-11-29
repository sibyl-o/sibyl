"""End-to-end exercise of the kill-switch auto-investigator daemon.

Requires devdb01 PG (auto-skipped via the ``db`` fixture when absent).
Publishes a fake ``kill_switch/trip`` row via ``PgEventBus.publish_kill_switch``
and asserts the daemon's listener thread picks it up, the subscriber writes
an artifact under a tmp ``data/kill_switch_investigations/`` and the LLM-
caller-by-injection stub is invoked exactly once.

We do NOT exercise the gh/PR path here — the LLM stub returns a no-diff
response so the subscriber terminates at ``investigation_only`` after the
artifact write. That gives us a real PG round-trip + LISTEN/NOTIFY without
needing gh credentials or a writable remote.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from sibyl.learning.kill_switch_investigator import (
    KillSwitchInvestigatorDaemon,
    KillSwitchInvestigatorSubscriber,
)
from sibyl.learning.pg_event_bus import PgEventBus


def _pg_available() -> bool:
    try:
        import psycopg2  # noqa: F401

        from sibyl.db import SibylDatabaseConfig

        cfg = SibylDatabaseConfig.from_env()
        dsn = (
            f"host={cfg.host} port={cfg.port} dbname={cfg.dbname} user={cfg.user} connect_timeout=3"
        )
        conn = psycopg2.connect(dsn, password=cfg.password)
        conn.close()
        return True
    except Exception:
        return False


pytestmark = [pytest.mark.integration]


@pytest.fixture
def tmp_artifact_dir(tmp_path: Path) -> Path:
    d = tmp_path / "ks_investigations"
    d.mkdir()
    return d


@pytest.mark.skipif(not _pg_available(), reason="PG not reachable; integration only")
def test_daemon_fires_subscriber_on_kill_switch_notify(
    tmp_path: Path, tmp_artifact_dir: Path
) -> None:
    bus = PgEventBus()
    if not bus.pg_available:
        pytest.skip("PgEventBus could not connect to PG")

    # LLM stub: returns a no-diff response so the subscriber terminates at
    # investigation_only (skips gh/PR path entirely).
    llm_calls: list[str] = []

    def stub_llm(prompt: str, *, timeout_s: int = 0) -> tuple[str, str]:
        llm_calls.append(prompt)
        return ("Root cause: synthetic test trip. _no diff_\n", "stub")

    subscriber = KillSwitchInvestigatorSubscriber(
        repo_dir=tmp_path,  # not used (no patch path)
        artifact_dir=tmp_artifact_dir,
        audit_jsonl_path=tmp_path / "missing_audit.jsonl",
        trade_log_path=tmp_path / "missing_trades.jsonl",
        llm_caller=stub_llm,
        db=None,  # skip related-events query to avoid hammering devdb01
        subprocess_runner=MagicMock(
            return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")
        ),
        telegram_lib_path=str(tmp_path / "no_telegram.sh"),
    )

    daemon = KillSwitchInvestigatorDaemon(subscriber=subscriber)
    assert daemon.start(), "daemon failed to start"
    try:
        # Synthetic trip. Pick a uniqueish reason+domain so this test doesn't
        # collide with concurrent runs.
        synthetic_reason = "reconciliation_escalation"
        synthetic_domain = f"intg_test_{int(time.time())}"
        bus.publish_kill_switch(
            reason=synthetic_reason,
            value=3.0,
            threshold=3.0,
            equity_at_trigger_cents=100_000,
            peak_equity_cents=120_000,
            positions_open=0,
            orders_open=0,
            domain=synthetic_domain,
            trace_id="intgrtest",
        )

        # Wait for the LISTEN/NOTIFY fan-out + handler thread to land an artifact.
        deadline = time.monotonic() + 15.0
        artifact_path: Path | None = None
        while time.monotonic() < deadline:
            candidates = sorted(tmp_artifact_dir.glob("*.json"))
            if candidates:
                artifact_path = candidates[-1]
                break
            time.sleep(0.25)
        assert artifact_path is not None, "subscriber never wrote an artifact"

        packet = json.loads(artifact_path.read_text())
        assert packet["trip_payload"]["reason"] == synthetic_reason
        assert packet["domain"] == synthetic_domain
        assert packet["trace_id"] == "intgrtest"

        # The LLM stub should have been called exactly once. handle() writes the packet
        # BEFORE it calls the LLM, so the artifact appearing does not mean the call has
        # happened yet: under runner load the assert raced the handler thread (0 == 1).
        while time.monotonic() < deadline and not llm_calls:
            time.sleep(0.05)
        assert len(llm_calls) == 1
        # The response file uses `<trip_id>.response.md` naming.
        response_files = sorted(tmp_artifact_dir.glob("*.response.md"))
        assert response_files, "no response markdown written"

    finally:
        daemon.stop(timeout_s=5.0)
        bus.stop()


@pytest.mark.skipif(not _pg_available(), reason="PG not reachable; integration only")
def test_daemon_skips_non_critical_reason(tmp_path: Path, tmp_artifact_dir: Path) -> None:
    """A manual_halt trip should reach the daemon but be filtered without
    invoking the LLM or writing an artifact."""
    bus = PgEventBus()
    if not bus.pg_available:
        pytest.skip("PgEventBus could not connect to PG")

    llm_calls: list[Any] = []

    def stub_llm(prompt: str, *, timeout_s: int = 0) -> tuple[str, str]:
        llm_calls.append(prompt)
        return ("should never run", "stub")

    subscriber = KillSwitchInvestigatorSubscriber(
        repo_dir=tmp_path,
        artifact_dir=tmp_artifact_dir,
        audit_jsonl_path=tmp_path / "missing.jsonl",
        trade_log_path=tmp_path / "missing.jsonl",
        llm_caller=stub_llm,
        db=None,
        subprocess_runner=MagicMock(),
        telegram_lib_path=str(tmp_path / "no_telegram.sh"),
    )
    daemon = KillSwitchInvestigatorDaemon(subscriber=subscriber)
    assert daemon.start()
    try:
        bus.publish_kill_switch(
            reason="manual_halt",
            value=0.0,
            threshold=0.0,
            equity_at_trigger_cents=0,
            peak_equity_cents=0,
            positions_open=0,
            orders_open=0,
            domain=f"intg_test_filtered_{int(time.time())}",
            trace_id="intgfltrd",
        )
        # Give the daemon a moment; nothing should happen.
        time.sleep(2.0)
        assert llm_calls == []
        assert list(tmp_artifact_dir.glob("*.json")) == []
    finally:
        daemon.stop(timeout_s=5.0)
        bus.stop()
