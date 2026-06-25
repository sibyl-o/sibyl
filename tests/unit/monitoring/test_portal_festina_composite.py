"""Tests for the A2 ``/api/portal/festina`` composer.

The composer folds the two Festina-page boot reads the page actually
consumes (``details``, ``shadow_pnl``) into one round-trip. A worklist
section is intentionally *not* part of the composite — the festina page
has no worklist panel, and assembling it would diff an order plan against
live Public.com holdings (broker I/O) the page never reads; the standalone
``/api/portal/festina/worklist`` route serves the Recommended-Actions page
instead. Each sub-section is best-effort — failure in one degrades that
section's value to an ``error`` key while the rest of the response still
renders. The tests below pin:

1. Happy path — the composed response has every section present and the
   degraded-but-not-crashed shape (200, every key, no top-level error).
2. Each sub-section soft-fails to an error key without taking the whole
   endpoint down (siblings stay intact).

The tests opt out of bearer-middleware auth + PG via the same fixture
pattern as ``test_portal_tomorrow.py``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "models").mkdir()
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
    from sibyl.monitoring.portal_routes import (
        _reset_halt_rate_limit,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_halt_rate_limit()
    app = create_app(project_root)
    return TestClient(app)


_SECTIONS = ("details", "shadow_pnl")


# ─────────────────────────────────────────────────────────────────────
# Clean stand-in so a section that is NOT under test succeeds (the test
# env has no PG, so the live shadow_pnl producer would set its own error
# and muddy the isolation check).
# ─────────────────────────────────────────────────────────────────────


def _ok_shadow_pnl(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return {
        "horizon_days": 90,
        "benchmark": "SPY",
        "series": [],
        "net_series": [],
        "cumulative_excess_cents": 0,
        "cumulative_net_cents": 0,
        "cost_drag_pct": 0.0,
        "profitable": None,
        "n_rows": 0,
    }


def _patch_clean_siblings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make shadow_pnl succeed; details degrades to empty (its inner
    PG/weights reads are self-catching) so isolation tests can target one
    producer without DB-absence noise."""
    monkeypatch.setattr("sibyl.monitoring.portal_routes._read_festina_shadow_pnl", _ok_shadow_pnl)


# ─────────────────────────────────────────────────────────────────────
# Happy path
# ─────────────────────────────────────────────────────────────────────


class TestFestinaComposerHappy:
    def test_returns_all_sections_present(self, client):
        """Both sections + generated_at present; never 500s.

        With ``_try_pg`` stubbed to ``None`` the live producers degrade
        gracefully (empty PG reads), but every section key must still be
        present and the call must return 200. The composite deliberately
        carries no worklist section.
        """
        r = client.get("/api/portal/festina")
        assert r.status_code == 200
        data = r.json()

        assert "generated_at" in data
        for k in _SECTIONS:
            assert k in data, f"missing section: {k}"
            assert isinstance(data[k], dict), f"section not a dict: {k}"

        # Details carries its pre-keyed empty shape even with no PG.
        assert "verdict_distribution" in data["details"]
        assert "top_holds" in data["details"]
        # Shadow-pnl carries its series scaffold.
        assert "series" in data["shadow_pnl"]
        assert "horizon_days" in data["shadow_pnl"]
        # No worklist section — the page never consumes it.
        assert "worklist" not in data


# ─────────────────────────────────────────────────────────────────────
# Soft-fail per section
# ─────────────────────────────────────────────────────────────────────


class TestFestinaComposerSoftFail:
    """Patching ONE producer to raise leaves only THAT section in error."""

    @staticmethod
    def _has_error(section: dict[str, Any]) -> bool:
        # Sections surface a top-level ``error`` string on soft-failure.
        return bool(section.get("error")) or bool(section.get("errors"))

    def _assert_only(self, data: dict[str, Any], *clean: str, errored: str) -> None:
        for sec in _SECTIONS:
            assert sec in data, f"missing section: {sec}"
        assert self._has_error(data[errored]), f"expected error on {errored}"
        for sec in clean:
            assert not self._has_error(data[sec]), f"sibling {sec} should be intact"

    def test_details_failure_isolated(self, client, monkeypatch):
        # Sibling clean; only the details PG helper raises. The whole
        # details section is wrapped, so it degrades to an error key.
        _patch_clean_siblings(monkeypatch)

        def _boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("details PG exploded")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._festina_details_pg_queries", _boom)

        r = client.get("/api/portal/festina")
        assert r.status_code == 200
        data = r.json()
        self._assert_only(data, "shadow_pnl", errored="details")

    def test_shadow_pnl_failure_isolated(self, client, monkeypatch):
        # Details self-catches its PG misses to an empty (no-error) shape;
        # only shadow_pnl raises.
        def _boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("shadow-pnl read exploded")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._read_festina_shadow_pnl", _boom)

        r = client.get("/api/portal/festina")
        assert r.status_code == 200
        data = r.json()
        self._assert_only(data, "details", errored="shadow_pnl")
