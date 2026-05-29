"""Tests for the Batch 3b dashboard endpoints.

Covers two new endpoints surfacing OCaml DX values that previously
appeared on the dashboard only via freshness sidecars:

- ``/api/portal/dx-live`` — vol regime + top contract edges
- ``/api/portal/festina/ocaml-outputs`` — vol_term + vrp + stress_headroom

Both are server-side JSON parsers over IPC files. Tests exercise the
three observable states each section soft-fails to: ``ok`` /
``missing`` / ``corrupt``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

# ───────────────────── fixtures ──────────────────────


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    (tmp_path / "data" / "festina").mkdir(parents=True)
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def ipc_dir(tmp_path: Path) -> Path:
    """Substitute IPC dir under tmp_path. The dx-live endpoint reads
    from ``IPC_BASE_DIR`` (constants module), so we patch the env var
    that drives it and then re-import — but the constants module
    captures it at import time. Cleaner path: just write fixture files
    to the absolute ``IPC_BASE_DIR`` for the test process (each test
    cleans up its own keys) — but that pollutes /tmp/sibyl-dx/.
    Instead, monkeypatch ``IPC_BASE_DIR`` directly via the
    ``portal_routes`` module's imported handle in the test below.
    """
    ipc = tmp_path / "ipc"
    ipc.mkdir()
    return ipc


@pytest.fixture()
def client(project_root: Path, ipc_dir: Path, monkeypatch: pytest.MonkeyPatch):
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    # Patch IPC_BASE_DIR everywhere the dx-live endpoint imports it.
    monkeypatch.setattr("sibyl.constants.IPC_BASE_DIR", str(ipc_dir))

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app

    app = create_app(project_root)
    return TestClient(app)


# ───────────────────── /api/portal/dx-live ──────────────────────


class TestDxLive:
    def test_both_files_missing(self, client) -> None:
        resp = client.get("/api/portal/dx-live")
        assert resp.status_code == 200
        body = resp.json()
        assert body["vol_regime"]["status"] == "missing"
        assert body["contract_edges"]["status"] == "missing"
        assert body["contract_edges"]["top"] == []
        assert body["contract_edges"]["total"] == 0

    def test_vol_regime_present(self, client, ipc_dir: Path) -> None:
        (ipc_dir / "vol_regime.json").write_text(
            json.dumps(
                {
                    "regime": "elevated",
                    "classification": "high",
                    "computed_at": "2026-05-25T12:00:00Z",
                }
            )
        )
        resp = client.get("/api/portal/dx-live")
        body = resp.json()
        assert body["vol_regime"]["status"] == "ok"
        assert body["vol_regime"]["regime"] == "elevated"
        assert body["vol_regime"]["age_s"] is not None

    def test_contract_edges_list_shape_sorts_top_5(self, client, ipc_dir: Path) -> None:
        # 7 edges with mixed sign; top should be by |edge_cents| desc.
        edges = [
            {"contract_id": "A", "domain": "crypto", "edge_cents": 5},
            {"contract_id": "B", "domain": "crypto", "edge_cents": -42},
            {"contract_id": "C", "domain": "equities", "edge_cents": 30},
            {"contract_id": "D", "domain": "mlb", "edge_cents": -17},
            {"contract_id": "E", "domain": "nfl", "edge_cents": 8},
            {"contract_id": "F", "domain": "nhl", "edge_cents": -1},
            {"contract_id": "G", "domain": "weather", "edge_cents": 22},
        ]
        (ipc_dir / "contract_edges.json").write_text(json.dumps({"edges": edges}))
        resp = client.get("/api/portal/dx-live")
        body = resp.json()
        top = body["contract_edges"]["top"]
        assert len(top) == 5
        # |edge_cents| order: B 42, C 30, G 22, D 17, E 8
        assert [e["contract_id"] for e in top] == ["B", "C", "G", "D", "E"]
        assert body["contract_edges"]["total"] == 7

    def test_contract_edges_per_domain_dict_shape(self, client, ipc_dir: Path) -> None:
        """Per-domain payload (alternate writer shape) is flattened with
        the domain backfilled per entry.
        """
        per_domain = {
            "crypto": [
                {"contract_id": "X", "edge_cents": 25},
            ],
            "equities": [
                {"contract_id": "Y", "edge_cents": 11},
            ],
        }
        (ipc_dir / "contract_edges.json").write_text(json.dumps({"edges": per_domain}))
        resp = client.get("/api/portal/dx-live")
        body = resp.json()
        top = body["contract_edges"]["top"]
        assert len(top) == 2
        assert {e["domain"] for e in top} == {"crypto", "equities"}

    def test_contract_edges_net_edge_cents_alias(self, client, ipc_dir: Path) -> None:
        """The IPC writer emits net_edge_cents/gross_edge_cents, not a flat
        edge_cents. The endpoint must alias edge_cents (preferring net) so
        edges sort + render instead of every entry reading 0."""
        edges = [
            {"contract_id": "A", "domain": "crypto", "net_edge_cents": 12, "gross_edge_cents": 20},
            {
                "contract_id": "B",
                "domain": "crypto",
                "net_edge_cents": -40,
                "gross_edge_cents": -50,
            },
            {
                "contract_id": "C",
                "domain": "equities",
                "net_edge_cents": 25,
                "gross_edge_cents": 33,
            },
        ]
        (ipc_dir / "contract_edges.json").write_text(json.dumps({"edges": edges}))
        body = client.get("/api/portal/dx-live").json()
        top = body["contract_edges"]["top"]
        # All entries gained an edge_cents alias from net_edge_cents...
        assert all(e.get("edge_cents") is not None for e in top)
        # ...and sort by |edge_cents| desc: B 40, C 25, A 12 (not all-zero).
        assert [e["contract_id"] for e in top] == ["B", "C", "A"]
        assert top[0]["edge_cents"] == -40

    def test_corrupt_json_reports_status(self, client, ipc_dir: Path) -> None:
        (ipc_dir / "vol_regime.json").write_text("{not json")
        resp = client.get("/api/portal/dx-live")
        body = resp.json()
        assert body["vol_regime"]["status"] == "corrupt"


# ───────────────────── /api/portal/festina/ocaml-outputs ──────────────────────


class TestFestinaOcamlOutputs:
    def test_all_missing(self, client) -> None:
        resp = client.get("/api/portal/festina/ocaml-outputs")
        assert resp.status_code == 200
        body = resp.json()
        for key in ("vol_term", "vrp", "stress_headroom"):
            assert body[key]["status"] == "missing"

    def test_value_key_canonical(self, client, project_root: Path) -> None:
        (project_root / "data" / "festina" / "vol_term.json").write_text(
            json.dumps({"value": 0.0123, "computed_at": "2026-05-25T12:00:00Z"})
        )
        resp = client.get("/api/portal/festina/ocaml-outputs")
        body = resp.json()
        assert body["vol_term"]["status"] == "ok"
        assert body["vol_term"]["value"] == pytest.approx(0.0123)
        assert body["vol_term"]["age_s"] is not None

    def test_legacy_named_key_fallback(self, client, project_root: Path) -> None:
        """Older festina_writer.ml versions wrote ``{"vrp": 0.05}``
        (named key) instead of the canonical ``{"value": 0.05}``.
        Both shapes must parse so a writer upgrade can roll without
        a dashboard outage window.
        """
        (project_root / "data" / "festina" / "vrp.json").write_text(json.dumps({"vrp": 0.05}))
        resp = client.get("/api/portal/festina/ocaml-outputs")
        body = resp.json()
        assert body["vrp"]["status"] == "ok"
        assert body["vrp"]["value"] == pytest.approx(0.05)

    def test_corrupt_json_reports_status(self, client, project_root: Path) -> None:
        (project_root / "data" / "festina" / "stress_headroom.json").write_text("garbage")
        resp = client.get("/api/portal/festina/ocaml-outputs")
        body = resp.json()
        assert body["stress_headroom"]["status"] == "corrupt"

    def test_reads_shadow_dir_when_present(self, client, project_root: Path) -> None:
        """2026-05-28: FESTINA_OCAML_MODE=--shadow writes to
        data/festina_shadow/. The endpoint must read it (production path
        data/festina/ would be empty in shadow mode → false 'missing').
        """
        shadow = project_root / "data" / "festina_shadow"
        shadow.mkdir(parents=True, exist_ok=True)
        (shadow / "vol_term.json").write_text(
            json.dumps({"value": 0.042, "computed_at": "2026-05-28T02:30:00Z"})
        )
        resp = client.get("/api/portal/festina/ocaml-outputs")
        body = resp.json()
        assert body["vol_term"]["status"] == "ok"
        assert body["vol_term"]["value"] == pytest.approx(0.042)

    def test_shadow_takes_precedence_over_prod(self, client, project_root: Path) -> None:
        shadow = project_root / "data" / "festina_shadow"
        shadow.mkdir(parents=True, exist_ok=True)
        (shadow / "vrp.json").write_text(json.dumps({"value": 0.11}))
        (project_root / "data" / "festina" / "vrp.json").write_text(json.dumps({"value": 0.99}))
        resp = client.get("/api/portal/festina/ocaml-outputs")
        body = resp.json()
        assert body["vrp"]["status"] == "ok"
        assert body["vrp"]["value"] == pytest.approx(0.11)  # shadow wins

    def test_falls_back_to_prod_when_no_shadow(self, client, project_root: Path) -> None:
        # No festina_shadow dir at all → production path used (post-promotion
        # --live behavior). Covered implicitly by test_value_key_canonical but
        # pinned explicitly here for the resolver contract.
        (project_root / "data" / "festina" / "stress_headroom.json").write_text(
            json.dumps({"value": 0.07})
        )
        resp = client.get("/api/portal/festina/ocaml-outputs")
        body = resp.json()
        assert body["stress_headroom"]["status"] == "ok"
        assert body["stress_headroom"]["value"] == pytest.approx(0.07)


class TestDxStrategies:
    """/api/portal/dx-strategies NAV fallback for OCaml checkpoints."""

    def test_total_equity_cents_populates_nav(self, client, project_root: Path) -> None:
        # OCaml DX paper checkpoints store NAV as `total_equity_cents`, not
        # nav_cents/balance_cents/equity_cents. The endpoint must read it so
        # the panel's NAV column isn't blank.
        ckpt = {
            "total_equity_cents": 987654,
            "positions": [{"contract_id": "ETH"}],
            "realized_pnl_cents": 100,
            "unrealized_pnl_cents": -50,
        }
        (project_root / "data" / "dx_paper_alpaca_checkpoint.json").write_text(json.dumps(ckpt))
        body = client.get("/api/portal/dx-strategies").json()
        assert body["count"] == 1
        s = body["strategies"][0]
        assert s["nav_cents"] == 987654
        assert s["n_positions"] == 1

    def test_nav_cents_still_preferred(self, client, project_root: Path) -> None:
        # Explicit nav_cents wins over total_equity_cents (fallback order).
        ckpt = {"nav_cents": 111, "total_equity_cents": 999, "positions": []}
        (project_root / "data" / "dx_paper_x_checkpoint.json").write_text(json.dumps(ckpt))
        body = client.get("/api/portal/dx-strategies").json()
        assert body["strategies"][0]["nav_cents"] == 111
