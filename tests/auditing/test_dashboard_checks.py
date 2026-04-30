"""Tests for Phase B dashboard pane checks.

Mocks the HTTP probe + LessonsStore so tests don't need a live dashboard.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from sibyl.auditing.checks.dashboard import (
    _capture_schema,
    _resolve_path,
    check_pane_dependencies,
    check_pane_endpoints,
    check_pane_field_paths,
    check_pane_schema_drift,
)
from sibyl.auditing.framework import _REGISTRY


@pytest.fixture(autouse=True)
def _isolate_registry():
    saved = list(_REGISTRY)
    yield
    _REGISTRY.clear()
    _REGISTRY.extend(saved)


# ─── _resolve_path helper ────────────────────────────────────────────────


class TestResolvePath:
    def test_top_level_key(self):
        assert _resolve_path({"a": 1}, "a") == 1

    def test_nested_dict(self):
        assert _resolve_path({"a": {"b": 2}}, "a.b") == 2

    def test_list_index(self):
        assert _resolve_path([{"x": 1}, {"x": 2}], "1.x") == 2

    def test_empty_path_returns_obj(self):
        obj = {"k": 1}
        assert _resolve_path(obj, "") is obj

    def test_missing_key_raises(self):
        with pytest.raises(KeyError):
            _resolve_path({"a": 1}, "b")

    def test_missing_list_index_raises(self):
        with pytest.raises(KeyError):
            _resolve_path([1, 2], "5")


# ─── check_pane_endpoints ────────────────────────────────────────────────


class TestPaneEndpoints:
    def test_no_manifest_returns_info_ok(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(tmp_path / "missing.yml"))
        out = check_pane_endpoints()
        assert len(out) == 1
        assert out[0].ok is True

    def test_no_auth_returns_info_skip(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text("panes: [{pane_id: x.y, page: x, endpoint: /api/x, field_path: a}]")
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.delenv("SIBYL_DASHBOARD_TOKEN", raising=False)
        out = check_pane_endpoints()
        assert len(out) == 1
        assert out[0].ok is True
        assert "auth env" in out[0].summary

    def test_endpoint_200_emits_ok(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: live.status\n"
            "    page: live\n"
            "    endpoint: /api/status\n"
            "    field_path: total\n"
            "    feeds_from_surfaces: []\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "tok")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "key")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"total": 1}, "", 50, "application/json"),
        ):
            out = check_pane_endpoints()
        assert len(out) == 1
        assert out[0].ok is True
        assert "200" in out[0].summary
        assert "50ms" in out[0].summary

    def test_endpoint_500_emits_warn(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n  - pane_id: x.y\n    page: x\n    endpoint: /api/x\n    field_path: a\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "tok")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "key")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(500, None, "http 500", 100, ""),
        ):
            out = check_pane_endpoints()
        assert len(out) == 1
        assert out[0].ok is False
        assert out[0].severity == "warn"

    def test_endpoint_slow_response_is_warn(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: slow.pane\n"
            "    page: x\n"
            "    endpoint: /api/slow\n"
            "    field_path: a\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "tok")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "key")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"a": 1}, "", 5000, "application/json"),
        ):
            out = check_pane_endpoints()
        assert len(out) == 1
        assert out[0].ok is False
        assert out[0].severity == "warn"
        assert "slow" in out[0].summary

    def test_endpoint_html_response_is_warn(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: html.pane\n"
            "    page: x\n"
            "    endpoint: /api/error-page\n"
            "    field_path: a\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "tok")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "key")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, None, "response was not JSON", 80, "text/html"),
        ):
            out = check_pane_endpoints()
        assert len(out) == 1
        assert out[0].ok is False
        assert "Content-Type=text/html" in out[0].summary


# ─── check_pane_field_paths ──────────────────────────────────────────────


class TestPaneFieldPaths:
    def test_resolves_non_null_is_ok(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n  - pane_id: x.y\n    page: x\n    endpoint: /api/x\n    field_path: a\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"a": "value"}, "", 30, "application/json"),
        ):
            out = check_pane_field_paths()
        assert any(f.ok and "OK" in f.summary for f in out)

    def test_field_path_returns_none_is_warn(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n  - pane_id: x.y\n    page: x\n    endpoint: /api/x\n    field_path: a\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"a": None}, "", 30, "application/json"),
        ):
            out = check_pane_field_paths()
        assert any(not f.ok and "None" in f.summary for f in out)

    def test_field_path_missing_segment_is_warn(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: x.y\n"
            "    page: x\n"
            "    endpoint: /api/x\n"
            "    field_path: missing.deep\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"a": 1}, "", 30, "application/json"),
        ):
            out = check_pane_field_paths()
        assert any(not f.ok and "unresolvable" in f.summary for f in out)

    def test_min_count_zero_passes_empty(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n  - pane_id: x.y\n    page: x\n    endpoint: /api/x\n    field_path: items\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"items": []}, "", 30, "application/json"),
        ):
            out = check_pane_field_paths()
        # No min_count → empty is just info, not warn.
        assert all(f.ok for f in out)
        assert any("empty" in f.summary for f in out)

    def test_min_count_violation_is_warn(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: critical.list\n"
            "    page: x\n"
            "    endpoint: /api/x\n"
            "    field_path: items\n"
            "    min_count: 1\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"items": []}, "", 30, "application/json"),
        ):
            out = check_pane_field_paths()
        assert any(not f.ok and "expected ≥1" in f.summary for f in out)

    def test_min_count_satisfied_is_ok(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: critical.list\n"
            "    page: x\n"
            "    endpoint: /api/x\n"
            "    field_path: items\n"
            "    min_count: 1\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"items": [{"a": 1}, {"b": 2}]}, "", 30, "application/json"),
        ):
            out = check_pane_field_paths()
        assert all(f.ok for f in out)
        assert any("2 items" in f.summary for f in out)


# ─── check_pane_dependencies ─────────────────────────────────────────────


class TestPaneDependencies:
    def test_no_findings_emits_ok(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: x.y\n"
            "    page: x\n"
            "    endpoint: /api/x\n"
            "    field_path: a\n"
            "    feeds_from_surfaces: [config/openclaw.json]\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))

        with patch("sibyl.auditing.checks.dashboard._recent_bad_surfaces", return_value={}):
            out = check_pane_dependencies()
        assert len(out) == 1
        assert out[0].ok is True

    def test_pane_with_broken_dep_is_warn(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: live.worklist\n"
            "    page: live\n"
            "    endpoint: /api/portal/worklist\n"
            "    field_path: items\n"
            "    feeds_from_surfaces: [chat_actions/queue, monitoring/heartbeat]\n"
            "  - pane_id: live.status\n"
            "    page: live\n"
            "    endpoint: /api/status\n"
            "    field_path: total\n"
            "    feeds_from_surfaces: []\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))

        with patch(
            "sibyl.auditing.checks.dashboard._recent_bad_surfaces",
            return_value={"chat_actions/queue": "warn"},
        ):
            out = check_pane_dependencies()
        assert len(out) == 1  # only live.worklist depends on the broken surface
        assert out[0].ok is False
        assert out[0].severity == "warn"
        assert "live.worklist" in out[0].check_id
        assert "chat_actions/queue" in out[0].actual

    def test_block_deploy_upstream_passes_through(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: live.worklist\n"
            "    page: live\n"
            "    endpoint: /api/portal/worklist\n"
            "    field_path: items\n"
            "    feeds_from_surfaces: [chat_actions/queue]\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))

        with patch(
            "sibyl.auditing.checks.dashboard._recent_bad_surfaces",
            return_value={"chat_actions/queue": "block_deploy"},
        ):
            out = check_pane_dependencies()
        assert len(out) == 1
        assert out[0].severity == "block_deploy"  # not downgraded to warn
        assert "block_deploy" in out[0].summary


# ─── _capture_schema helper ───────────────────────────────────────────────


class TestCaptureSchema:
    def test_dict_top_level(self):
        fp = _capture_schema({"items": [], "total": 0}, "items")
        assert fp["top_shape"] == "dict<2>"
        assert fp["field_type"] == "list"

    def test_list_top_level(self):
        fp = _capture_schema([{"a": 1}], "0.a")
        assert fp["top_shape"] == "list<1>"
        assert fp["field_type"] == "int"

    def test_missing_segment(self):
        fp = _capture_schema({"a": 1}, "missing.deep")
        assert fp["field_type"] == "missing_segment"

    def test_top_keys_hash_stable_across_data_changes(self):
        a = _capture_schema({"items": [1, 2]}, "items")
        b = _capture_schema({"items": [3, 4, 5, 6]}, "items")
        # Same shape, different data → identical fingerprint.
        assert a == b

    def test_top_keys_hash_changes_with_renamed_key(self):
        a = _capture_schema({"items": []}, "items")
        b = _capture_schema({"data": []}, "data")
        assert a["top_keys_hash"] != b["top_keys_hash"]


# ─── check_pane_schema_drift ──────────────────────────────────────────────


class TestPaneSchemaDrift:
    def test_bootstrap_writes_snapshot(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n  - pane_id: x.y\n    page: x\n    endpoint: /api/x\n    field_path: items\n"
        )
        snapshot = tmp_path / "schema.json"
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_AUDIT_SCHEMA_SNAPSHOT", str(snapshot))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"items": []}, "", 30, "application/json"),
        ):
            out = check_pane_schema_drift()
        assert any("bootstrapped" in f.summary for f in out)
        assert snapshot.is_file()
        data = json.loads(snapshot.read_text())
        assert "x.y" in data

    def test_stable_schema_emits_ok(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n  - pane_id: x.y\n    page: x\n    endpoint: /api/x\n    field_path: items\n"
        )
        snapshot = tmp_path / "schema.json"
        # Pre-seed snapshot matching the response we'll return.
        body = {"items": []}
        fp = _capture_schema(body, "items")
        snapshot.write_text(json.dumps({"x.y": fp}))

        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_AUDIT_SCHEMA_SNAPSHOT", str(snapshot))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, body, "", 30, "application/json"),
        ):
            out = check_pane_schema_drift()
        assert all(f.ok for f in out)
        assert any("stable" in f.summary for f in out)

    def test_drift_emits_warn(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n  - pane_id: x.y\n    page: x\n    endpoint: /api/x\n    field_path: items\n"
        )
        snapshot = tmp_path / "schema.json"
        # Pre-seed snapshot matching OLD shape.
        old_body = {"items": []}
        old_fp = _capture_schema(old_body, "items")
        snapshot.write_text(json.dumps({"x.y": old_fp}))

        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_AUDIT_SCHEMA_SNAPSHOT", str(snapshot))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        # Response has new shape: {data: [...]} instead of {items: []}.
        # field_path "items" → missing_segment. Top keys differ.
        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"data": [1, 2, 3]}, "", 30, "application/json"),
        ):
            out = check_pane_schema_drift()
        assert any(not f.ok and "shape changed" in f.summary for f in out)
