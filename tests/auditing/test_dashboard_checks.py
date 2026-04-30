"""Tests for Phase B dashboard pane checks.

Mocks the HTTP probe + LessonsStore so tests don't need a live dashboard.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from sibyl.auditing.checks.dashboard import (
    _resolve_path,
    check_pane_dependencies,
    check_pane_endpoints,
    check_pane_field_paths,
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

        with patch("sibyl.auditing.checks.dashboard._probe_endpoint", return_value=(200, {"total": 1}, "")):
            out = check_pane_endpoints()
        assert len(out) == 1
        assert out[0].ok is True
        assert "200" in out[0].summary

    def test_endpoint_500_emits_warn(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: x.y\n"
            "    page: x\n"
            "    endpoint: /api/x\n"
            "    field_path: a\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "tok")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "key")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(500, None, "http 500"),
        ):
            out = check_pane_endpoints()
        assert len(out) == 1
        assert out[0].ok is False
        assert out[0].severity == "warn"


# ─── check_pane_field_paths ──────────────────────────────────────────────


class TestPaneFieldPaths:
    def test_resolves_non_null_is_ok(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: x.y\n"
            "    page: x\n"
            "    endpoint: /api/x\n"
            "    field_path: a\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"a": "value"}, ""),
        ):
            out = check_pane_field_paths()
        assert any(f.ok and "OK" in f.summary for f in out)

    def test_field_path_returns_none_is_warn(self, monkeypatch, tmp_path):
        manifest = tmp_path / "panes.yml"
        manifest.write_text(
            "panes:\n"
            "  - pane_id: x.y\n"
            "    page: x\n"
            "    endpoint: /api/x\n"
            "    field_path: a\n"
        )
        monkeypatch.setenv("SIBYL_AUDIT_PANES_MANIFEST", str(manifest))
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "t")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "k")

        with patch(
            "sibyl.auditing.checks.dashboard._probe_endpoint",
            return_value=(200, {"a": None}, ""),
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
            return_value=(200, {"a": 1}, ""),
        ):
            out = check_pane_field_paths()
        assert any(not f.ok and "unresolvable" in f.summary for f in out)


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

        with patch("sibyl.auditing.checks.dashboard._recent_bad_surfaces", return_value=set()):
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
            return_value={"chat_actions/queue"},
        ):
            out = check_pane_dependencies()
        assert len(out) == 1  # only live.worklist depends on the broken surface
        assert out[0].ok is False
        assert "live.worklist" in out[0].check_id
        assert "chat_actions/queue" in out[0].actual
