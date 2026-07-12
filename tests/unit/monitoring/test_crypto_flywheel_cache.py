"""The /api/portal/crypto-flywheel endpoint memoises its ~30s scorer.

``compute_flywheel_status`` iterates two JSONL ledgers + runs the tournament
scorer (~30s of blocking CPU). Before the fix it ran inline on the event loop on
every pulse-page load, freezing the whole single-threaded dashboard. The fix
runs it in a worker thread behind a 5-min ``SingleFlightTTL``; these tests pin
that a repeat call is served from cache and a transient failure is NOT cached.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "audit").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "data" / "recommendations").mkdir()
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app

    return TestClient(create_app(project_root))


class _FakeStatus:
    def to_dict(self) -> dict[str, Any]:
        return {"domain": "crypto", "challengers": [], "ok": True}


def test_crypto_flywheel_is_cached(client, monkeypatch: pytest.MonkeyPatch):
    """A repeat call is served from the 5-min cache — the ~30s scorer runs once."""
    calls = {"n": 0}

    def _fake(model_ids, as_of):  # noqa: ANN001 — matches compute_flywheel_status kwargs
        calls["n"] += 1
        return _FakeStatus()

    monkeypatch.setattr("sibyl.domains.crypto.flywheel_status.compute_flywheel_status", _fake)

    r1 = client.get("/api/portal/crypto-flywheel")
    assert r1.status_code == 200 and r1.json().get("ok") is True
    # The freshness stamp lets the widget show the snapshot's age rather than
    # implying a real-time read of a value that can be up to 5 min cached.
    assert r1.json().get("generated_at"), "response carries a generated_at freshness stamp"
    r2 = client.get("/api/portal/crypto-flywheel")
    assert r2.status_code == 200 and r2.json().get("ok") is True
    assert calls["n"] == 1, "the expensive scorer must run once, then serve from cache"


def test_crypto_flywheel_error_is_not_cached(client, monkeypatch: pytest.MonkeyPatch):
    """A transient compute failure must NOT be cached — the next call retries."""
    calls = {"n": 0}

    def _flaky(model_ids, as_of):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient scorer blip")
        return _FakeStatus()

    monkeypatch.setattr("sibyl.domains.crypto.flywheel_status.compute_flywheel_status", _flaky)

    r1 = client.get("/api/portal/crypto-flywheel")
    assert r1.status_code == 200 and r1.json().get("error"), "soft-fail surfaced"
    r2 = client.get("/api/portal/crypto-flywheel")
    assert r2.status_code == 200 and r2.json().get("ok") is True
    assert calls["n"] == 2, "error was not cached; the retry recomputed and succeeded"
