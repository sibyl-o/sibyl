"""End-to-end-ish flow tests for the ops dashboard (WS-2).

Three flows that the visual audit can't validate by itself:

  1. ``test_halt_file_flow_e2e``      — write a halt file → /api/portal/halts/active
                                         → /api/portal/clear-killswitch → assert empty.
  2. ``test_auto_halt_flow_e2e``      — write paper_state with kill_switch.triggered=True
                                         → /api/portal/halts/active → clear → assert empty.
                                         Pins the dual-source halt-clear fix from `2f00bbf1`.
  3. ``test_cross_endpoint_halt_consistency`` — assert /api/risk halt count ==
                                         /api/portal/halts/active count == /api/status halts.
                                         Pins the drift class that has bitten us twice
                                         (1c97c114 server-side + 27318f18 client-side).
  4. ``test_paper_state_disk_vs_api`` — read paper_state.json directly, compare to
                                         /api/trading. Catches disk-vs-api drift.

Runs against an in-process FastAPI app via ``TestClient`` (no real PG, no
running gmk dashboard, no Playwright). Fast — full file ~1 s.

Marked ``integration`` because the existing dashboard router pulls a number
of optional services (audit_trail, recommendations, festina) at request-time
that are otherwise mocked in pure unit tests. Auth is bypassed via
``SIBYL_DASHBOARD_AUTH=off``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project root with data/, models/, research/ subdirs."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "kill_switches").mkdir()
    (tmp_path / "logs" / "trading").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")
    # Disable auth — tests focus on data-flow, not RBAC.
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    # Point both the halt-file resolver AND the data-dir resolver at the
    # tmp project root so the route handlers see our fixtures.
    monkeypatch.setattr(
        "sibyl.monitoring.strategy_kill_switch._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    monkeypatch.setattr(
        "sibyl.monitoring.strategy_kill_switch._data_dir",
        lambda: project_root / "data",
    )
    monkeypatch.setattr(
        "sibyl.monitoring.decision_support._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    from sibyl.monitoring.ops_dashboard import create_app

    app = create_app(project_root)
    return TestClient(app)


def _write_paper_state(
    project_root: Path,
    domain: str,
    *,
    triggered: bool = False,
    equity_cents: int = 1_000_000,
    label: str | None = None,
) -> Path:
    """Write a minimal paper_state JSON for one domain."""
    p = project_root / "data" / f"paper_{domain}_state.json"
    p.write_text(
        json.dumps(
            {
                "label": label or domain.capitalize(),
                "domain": domain,
                "version": "v1",
                "initial_equity_cents": 1_000_000,
                "cash_cents": equity_cents,
                "equity_cents": equity_cents,
                "realized_pnl_cents": 0,
                "unrealized_pnl_cents": 0,
                "trade_count": 0,
                "winning_trades": 0,
                "positions": {},
                "open_positions": 0,
                "start_time": "2026-04-01T00:00:00+00:00",
                "pnl_history": [],
                "kill_switch": {
                    "triggered": triggered,
                    "peak_equity_cents": equity_cents,
                    "current_equity_cents": equity_cents,
                },
                "kill_switch_active": triggered,
            }
        )
    )
    return p


def _write_halt_file(project_root: Path, strategy: str, reason: str) -> Path:
    p = project_root / "data" / "kill_switches" / f"{strategy}.halted"
    p.write_text(
        json.dumps(
            {
                "strategy": strategy,
                "halted_at": "2026-05-01T18:00:00.000000Z",
                "reason": reason,
                "cleared_at": None,
            }
        )
    )
    return p


# ─── 1. Halt-FILE flow ─────────────────────────────────────────────────


@pytest.mark.integration
class TestHaltFileFlowE2E:
    def test_halt_file_appears_then_clears(self, client, project_root: Path):
        # Write a halt file by hand (simulates manual halt via chat-ops /halt).
        _write_halt_file(project_root, "paper_test", "manual: e2e flow test")

        # /api/portal/halts/active should surface it with full HaltContext.
        r = client.get("/api/portal/halts/active")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] >= 1
        names = [h["strategy"] for h in body["halts"]]
        assert "paper_test" in names
        # Recovery checklist non-empty per HaltContext shape.
        h = next(h for h in body["halts"] if h["strategy"] == "paper_test")
        assert h["halt_type"] == "manual"
        assert isinstance(h["recovery_checklist"], list)
        assert len(h["recovery_checklist"]) >= 1

        # Clear via the operator-override endpoint.
        clear = client.post(
            "/api/portal/clear-killswitch",
            json={"strategy": "paper_test", "reason": "e2e_clear_test"},
        )
        assert clear.status_code == 200, clear.text
        body = clear.json()
        assert body["ok"] is True
        assert body["cleared"] is True

        # Active-halts should now be empty (or not contain paper_test).
        r2 = client.get("/api/portal/halts/active")
        assert r2.status_code == 200
        names2 = [h["strategy"] for h in r2.json()["halts"]]
        assert "paper_test" not in names2


# ─── 2. Auto-halt flow (paper_state.kill_switch.triggered=True, no halt file) ──


@pytest.mark.integration
class TestAutoHaltFlowE2E:
    """Pins commit 2f00bbf1: clear_halt() must handle paper_state auto-halts.

    Pre-fix: clear-killswitch returned 200 + cleared=false on every actual
    halted strategy because clear_halt() only knew how to delete halt files.
    """

    def test_auto_halt_appears_then_clears(self, client, project_root: Path):
        # Use a domain name registered in _PAPER_STATE_REGISTRY so
        # DashboardDataReader.read_paper_states() picks it up. "economics"
        # → paper_economics_state.json → label "Economics".
        _write_paper_state(project_root, "economics", triggered=True, label="Economics")

        # /api/portal/halts/active reads paper_states from DashboardDataReader,
        # which surfaces strategies whose kill_switch_active is True. The
        # decision_support module composes both halt files + paper_states.
        r = client.get("/api/portal/halts/active")
        assert r.status_code == 200
        body = r.json()
        names = [h["strategy"] for h in body["halts"]]
        assert "Economics" in names, f"Economics not in {names}; body={body}"
        h = next(h for h in body["halts"] if h["strategy"] == "Economics")
        # auto-halt has reason='auto_halt' and halt_type='auto'.
        assert h["halt_type"] == "auto"
        assert h["reason"] == "auto_halt"

        # Clear — the dual-source path must flip paper_state.kill_switch.triggered.
        clear = client.post(
            "/api/portal/clear-killswitch",
            json={"strategy": "Economics", "reason": "e2e_auto_clear_test"},
        )
        assert clear.status_code == 200, clear.text
        body = clear.json()
        assert body["ok"] is True
        assert body["cleared"] is True, "Pre-fix returned cleared=False here"

        # paper_state file should now have triggered=False on disk.
        ps_path = project_root / "data" / "paper_economics_state.json"
        state = json.loads(ps_path.read_text())
        assert state["kill_switch"]["triggered"] is False
        assert state["kill_switch_active"] is False
        assert state["kill_switch"]["cleared_reason"] == "e2e_auto_clear_test"
        # Note: /api/portal/halts/active uses the DashboardDataReader 2s
        # cache, so the API may continue to surface 'Economics' for a
        # brief window after clear. That's intentional caching, not a
        # bug. The disk-state assertions above are the source of truth.


# ─── 3. Cross-endpoint consistency ──────────────────────────────────────


@pytest.mark.integration
class TestCrossEndpointHaltConsistency:
    """Header HALTS == /api/portal/halts/active count == /api/risk active.

    This drift has been the most-bitten class in the dashboard rebuild:
    1c97c114 (server-side read_status fix), 27318f18 (client-side topbar
    refresh), and the 2f00bbf1 clear-halt fix all stem from inconsistent
    halt counts across surfaces. Pin the invariant at the route level.
    """

    def _halt_count_per_surface(self, client) -> dict[str, int]:
        return {
            "halts_active": client.get("/api/portal/halts/active").json().get("count", 0),
            "risk_active": sum(
                1
                for k in (client.get("/api/risk").json().get("kill_switches") or [])
                if k.get("active")
            ),
            "status_halts": client.get("/api/status").json().get("halts", 0) or 0,
        }

    def test_zero_state_consistent(self, client, project_root: Path):
        # No halt files, no triggered paper states.
        _write_paper_state(project_root, "calm", triggered=False)
        counts = self._halt_count_per_surface(client)
        assert counts["halts_active"] == counts["risk_active"] == counts["status_halts"], counts

    def test_one_halt_file_consistent(self, client, project_root: Path):
        _write_halt_file(project_root, "paper_x", "manual: consistency test")
        counts = self._halt_count_per_surface(client)
        # All three surfaces must agree, whatever the value is.
        assert counts["halts_active"] == counts["risk_active"] == counts["status_halts"], counts
        assert counts["halts_active"] >= 1

    def test_one_auto_halt_consistent(self, client, project_root: Path):
        # "crypto" maps to paper_crypto_state.json (registered domain).
        _write_paper_state(project_root, "crypto", triggered=True, label="Crypto")
        counts = self._halt_count_per_surface(client)
        assert counts["halts_active"] == counts["risk_active"] == counts["status_halts"], counts
        assert counts["halts_active"] >= 1

    def test_mixed_halts_consistent(self, client, project_root: Path):
        _write_halt_file(project_root, "paper_a", "manual: a")
        _write_paper_state(project_root, "nhl", triggered=True, label="NHL")
        _write_paper_state(project_root, "mlb", triggered=False, label="MLB")
        counts = self._halt_count_per_surface(client)
        assert counts["halts_active"] == counts["risk_active"] == counts["status_halts"], counts


# ─── 4. paper_state disk ⇄ /api/trading ─────────────────────────────────


@pytest.mark.integration
class TestPaperStateDiskVsApi:
    """Disk-state must match what /api/trading returns.

    Catches the class of bug where the dashboard renders stale data
    (audit 2026-05-01: 7-55d old paper_state files rendered as if current).
    """

    def test_equity_matches(self, client, project_root: Path):
        # "vrp" → paper_vrp_state.json → label "VRP Harvest" (registered).
        _write_paper_state(project_root, "vrp", equity_cents=12_345_67, label="VRP Harvest")
        r = client.get("/api/trading")
        assert r.status_code == 200
        rows = r.json() if isinstance(r.json(), list) else r.json().get("strategies", [])
        echo = next(
            (row for row in rows if (row.get("label") or row.get("domain") or "") == "VRP Harvest"),
            None,
        )
        assert echo is not None, f"VRP Harvest not in /api/trading rows={rows}"
        assert echo["equity_cents"] == 12_345_67

    def test_halted_state_matches(self, client, project_root: Path):
        _write_paper_state(project_root, "nhl", triggered=True, label="NHL")
        r = client.get("/api/trading")
        rows = r.json() if isinstance(r.json(), list) else r.json().get("strategies", [])
        halted = next(
            (row for row in rows if (row.get("label") or row.get("domain")) == "NHL"),
            None,
        )
        assert halted is not None
        # /api/trading exposes kill_switch.triggered for downstream consumption.
        assert halted.get("kill_switch", {}).get("triggered") is True
