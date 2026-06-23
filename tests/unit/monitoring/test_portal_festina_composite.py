"""Tests for the A2 ``/api/portal/festina`` composer.

The composer folds the three Festina-page boot reads (``details``,
``shadow_pnl``, ``worklist``) into one round-trip. Each sub-section is
best-effort — failure in one degrades that section's value to an
``error`` key while the rest of the response still renders. The tests
below pin:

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


_SECTIONS = ("details", "shadow_pnl", "worklist")


# ─────────────────────────────────────────────────────────────────────
# Clean stand-ins so a section that is NOT under test succeeds (the test
# env has no PG, so the live shadow_pnl/worklist producers would set
# their own error and muddy the isolation check).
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


class _OkWorklistReader:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def assemble(self, *args: Any, **kwargs: Any) -> Any:
        return self

    def to_dict(self) -> dict[str, Any]:
        return {"header": {}, "rows": [], "errors": {}, "generated_at": ""}


def _patch_clean_siblings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make shadow_pnl + worklist succeed; details degrades to empty
    (its inner PG/weights reads are self-catching) so isolation tests can
    target one producer without DB-absence noise."""
    monkeypatch.setattr("sibyl.monitoring.portal_routes._read_festina_shadow_pnl", _ok_shadow_pnl)
    monkeypatch.setattr("sibyl.monitoring.recommendations_panel.WorklistReader", _OkWorklistReader)


# ─────────────────────────────────────────────────────────────────────
# Happy path
# ─────────────────────────────────────────────────────────────────────


class TestFestinaComposerHappy:
    def test_returns_all_sections_present(self, client):
        """All three sections + generated_at present; never 500s.

        With ``_try_pg`` stubbed to ``None`` the live producers degrade
        gracefully (empty PG reads, no worklist ledger), but every
        section key must still be present and the call must return 200.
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
        # Worklist carries its rows scaffold.
        assert "rows" in data["worklist"]


# ─────────────────────────────────────────────────────────────────────
# Soft-fail per section
# ─────────────────────────────────────────────────────────────────────


class TestFestinaComposerSoftFail:
    """Patching ONE producer to raise leaves only THAT section in error."""

    @staticmethod
    def _has_error(section: dict[str, Any]) -> bool:
        # Most sections surface a top-level ``error`` string; the worklist
        # section preserves the standalone route's ``errors.fatal`` shape.
        return bool(section.get("error")) or bool(section.get("errors"))

    def _assert_only(self, data: dict[str, Any], *clean: str, errored: str) -> None:
        for sec in _SECTIONS:
            assert sec in data, f"missing section: {sec}"
        assert self._has_error(data[errored]), f"expected error on {errored}"
        for sec in clean:
            assert not self._has_error(data[sec]), f"sibling {sec} should be intact"

    def test_details_failure_isolated(self, client, monkeypatch):
        # Siblings clean; only the details PG helper raises. The whole
        # details section is wrapped, so it degrades to an error key.
        _patch_clean_siblings(monkeypatch)

        def _boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("details PG exploded")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._festina_details_pg_queries", _boom)

        r = client.get("/api/portal/festina")
        assert r.status_code == 200
        data = r.json()
        self._assert_only(data, "shadow_pnl", "worklist", errored="details")

    def test_shadow_pnl_failure_isolated(self, client, monkeypatch):
        # Worklist clean; details self-catches its PG misses to an empty
        # (no-error) shape; only shadow_pnl raises.
        monkeypatch.setattr(
            "sibyl.monitoring.recommendations_panel.WorklistReader", _OkWorklistReader
        )

        def _boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("shadow-pnl read exploded")

        monkeypatch.setattr("sibyl.monitoring.portal_routes._read_festina_shadow_pnl", _boom)

        r = client.get("/api/portal/festina")
        assert r.status_code == 200
        data = r.json()
        self._assert_only(data, "details", "worklist", errored="shadow_pnl")

    def test_worklist_failure_isolated(self, client, monkeypatch):
        # Shadow-pnl clean; details self-catches; only worklist raises.
        monkeypatch.setattr(
            "sibyl.monitoring.portal_routes._read_festina_shadow_pnl", _ok_shadow_pnl
        )

        class _BoomReader:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                raise RuntimeError("worklist assemble exploded")

        monkeypatch.setattr("sibyl.monitoring.recommendations_panel.WorklistReader", _BoomReader)

        r = client.get("/api/portal/festina")
        assert r.status_code == 200
        data = r.json()
        self._assert_only(data, "details", "shadow_pnl", errored="worklist")
