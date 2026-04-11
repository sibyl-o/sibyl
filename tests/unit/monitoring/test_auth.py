"""Tests for RBAC API key authentication."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from sibyl.monitoring.auth import Role, auth_enabled, reload_keys, resolve_role

# ============================================================
# Role hierarchy
# ============================================================


class TestRoleHierarchy:
    def test_admin_highest(self):
        assert Role.ADMIN > Role.ANALYST > Role.PUBLIC

    def test_admin_value(self):
        assert int(Role.ADMIN) == 2

    def test_analyst_value(self):
        assert int(Role.ANALYST) == 1

    def test_public_value(self):
        assert int(Role.PUBLIC) == 0

    def test_comparison(self):
        assert Role.ADMIN >= Role.ANALYST
        assert Role.ANALYST >= Role.PUBLIC
        assert not (Role.PUBLIC >= Role.ANALYST)


# ============================================================
# Key resolution
# ============================================================


class TestResolveRole:
    def test_no_keys_configured(self):
        with patch.dict(os.environ, {}, clear=True):
            reload_keys()
            assert resolve_role("anything") is None

    def test_admin_key(self):
        with patch.dict(
            os.environ,
            {"SIBYL_DASHBOARD_ADMIN_KEY": "admin-secret-123"},
            clear=True,
        ):
            reload_keys()
            assert resolve_role("admin-secret-123") == Role.ADMIN

    def test_analyst_key(self):
        with patch.dict(
            os.environ,
            {"SIBYL_DASHBOARD_ANALYST_KEY": "analyst-key-456"},
            clear=True,
        ):
            reload_keys()
            assert resolve_role("analyst-key-456") == Role.ANALYST

    def test_public_key(self):
        with patch.dict(
            os.environ,
            {"SIBYL_DASHBOARD_PUBLIC_KEY": "pub-789"},
            clear=True,
        ):
            reload_keys()
            assert resolve_role("pub-789") == Role.PUBLIC

    def test_invalid_key(self):
        with patch.dict(
            os.environ,
            {"SIBYL_DASHBOARD_ADMIN_KEY": "correct-key"},
            clear=True,
        ):
            reload_keys()
            assert resolve_role("wrong-key") is None

    def test_empty_key(self):
        with patch.dict(os.environ, {}, clear=True):
            reload_keys()
            assert resolve_role("") is None

    def test_none_key(self):
        with patch.dict(os.environ, {}, clear=True):
            reload_keys()
            assert resolve_role(None) is None

    def test_multiple_keys(self):
        with patch.dict(
            os.environ,
            {
                "SIBYL_DASHBOARD_ADMIN_KEY": "adm",
                "SIBYL_DASHBOARD_ANALYST_KEY": "ana",
                "SIBYL_DASHBOARD_PUBLIC_KEY": "pub",
            },
            clear=True,
        ):
            reload_keys()
            assert resolve_role("adm") == Role.ADMIN
            assert resolve_role("ana") == Role.ANALYST
            assert resolve_role("pub") == Role.PUBLIC
            assert resolve_role("unknown") is None


# ============================================================
# Auth enabled check
# ============================================================


class TestAuthEnabled:
    def test_no_keys(self):
        with patch.dict(os.environ, {}, clear=True):
            reload_keys()
            assert auth_enabled() is False

    def test_with_key(self):
        with patch.dict(
            os.environ,
            {"SIBYL_DASHBOARD_ADMIN_KEY": "key"},
            clear=True,
        ):
            reload_keys()
            assert auth_enabled() is True

    def test_empty_env_var(self):
        with patch.dict(
            os.environ,
            {"SIBYL_DASHBOARD_ADMIN_KEY": ""},
            clear=True,
        ):
            reload_keys()
            assert auth_enabled() is False

    def test_whitespace_only_key(self):
        with patch.dict(
            os.environ,
            {"SIBYL_DASHBOARD_ADMIN_KEY": "   "},
            clear=True,
        ):
            reload_keys()
            assert auth_enabled() is False


# ============================================================
# FastAPI integration
# ============================================================


class TestRequireRole:
    """Test require_role via a real FastAPI test client."""

    fastapi = pytest.importorskip("fastapi")
    starlette = pytest.importorskip("starlette")

    @pytest.fixture()
    def _keys_configured(self):
        with patch.dict(
            os.environ,
            {
                "SIBYL_DASHBOARD_ADMIN_KEY": "admin-key",
                "SIBYL_DASHBOARD_ANALYST_KEY": "analyst-key",
                "SIBYL_DASHBOARD_PUBLIC_KEY": "public-key",
            },
            clear=True,
        ):
            reload_keys()
            yield
        reload_keys()

    @pytest.fixture()
    def _no_keys(self):
        with patch.dict(
            os.environ, {"SIBYL_AUTH_DISABLED": "1"}, clear=True
        ):
            reload_keys()
            yield
        reload_keys()

    @pytest.fixture()
    def app(self):
        from fastapi import FastAPI

        from sibyl.monitoring.auth import require_role

        app = FastAPI()

        @app.get("/public")
        async def public_ep(_role: Role = require_role(Role.PUBLIC)):
            return {"role": _role.name}

        @app.get("/analyst")
        async def analyst_ep(_role: Role = require_role(Role.ANALYST)):
            return {"role": _role.name}

        @app.get("/admin")
        async def admin_ep(_role: Role = require_role(Role.ADMIN)):
            return {"role": _role.name}

        return app

    @pytest.fixture()
    def client(self, app):
        from starlette.testclient import TestClient

        return TestClient(app)

    def test_no_auth_configured_allows_all(self, _no_keys, client):
        resp = client.get("/admin")
        assert resp.status_code == 200
        assert resp.json()["role"] == "ADMIN"

    def test_no_auth_configured_public(self, _no_keys, client):
        resp = client.get("/public")
        assert resp.status_code == 200

    @pytest.mark.usefixtures("_keys_configured")
    def test_admin_key_accesses_admin(self, client):
        resp = client.get("/admin", headers={"X-API-Key": "admin-key"})
        assert resp.status_code == 200
        assert resp.json()["role"] == "ADMIN"

    @pytest.mark.usefixtures("_keys_configured")
    def test_admin_key_accesses_analyst(self, client):
        resp = client.get("/analyst", headers={"X-API-Key": "admin-key"})
        assert resp.status_code == 200

    @pytest.mark.usefixtures("_keys_configured")
    def test_admin_key_accesses_public(self, client):
        resp = client.get("/public", headers={"X-API-Key": "admin-key"})
        assert resp.status_code == 200

    @pytest.mark.usefixtures("_keys_configured")
    def test_analyst_key_accesses_analyst(self, client):
        resp = client.get("/analyst", headers={"X-API-Key": "analyst-key"})
        assert resp.status_code == 200

    @pytest.mark.usefixtures("_keys_configured")
    def test_analyst_key_denied_admin(self, client):
        resp = client.get("/admin", headers={"X-API-Key": "analyst-key"})
        assert resp.status_code == 403

    @pytest.mark.usefixtures("_keys_configured")
    def test_public_key_denied_analyst(self, client):
        resp = client.get("/analyst", headers={"X-API-Key": "public-key"})
        assert resp.status_code == 403

    @pytest.mark.usefixtures("_keys_configured")
    def test_public_key_accesses_public(self, client):
        resp = client.get("/public", headers={"X-API-Key": "public-key"})
        assert resp.status_code == 200

    @pytest.mark.usefixtures("_keys_configured")
    def test_no_key_returns_401(self, client):
        resp = client.get("/analyst")
        assert resp.status_code == 401

    @pytest.mark.usefixtures("_keys_configured")
    def test_wrong_key_returns_401(self, client):
        resp = client.get("/analyst", headers={"X-API-Key": "wrong"})
        assert resp.status_code == 401

    @pytest.mark.usefixtures("_keys_configured")
    def test_403_detail(self, client):
        resp = client.get("/admin", headers={"X-API-Key": "analyst-key"})
        assert "Insufficient permissions" in resp.json()["detail"]

    @pytest.mark.usefixtures("_keys_configured")
    def test_401_detail(self, client):
        resp = client.get("/admin", headers={"X-API-Key": "bad"})
        assert "Invalid or missing" in resp.json()["detail"]
