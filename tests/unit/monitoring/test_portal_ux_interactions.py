"""Tests for the Phase F-UX-A portal interaction endpoints.

Covers the new ``/api/portal/hover-card`` endpoint, plus shape-checks
across the three supported entity types (strategy / model / ticker).

The browser-side JS components (command palette, recap bar, hover-card
controller, audio cues) are operator-eyeball-tested per the spec — only
the back-end contract is unit-tested here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project tree mirroring test_portal_routes.py setup."""
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "audit").mkdir()
    (tmp_path / "data" / "equities").mkdir()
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

    # Force PG-backed readers off; see test_portal_audit_2026-05-02.py for
    # the rationale (devdb01 bleed-through in unit tests).
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import reset_event_bus

    reset_event_bus()
    app = create_app(project_root)
    return TestClient(app)


def _seed_audit(project_root: Path, rows: list[dict]) -> None:
    path = project_root / "data" / "audit" / "trading_audit.jsonl"
    with path.open("w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


def _seed_models(project_root: Path, rows: list[dict]) -> None:
    """Write a registry JSON file in the canonical ``ModelRegistry`` format
    (dict keyed by ``model_id``). Tests pass list-of-dicts for ergonomics;
    we translate into the on-disk shape ``ModelRegistry._save_json`` writes.
    Audit 2026-05-02 C5 routes hover-card through ``ModelRegistry``, which
    only understands this format.
    """
    path = project_root / "models" / "registry.json"
    out: dict[str, dict] = {}
    for row in rows:
        mid = row.get("model_id")
        if not mid:
            continue
        rest = {k: v for k, v in row.items() if k != "model_id"}
        # Fill required ``ModelEntry`` fields with defaults so
        # ``_dict_to_entry`` doesn't crash on minimal test fixtures.
        rest.setdefault("domain", "test")
        rest.setdefault("version", 1)
        rest.setdefault("path", f"models/{mid}/model.json")
        rest.setdefault("status", "experimental")
        rest.setdefault("trained_at", "2026-01-01T00:00:00Z")
        rest.setdefault("registered_at", "2026-01-01T00:00:00Z")
        rest.setdefault("n_features", 0)
        out[mid] = rest
    path.write_text(json.dumps(out))


def _seed_ticker_snapshot(project_root: Path, payload: dict) -> None:
    path = project_root / "data" / "equities" / "ticker_snapshots.json"
    path.write_text(json.dumps(payload))


# ─────────────────────────────────────────────────────────────────────
# Hover-card endpoint
# ─────────────────────────────────────────────────────────────────────


class TestHoverCardEndpoint:
    """Validate the public contract of GET /api/portal/hover-card."""

    def test_unknown_type_returns_422(self, client):
        # FastAPI validates the regex/pattern → 422 Unprocessable Entity.
        r = client.get("/api/portal/hover-card?type=banana&id=foo")
        assert r.status_code == 422

    def test_missing_id_returns_422(self, client):
        r = client.get("/api/portal/hover-card?type=strategy")
        assert r.status_code == 422

    # -- model ----------------------------------------------------------------

    def test_model_returns_expected_shape(self, client, project_root):
        _seed_models(
            project_root,
            [
                {
                    "model_id": "equities_v7",
                    "status": "production",
                    "domain": "equities",
                    "metrics": {"rank_ic": 0.139, "ic_ir": 1.056},
                    "trained_at": "2026-04-01T12:00:00Z",
                },
                {
                    "model_id": "equities_v8c",
                    "status": "shadow_production",
                    "domain": "equities",
                    "metrics": {"rank_ic": 0.112, "ic_ir": 1.106},
                    "trained_at": "2026-04-23T08:30:00Z",
                },
            ],
        )
        r = client.get("/api/portal/hover-card?type=model&id=equities_v7")
        assert r.status_code == 200
        d = r.json()
        assert d["model_id"] == "equities_v7"
        assert d["status"] == "production"
        assert d["domain"] == "equities"
        assert d["rank_ic"] == pytest.approx(0.139)
        assert d["ic_ir"] == pytest.approx(1.056)
        assert d["last_retrain"] == "2026-04-01T12:00:00Z"

    def test_model_404s_on_unknown_id(self, client, project_root):
        _seed_models(project_root, [{"model_id": "real_model", "status": "production"}])
        r = client.get("/api/portal/hover-card?type=model&id=does_not_exist")
        assert r.status_code == 404
        assert "not found" in (r.json().get("detail") or "").lower()

    def test_model_404s_when_registry_missing(self, client):
        r = client.get("/api/portal/hover-card?type=model&id=anything")
        assert r.status_code == 404

    # Removed test_model_handles_dict_registry_format: it pinned the
    # legacy ``{"models": [...]}`` wrapper that the bespoke hover-card
    # parser used to accept. Audit 2026-05-02 C5 routed hover-card through
    # ``ModelRegistry`` (single source of truth respecting
    # ``SIBYL_REGISTRY_BACKEND``), and the canonical on-disk JSON format
    # is dict-keyed-by-model_id (see ``ModelRegistry._save_json``). The
    # legacy wrapper is no longer a supported input.

    # -- ticker ---------------------------------------------------------------

    def test_ticker_returns_expected_shape(self, client, project_root):
        _seed_ticker_snapshot(
            project_root,
            {"AAPL": {"last_close": 175.32, "day_change_pct": 1.4}},
        )
        r = client.get("/api/portal/hover-card?type=ticker&id=AAPL")
        assert r.status_code == 200
        d = r.json()
        assert d["ticker"] == "AAPL"
        assert d["last_close"] == pytest.approx(175.32)
        assert d["day_change_pct"] == pytest.approx(1.4)
        assert d["sec_alerts_count"] == 0

    def test_ticker_lowercase_id_normalized_to_upper(self, client, project_root):
        _seed_ticker_snapshot(
            project_root,
            {"NVDA": {"last_close": 950.0, "day_change_pct": -0.6}},
        )
        r = client.get("/api/portal/hover-card?type=ticker&id=nvda")
        assert r.status_code == 200
        assert r.json()["ticker"] == "NVDA"

    def test_ticker_counts_sec_alerts(self, client, project_root):
        _seed_ticker_snapshot(
            project_root,
            {"MSFT": {"last_close": 415.0, "day_change_pct": 0.2}},
        )
        _seed_audit(
            project_root,
            [
                {
                    "timestamp": "2026-04-23T10:00:00.000000+00:00",
                    "event_type": "sec_alert",
                    "ticker": "MSFT",
                    "reason": "8-K filed",
                },
                {
                    "timestamp": "2026-04-24T10:00:00.000000+00:00",
                    "event_type": "sec_alert",
                    "ticker": "MSFT",
                    "reason": "10-Q filed",
                },
                {
                    "timestamp": "2026-04-24T11:00:00.000000+00:00",
                    "event_type": "sec_alert",
                    "ticker": "AAPL",
                    "reason": "Form 4",
                },
            ],
        )
        r = client.get("/api/portal/hover-card?type=ticker&id=MSFT")
        assert r.status_code == 200
        d = r.json()
        assert d["sec_alerts_count"] == 2
        assert d["ticker"] == "MSFT"

    def test_ticker_returns_200_with_null_fields_when_unknown(self, client):
        """Audit 2026-05-02 Phase K: changed contract from 404 to 200-with-null
        because every ticker on gmk 404'd (snapshot file doesn't exist there).
        Front-end renders 'no price data' rather than failing the fetch."""
        r = client.get("/api/portal/hover-card?type=ticker&id=ZZZZ")
        assert r.status_code == 200
        body = r.json()
        assert body["ticker"] == "ZZZZ"
        assert body["last_close"] is None
        assert body["sec_alerts_count"] == 0

    def test_ticker_returns_data_when_only_alerts_exist(self, client, project_root):
        _seed_audit(
            project_root,
            [
                {
                    "timestamp": "2026-04-24T10:00:00.000000+00:00",
                    "event_type": "sec_alert",
                    "ticker": "TSLA",
                    "reason": "filing",
                },
            ],
        )
        # No snapshot — but alerts exist, so should return the row.
        r = client.get("/api/portal/hover-card?type=ticker&id=TSLA")
        assert r.status_code == 200
        d = r.json()
        assert d["ticker"] == "TSLA"
        assert d["last_close"] is None
        assert d["day_change_pct"] is None
        assert d["sec_alerts_count"] == 1

    # -- strategy -------------------------------------------------------------

    def test_strategy_returns_data_when_attribution_present(
        self, client, project_root, monkeypatch
    ):
        """Build hover-card from a synthetic attribution rollup."""
        from sibyl.monitoring import portal_routes
        from sibyl.monitoring.strategy_attribution import StrategyPnL

        rollup = StrategyPnL(
            strategy="crypto_baseline",
            n_filled=14,
            realized_7d_cents=12_300,
            total_realized_cents=84_500,
            last_fill_at="2026-04-24T09:32:11.000000Z",
        )

        def _fake_compute(queue=None, **_kwargs):  # type: ignore[no-untyped-def]
            return {"crypto_baseline": rollup}

        # Patch the resolver inside the function module — _hover_strategy
        # imports compute_attribution lazily so monkey-patching the bound
        # name in strategy_attribution suffices.
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_attribution.compute_attribution",
            _fake_compute,
        )
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_kill_switch.is_halted",
            lambda s: False,
        )

        # Sanity: the resolver is mocked → call directly to avoid drift
        out = portal_routes._hover_strategy("crypto_baseline", project_root)
        assert out is not None
        assert out["strategy"] == "crypto_baseline"
        assert out["halted"] is False
        assert out["fills_30d"] == 14
        assert out["day_pnl_usd"] == pytest.approx(123.0)
        assert out["total_realized_usd"] == pytest.approx(845.0)
        assert isinstance(out["sparkline"], list)
        assert "last_fill_at" in out

    def test_strategy_returns_data_for_halted_with_no_attribution(
        self, client, project_root, monkeypatch
    ):
        """Halted strategy with no fills should still produce a card."""
        from sibyl.monitoring import portal_routes

        monkeypatch.setattr(
            "sibyl.monitoring.strategy_attribution.compute_attribution",
            lambda queue=None, **_kw: {},
        )
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_kill_switch.is_halted",
            lambda s: True,
        )
        out = portal_routes._hover_strategy("manual_halt_only", project_root)
        assert out is not None
        assert out["strategy"] == "manual_halt_only"
        assert out["halted"] is True
        assert out["day_pnl_usd"] is None
        assert out["fills_30d"] == 0

    def test_strategy_404s_on_unknown(self, client, project_root, monkeypatch):
        """Unknown + not halted → resolver returns None → endpoint 404s."""
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_attribution.compute_attribution",
            lambda queue=None, **_kw: {},
        )
        monkeypatch.setattr(
            "sibyl.monitoring.strategy_kill_switch.is_halted",
            lambda s: False,
        )
        r = client.get("/api/portal/hover-card?type=strategy&id=ghost_strategy")
        assert r.status_code == 404


# ─────────────────────────────────────────────────────────────────────
# Direct unit test of _build_hover_card dispatcher
# ─────────────────────────────────────────────────────────────────────


class TestHoverCardDispatcher:
    def test_unknown_type_raises_400(self, project_root):
        from fastapi import HTTPException

        from sibyl.monitoring.portal_routes import _build_hover_card

        with pytest.raises(HTTPException) as ei:
            _build_hover_card(project_root, "banana", "x")
        assert ei.value.status_code == 400

    def test_404_for_missing_model(self, project_root):
        from fastapi import HTTPException

        from sibyl.monitoring.portal_routes import _build_hover_card

        with pytest.raises(HTTPException) as ei:
            _build_hover_card(project_root, "model", "no_such_model")
        assert ei.value.status_code == 404

    def test_returns_dict_for_known_model(self, project_root):
        _seed_models(
            project_root,
            [{"model_id": "demo_v1", "status": "experimental", "metrics": {"rank_ic": 0.05}}],
        )
        from sibyl.monitoring.portal_routes import _build_hover_card

        out = _build_hover_card(project_root, "model", "demo_v1")
        assert out["model_id"] == "demo_v1"
        assert out["status"] == "experimental"
        assert out["rank_ic"] == pytest.approx(0.05)
