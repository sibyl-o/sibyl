"""Tests for the 5 MVA checks (config + scripts + runtime).

Each check is exercised against a controlled filesystem/env so we don't
depend on production state. Real PG/IPC are mocked at the boundary.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

# Pre-import so ``patch("sibyl.db.get_db")`` can resolve `sibyl.db` as an
# attribute of `sibyl` (Python 3.13 stricter about submodule attribute
# resolution after `import sibyl` alone).
import sibyl.db  # noqa: F401

from sibyl.auditing.checks.config import (
    check_openclaw_auth_state,
    check_openclaw_model_primary,
)
from sibyl.auditing.checks.models import check_registry_json_pg_consistency
from sibyl.auditing.checks.scripts import (
    _grep_pipeline_without_guard,
    _has_strict_directive,
)

# ─── config/openclaw.json ────────────────────────────────────────────────


class TestOpenclawModelPrimary:
    def test_missing_file_is_info_ok(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SIBYL_AUDIT_OPENCLAW_PATH", str(tmp_path / "missing.json"))
        f = check_openclaw_model_primary()
        assert f.ok is True
        assert f.severity == "info"
        assert "off-host" in f.summary

    def test_invalid_json_is_block_deploy(self, tmp_path, monkeypatch):
        p = tmp_path / "openclaw.json"
        p.write_text("not json {{{")
        monkeypatch.setenv("SIBYL_AUDIT_OPENCLAW_PATH", str(p))
        f = check_openclaw_model_primary()
        assert f.ok is False
        assert f.severity == "block_deploy"

    def test_anthropic_drift_is_block_deploy(self, tmp_path, monkeypatch):
        p = tmp_path / "openclaw.json"
        p.write_text(
            json.dumps(
                {"agents": {"defaults": {"model": {"primary": "anthropic/claude-opus-4-7"}}}}
            )
        )
        monkeypatch.setenv("SIBYL_AUDIT_OPENCLAW_PATH", str(p))
        f = check_openclaw_model_primary()
        assert f.ok is False
        assert f.severity == "block_deploy"
        assert "drifted" in f.summary
        assert f.actual == "anthropic/claude-opus-4-7"

    def test_claude_cli_passes(self, tmp_path, monkeypatch):
        p = tmp_path / "openclaw.json"
        p.write_text(
            json.dumps(
                {"agents": {"defaults": {"model": {"primary": "claude-cli/claude-opus-4-7"}}}}
            )
        )
        monkeypatch.setenv("SIBYL_AUDIT_OPENCLAW_PATH", str(p))
        f = check_openclaw_model_primary()
        assert f.ok is True
        assert "claude-cli" in f.actual

    def test_empty_primary_is_block_deploy(self, tmp_path, monkeypatch):
        p = tmp_path / "openclaw.json"
        p.write_text(json.dumps({"agents": {"defaults": {"model": {"primary": ""}}}}))
        monkeypatch.setenv("SIBYL_AUDIT_OPENCLAW_PATH", str(p))
        f = check_openclaw_model_primary()
        assert f.ok is False
        assert "empty" in f.summary


class TestOpenclawAuthState:
    def test_missing_is_info_ok(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SIBYL_AUDIT_AUTH_STATE_PATH", str(tmp_path / "nope.json"))
        f = check_openclaw_auth_state()
        assert f.ok is True

    def test_disabled_profile_is_block_deploy(self, tmp_path, monkeypatch):
        p = tmp_path / "auth-state.json"
        p.write_text(
            json.dumps(
                {
                    "usageStats": {
                        "anthropic:claude-cli": {
                            "errorCount": 1,
                            "disabledUntil": 9999999999000,
                            "disabledReason": "billing",
                        }
                    }
                }
            )
        )
        monkeypatch.setenv("SIBYL_AUDIT_AUTH_STATE_PATH", str(p))
        # Strict prod severity: matches gmk's /etc/sibyl/env which sets this.
        # Without ENFORCE_PROD=1 the check downgrades to `warn` per PR #156
        # (gmk-nucbox CI runners share /home/sibyl/ with prod, so the audit
        # check would otherwise block_deploy every PR on whatever prod
        # auth-state happens to be).
        monkeypatch.setenv("SIBYL_AUDIT_ENFORCE_PROD", "1")
        f = check_openclaw_auth_state()
        assert f.ok is False
        assert f.severity == "block_deploy"
        assert "billing" in f.actual

    def test_no_disabled_profiles_is_ok(self, tmp_path, monkeypatch):
        p = tmp_path / "auth-state.json"
        p.write_text(
            json.dumps(
                {"usageStats": {"anthropic:claude-cli": {"errorCount": 0, "failureCounts": {}}}}
            )
        )
        monkeypatch.setenv("SIBYL_AUDIT_AUTH_STATE_PATH", str(p))
        f = check_openclaw_auth_state()
        assert f.ok is True


# ─── cron/alerts (script-level helpers) ──────────────────────────────────


class TestStrictDirective:
    def test_recognises_set_euo_pipefail(self):
        assert _has_strict_directive("#!/bin/bash\nset -euo pipefail\n")

    def test_missing_directive(self):
        assert not _has_strict_directive("#!/bin/bash\necho hello\n")


class TestGrepPipelineGuard:
    def test_unguarded_grep_pipeline_flagged(self):
        text = (
            "#!/bin/bash\n"
            "set -euo pipefail\n"
            "RESTARTS=$(journalctl --user --no-pager 2>&1 | grep -oE 'foo' | sort -u)\n"
        )
        offending = _grep_pipeline_without_guard(text)
        assert len(offending) == 1

    def test_guarded_grep_pipeline_not_flagged(self):
        text = (
            "#!/bin/bash\n"
            "set -euo pipefail\n"
            "RESTARTS=$(journalctl ... | grep -oE 'foo' | sort) || true\n"
        )
        offending = _grep_pipeline_without_guard(text)
        assert len(offending) == 0

    def test_grep_in_comment_not_flagged(self):
        text = "#!/bin/bash\nset -e\n# uses grep here for filtering\necho ok\n"
        offending = _grep_pipeline_without_guard(text)
        assert len(offending) == 0

    def test_multiline_subshell_with_lookahead_guard(self):
        text = (
            "#!/bin/bash\n"
            "set -euo pipefail\n"
            "RESTARTS=$(\n"
            "    journalctl --user --no-pager 2>&1 \\\n"
            "    | grep -oE 'foo' \\\n"
            "    | sort -u\n"
            ") || true\n"
        )
        offending = _grep_pipeline_without_guard(text)
        # The lookahead should find the `|| true` within 3 lines.
        assert len(offending) == 0


# ─── runtime/* — mock the imports so tests don't need PG ──────────────────


class TestChatActionsCheck:
    def test_pg_unreachable_is_warn(self, monkeypatch):
        from sibyl.auditing.checks import runtime

        fake_db = MagicMock()
        fake_db.get_connection.side_effect = ConnectionError("PG down")
        with (
            patch.object(runtime, "get_db", create=True),
            patch("sibyl.db.get_db", return_value=fake_db),
        ):
            f = runtime.check_chat_actions_pg()
        assert f.ok is False
        assert f.severity == "warn"

    def test_stuck_pending_rows_is_warn(self):
        from sibyl.auditing.checks import runtime

        fake_cursor = MagicMock()
        fake_cursor.fetchone.side_effect = [(3,), (10,)]
        fake_cursor.__enter__ = MagicMock(return_value=fake_cursor)
        fake_cursor.__exit__ = MagicMock(return_value=False)
        fake_conn = MagicMock()
        fake_conn.cursor.return_value = fake_cursor
        fake_conn.__enter__ = MagicMock(return_value=fake_conn)
        fake_conn.__exit__ = MagicMock(return_value=False)
        fake_db = MagicMock()
        fake_db.get_connection.return_value = fake_conn

        with patch("sibyl.db.get_db", return_value=fake_db):
            f = runtime.check_chat_actions_pg()
        assert f.ok is False
        assert "3 chat_actions row(s) stuck" in f.summary


class TestIpcHeartbeatCheck:
    def test_missing_is_info_ok(self, tmp_path, monkeypatch):
        from sibyl.auditing.checks.runtime import check_ipc_heartbeat

        monkeypatch.setenv("SIBYL_AUDIT_HEARTBEAT_PATH", str(tmp_path / "nope.json"))
        f = check_ipc_heartbeat()
        assert f.ok is True

    def test_fresh_heartbeat_is_ok(self, tmp_path, monkeypatch):
        from datetime import UTC, datetime

        from sibyl.auditing.checks.runtime import check_ipc_heartbeat

        p = tmp_path / "heartbeat.json"
        p.write_text(
            json.dumps(
                {
                    "sibyl_last_seen": datetime.now(UTC).isoformat(),
                    "dx_last_seen": datetime.now(UTC).isoformat(),
                }
            )
        )
        monkeypatch.setenv("SIBYL_AUDIT_HEARTBEAT_PATH", str(p))
        f = check_ipc_heartbeat()
        assert f.ok is True

    def test_stale_heartbeat_is_warn(self, tmp_path, monkeypatch):
        from sibyl.auditing.checks.runtime import check_ipc_heartbeat

        p = tmp_path / "heartbeat.json"
        # 1 hour old
        p.write_text(
            json.dumps(
                {
                    "sibyl_last_seen": "2026-01-01T00:00:00+00:00",
                }
            )
        )
        monkeypatch.setenv("SIBYL_AUDIT_HEARTBEAT_PATH", str(p))
        f = check_ipc_heartbeat()
        assert f.ok is False
        assert f.severity == "warn"
        assert "aged" in f.summary

    def test_missing_field_is_warn(self, tmp_path, monkeypatch):
        from sibyl.auditing.checks.runtime import check_ipc_heartbeat

        p = tmp_path / "heartbeat.json"
        p.write_text(json.dumps({"dx_last_seen": "2026-01-01T00:00:00+00:00"}))
        monkeypatch.setenv("SIBYL_AUDIT_HEARTBEAT_PATH", str(p))
        f = check_ipc_heartbeat()
        assert f.ok is False
        assert "missing sibyl_last_seen" in f.summary


# ─── models/registry_json_pg_consistency ─────────────────────────────────


class TestRegistryJsonPgConsistency:
    """Wraps :mod:`sibyl.models.registry_diff` — see test_registry_diff for
    the matrix. These tests verify only the Finding shape the check emits.
    """

    def _patch_compare(self, monkeypatch, diff):
        from sibyl.auditing.checks import models as models_check

        monkeypatch.setattr(models_check, "compare_backends", lambda **_: diff)

    def test_pg_unavailable_is_info_ok(self, monkeypatch):
        from sibyl.models.registry_diff import RegistryDiff

        self._patch_compare(
            monkeypatch,
            RegistryDiff(pg_available=False, json_count=98, pg_error="no host"),
        )
        f = check_registry_json_pg_consistency()
        assert f.ok is True
        assert f.severity == "info"
        assert "PG backend unavailable" in f.summary

    def test_in_sync_is_info_ok(self, monkeypatch):
        from sibyl.models.registry_diff import RegistryDiff

        self._patch_compare(
            monkeypatch,
            RegistryDiff(pg_available=True, json_count=98, pg_count=98, drifts=[]),
        )
        f = check_registry_json_pg_consistency()
        assert f.ok is True
        assert "in sync" in f.summary

    def test_live_drift_is_block_deploy(self, monkeypatch):
        from sibyl.models.registry_diff import ModelDrift, RegistryDiff

        drift = ModelDrift(
            model_id="economics_bayesian_v3",
            domain="economics",
            json_status="deprecated",
            pg_status="production",
        )
        self._patch_compare(
            monkeypatch,
            RegistryDiff(pg_available=True, json_count=98, pg_count=98, drifts=[drift]),
        )
        f = check_registry_json_pg_consistency()
        assert f.ok is False
        assert f.severity == "block_deploy"
        assert "economics_bayesian_v3" in f.actual
        assert "production" in f.actual
        assert f.detail["live_drift_count"] == 1
        assert "migrate_json_to_pg" in f.remediation

    def test_non_live_drift_is_warn(self, monkeypatch):
        from sibyl.models.registry_diff import ModelDrift, RegistryDiff

        drift = ModelDrift(
            model_id="crypto_v9",
            domain="crypto",
            json_status="experimental",
            pg_status="deprecated",
        )
        self._patch_compare(
            monkeypatch,
            RegistryDiff(pg_available=True, json_count=98, pg_count=98, drifts=[drift]),
        )
        f = check_registry_json_pg_consistency()
        assert f.ok is False
        assert f.severity == "warn"
        assert f.detail["live_drift_count"] == 0

    def test_actual_truncates_to_first_five(self, monkeypatch):
        from sibyl.models.registry_diff import ModelDrift, RegistryDiff

        drifts = [
            ModelDrift(
                model_id=f"model_v{i}",
                domain="crypto",
                json_status="experimental",
                pg_status="deprecated",
            )
            for i in range(10)
        ]
        self._patch_compare(
            monkeypatch,
            RegistryDiff(pg_available=True, json_count=10, pg_count=10, drifts=drifts),
        )
        f = check_registry_json_pg_consistency()
        # actual lists up to 5 lines; detail.drifts has all 10
        assert f.actual.count("\n") <= 4
        assert len(f.detail["drifts"]) == 10
