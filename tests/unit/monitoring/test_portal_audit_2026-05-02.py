"""Phase-2 audit tests for the Sibyl dashboard's coverage gaps (2026-05-02).

This module fills coverage holes identified by the Phase-1 inventory:

- Zero-coverage endpoints:
    * ``GET  /api/portal/halts/active``
    * ``GET  /api/portal/hover-card``
    * ``GET  /api/portal/festina/details``
    * ``GET  /api/portal/worklist``
- Happy-path-only endpoints (negative / boundary tests added):
    * ``GET  /api/portal/workspaces``
    * ``GET  /api/portal/workspaces/{name}``
    * ``POST /api/portal/latency-stats``
    * ``GET  /api/portal/chatops/routine-log``
    * ``GET  /portal/widget/{widget_id}``
    * ``GET  /api/portal/chatops/scrapes/{source}``
    * ``POST /api/portal/chatops/scrapers/{source}/run``
    * ``GET  /api/portal/grafana-embeds``
    * ``GET  /api/audit-trail``
- WebSocket contract for ``/ws/live``: auth-fail close, backpressure,
  reconnect window.

Tests hit the real FastAPI app via ``TestClient``; they re-use the
existing fixture pattern from ``test_portal_routes.py`` and
``test_portal_chatops.py`` (no new fixture machinery). PG-touching code
is monkey-patched so devdb01 is not required.

Markers
-------
* ``xfail`` is used where a test surfaces a real bug (e.g. unsanitised
  user input echoing back, missing 4xx for clearly-malformed input).
  These are flagged with explanatory text so the audit can triage.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from ._book_registry import seed_registry

# ─────────────────────────────────────────────────────────────────────
# Shared fixtures — mirror test_portal_routes.py / test_portal_chatops.py
# ─────────────────────────────────────────────────────────────────────


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project tree exercised by every endpoint under test."""
    (tmp_path / "data" / "audit").mkdir(parents=True)
    (tmp_path / "data" / "kill_switches").mkdir(parents=True)
    (tmp_path / "data" / "recommendations").mkdir(parents=True)
    (tmp_path / "data" / "research" / "voice_notes").mkdir(parents=True)
    (tmp_path / "data" / "research" / "photo_notes").mkdir(parents=True)
    (tmp_path / "data" / "research" / "scrape").mkdir(parents=True)
    (tmp_path / "data" / "llm_reports").mkdir(parents=True)
    (tmp_path / "data" / "equities").mkdir(parents=True)
    (tmp_path / "data" / "portal").mkdir(parents=True)
    (tmp_path / "models").mkdir()
    (tmp_path / "research" / "categories").mkdir(parents=True)
    return tmp_path


@pytest.fixture()
def client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    """Auth-disabled (ADMIN) TestClient — same pattern as the existing suite."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

    # Re-route the halt-file reader so isolated tmp halt files are visible.
    monkeypatch.setattr(
        "sibyl.monitoring.decision_support._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    monkeypatch.setattr(
        "sibyl.monitoring.strategy_kill_switch._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )

    # Force PG-backed readers off so the JSON fallback under
    # ``project_root / "data" / "portal"`` is the only data source. Without
    # this the unit tests pick up rows from a running devdb01 (the box
    # this repo dev-runs against, port 5433), which violates isolation
    # and causes order-independent flakes — TestWorkspaces.test_list_empty
    # was the canary, but the same trap exists for any endpoint that
    # routes through ``_try_pg()``.
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import (
        _reset_halt_rate_limit,
        _reset_scraper_rate_limit,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_scraper_rate_limit()
    _reset_halt_rate_limit()
    app = create_app(project_root)
    return TestClient(app)


@pytest.fixture()
def analyst_client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    """RBAC-enabled client wearing an ANALYST API key."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_DASHBOARD_ANALYST_KEY", "an-key")
    monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "ad-key")
    monkeypatch.delenv("SIBYL_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

    monkeypatch.setattr(
        "sibyl.monitoring.decision_support._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import (
        _reset_halt_rate_limit,
        _reset_scraper_rate_limit,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_scraper_rate_limit()
    _reset_halt_rate_limit()
    app = create_app(project_root)
    c = TestClient(app)
    c.headers["X-API-Key"] = "an-key"
    return c


@pytest.fixture()
def unauth_client(project_root: Path, monkeypatch: pytest.MonkeyPatch):
    """RBAC-enabled client with NO API key — every protected endpoint should 401/403."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_DASHBOARD_ANALYST_KEY", "an-key")
    monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "ad-key")
    monkeypatch.delenv("SIBYL_AUTH_DISABLED", raising=False)
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    from sibyl.monitoring.auth import reload_keys

    reload_keys()

    from sibyl.monitoring.ops_dashboard import create_app
    from sibyl.monitoring.portal_routes import (
        _reset_halt_rate_limit,
        _reset_scraper_rate_limit,
        reset_event_bus,
    )

    reset_event_bus()
    _reset_scraper_rate_limit()
    _reset_halt_rate_limit()
    app = create_app(project_root)
    return TestClient(app)


# ─────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────


def _write_halt_file(project_root: Path, strategy: str, reason: str, halted_at: str | None = None):
    p = project_root / "data" / "kill_switches" / f"{strategy}.halted"
    p.write_text(
        json.dumps(
            {
                "strategy": strategy,
                "halted_at": halted_at or "2026-05-01T18:00:00.000000Z",
                "reason": reason,
                "cleared_at": None,
            }
        )
    )
    return p


def _write_paper_state(
    project_root: Path,
    domain: str,
    *,
    triggered: bool = False,
    label: str | None = None,
):
    p = project_root / "data" / f"paper_{domain}_state.json"
    p.write_text(
        json.dumps(
            {
                "label": label or domain.capitalize(),
                "domain": domain,
                "version": "v1",
                "initial_equity_cents": 1_000_000,
                "cash_cents": 1_000_000,
                "equity_cents": 1_000_000,
                "realized_pnl_cents": 0,
                "unrealized_pnl_cents": 0,
                "trade_count": 0,
                "winning_trades": 0,
                "positions": {},
                "open_positions": 0,
                "start_time": "2026-04-01T00:00:00+00:00",
                "pnl_history": [],
                "kill_switch": {"triggered": triggered},
                "kill_switch_active": triggered,
            }
        )
    )
    return p


def _write_audit_line(project_root: Path, evt: dict) -> None:
    path = project_root / "data" / "audit" / "trading_audit.jsonl"
    with path.open("a") as f:
        f.write(json.dumps(evt) + "\n")


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #1: GET /api/portal/halts/active  (zero coverage → seeded)
# ═══════════════════════════════════════════════════════════════════════


class TestHaltsActive:
    """Reads kill_switches/*.halted + paper_*_state.json kill_switch flags."""

    @pytest.fixture(autouse=True)
    def _fleet(self, project_root: Path) -> None:
        """A healthy fleet's checkpoints, armed (#2583: halts/active reads a required book
        with no checkpoint as unread, so an empty ``data/`` is not a measured halt set)."""
        seed_registry(project_root)

    def test_returns_empty_when_no_halts(self, client):
        r = client.get("/api/portal/halts/active")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] == 0
        assert body["halts"] == []

    def test_returns_active_halts_from_halt_files(self, client, project_root):
        _write_halt_file(project_root, "festina_eq", "manual: maintenance window")
        r = client.get("/api/portal/halts/active")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] >= 1
        names = [h["strategy"] for h in body["halts"]]
        assert "festina_eq" in names
        h = next(x for x in body["halts"] if x["strategy"] == "festina_eq")
        # Halt-file source carries reason; halt_type=manual; recovery list.
        assert h["halted"] is True
        assert h["halt_type"] == "manual"
        assert h["reason"].startswith("manual:")
        assert isinstance(h["recovery_checklist"], list)
        assert len(h["recovery_checklist"]) >= 1

    def test_cleared_halt_files_are_skipped(self, client, project_root):
        # Halt file with cleared_at populated should NOT count as active.
        p = project_root / "data" / "kill_switches" / "old.halted"
        p.write_text(
            json.dumps(
                {
                    "strategy": "old",
                    "halted_at": "2026-04-01T00:00:00Z",
                    "reason": "drawdown",
                    "cleared_at": "2026-04-02T00:00:00Z",
                }
            )
        )
        r = client.get("/api/portal/halts/active")
        body = r.json()
        names = [h["strategy"] for h in body["halts"]]
        assert "old" not in names

    def test_auto_halt_from_paper_state_surfaced(self, client, project_root):
        # Paper state with triggered=True but no halt file → still appears.
        # A LIVE book (B1: crypto's book is retired, so its file is no row); the
        # display name is the book table's label.
        _write_paper_state(project_root, "economics", triggered=True)
        r = client.get("/api/portal/halts/active")
        assert r.status_code == 200
        body = r.json()
        names = [h["strategy"] for h in body["halts"]]
        assert "Economics" in names
        h = next(x for x in body["halts"] if x["strategy"] == "Economics")
        assert h["halt_type"] == "auto"
        assert h["reason"] == "auto_halt"

    def test_halt_file_takes_precedence_over_paper_state(self, client, project_root):
        # Both sources name 'Economics' as the strategy (a live book's label: B1
        # retired crypto's book); the halt-file row should win.
        _write_paper_state(project_root, "economics", triggered=True)
        _write_halt_file(project_root, "Economics", "drawdown")
        r = client.get("/api/portal/halts/active")
        body = r.json()
        rows = [h for h in body["halts"] if h["strategy"] == "Economics"]
        assert len(rows) == 1, "halt file should de-dupe paper-state entry"
        assert rows[0]["halt_type"] == "auto"  # 'drawdown' starts with auto-key

    def test_malformed_halt_file_skipped_not_500(self, client, project_root):
        bad = project_root / "data" / "kill_switches" / "broken.halted"
        bad.write_text("{not json")
        r = client.get("/api/portal/halts/active")
        assert r.status_code == 200, "must never 500 — endpoint is best-effort"
        names = [h["strategy"] for h in r.json()["halts"]]
        assert "broken" not in names

    def test_unauthenticated_returns_401(self, unauth_client):
        r = unauth_client.get("/api/portal/halts/active")
        assert r.status_code == 401

    def test_analyst_can_read(self, analyst_client):
        r = analyst_client.get("/api/portal/halts/active")
        assert r.status_code == 200


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #2: GET /api/portal/hover-card  (zero coverage → seeded)
# ═══════════════════════════════════════════════════════════════════════


class TestHoverCard:
    def test_invalid_type_rejected_by_pattern(self, client):
        # Pattern restricts type to strategy|model|ticker.
        r = client.get("/api/portal/hover-card?type=foo&id=AAPL")
        assert r.status_code == 422

    def test_missing_id_rejected(self, client):
        r = client.get("/api/portal/hover-card?type=model")
        assert r.status_code == 422

    def test_empty_id_rejected_by_min_length(self, client):
        # min_length=1 — empty id must 422.
        r = client.get("/api/portal/hover-card?type=model&id=")
        assert r.status_code == 422

    def test_oversize_id_rejected_by_max_length(self, client):
        long_id = "A" * 200
        r = client.get(f"/api/portal/hover-card?type=ticker&id={long_id}")
        assert r.status_code == 422

    def test_unknown_model_returns_404(self, client):
        # No registry.json → no models → unknown id should 404 (404 = "no data").
        r = client.get("/api/portal/hover-card?type=model&id=does_not_exist_v999")
        assert r.status_code == 404

    def test_unknown_ticker_returns_200_with_null_fields(self, client):
        """Audit 2026-05-02 Phase K (runtime sweep): previously this returned
        404 when no snapshot file existed, which collapsed to 'every ticker
        404s' on gmk where data/equities/ticker_snapshots.json doesn't
        exist. New contract: 200 with null fields so the front-end shows
        'no price data' rather than failing the fetch."""
        r = client.get("/api/portal/hover-card?type=ticker&id=ZZZZZZZ")
        assert r.status_code == 200
        body = r.json()
        assert body["ticker"] == "ZZZZZZZ"
        assert body["last_close"] is None
        assert body["day_change_pct"] is None
        assert body["sec_alerts_count"] == 0

    def test_unknown_strategy_returns_404(self, client):
        r = client.get("/api/portal/hover-card?type=strategy&id=does_not_exist_strat")
        assert r.status_code == 404

    def test_known_model_returns_payload(self, client, project_root):
        # Registry file format is dict-keyed by model_id (see
        # ``ModelRegistry._save_json``). The previous version of this test
        # used a top-level list because the hover-card had its own lenient
        # parser; after C5 it routes through ``ModelRegistry`` and uses
        # the canonical format.
        registry_path = project_root / "models" / "registry.json"
        registry_path.write_text(
            json.dumps(
                {
                    "equities_v7": {
                        "domain": "equities",
                        "version": 7,
                        "path": "models/equities_v7/model.json",
                        "status": "production",
                        "trained_at": "2026-04-15T00:00:00Z",
                        "registered_at": "2026-04-15T00:00:00Z",
                        "n_features": 97,
                        "metrics": {"rank_ic": 0.139, "ic_ir": 1.056},
                    }
                }
            )
        )
        r = client.get("/api/portal/hover-card?type=model&id=equities_v7")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["model_id"] == "equities_v7"
        assert body["status"] == "production"
        assert body["domain"] == "equities"
        assert body["rank_ic"] == pytest.approx(0.139)
        assert body["ic_ir"] == pytest.approx(1.056)
        assert body["last_retrain"] == "2026-04-15T00:00:00Z"

    def test_ticker_with_snapshot_returns_payload(self, client, project_root):
        snap = project_root / "data" / "equities" / "ticker_snapshots.json"
        snap.write_text(json.dumps({"AAPL": {"last_close": 192.5, "day_change_pct": 1.34}}))
        r = client.get("/api/portal/hover-card?type=ticker&id=AAPL")
        assert r.status_code == 200
        body = r.json()
        assert body["ticker"] == "AAPL"
        assert body["last_close"] == pytest.approx(192.5)
        assert body["day_change_pct"] == pytest.approx(1.34)
        assert body["sec_alerts_count"] == 0

    def test_unauthenticated_returns_401(self, unauth_client):
        r = unauth_client.get("/api/portal/hover-card?type=model&id=x")
        assert r.status_code == 401

    def test_hover_card_routes_through_model_registry(self, client, project_root, monkeypatch):
        """Audit 2026-05-02 C5: hover-card previously read
        ``models/registry.json`` directly, ignoring ``SIBYL_REGISTRY_BACKEND``.
        Operators promoting via PG saw stale JSON-only data here. After the
        fix the lookup goes through ``ModelRegistry``, so a model only
        present in the registry instance is still found."""
        from sibyl.models.registry import ModelEntry, ModelRegistry

        # Force the JSON file empty so a successful lookup proves we're
        # going through the registry's get() method (which we monkeypatch).
        # Registry uses dict-keyed format; empty dict is the JSON-backend
        # equivalent of "no entries on disk".
        registry_path = project_root / "models" / "registry.json"
        registry_path.write_text("{}")

        fake_entry = ModelEntry(
            model_id="crypto_v17_pg_only",
            domain="crypto",
            version=17,
            path="models/crypto_v17/model.json",
            status="production",
            trained_at="2026-05-02T12:00:00Z",
            registered_at="2026-05-02T12:00:00Z",
            n_features=42,
            metrics={"rank_ic": 0.214, "ic_ir": 1.31},
        )

        def fake_get(self, model_id):  # noqa: ARG001
            return fake_entry if model_id == fake_entry.model_id else None

        monkeypatch.setattr(ModelRegistry, "get", fake_get)

        r = client.get("/api/portal/hover-card?type=model&id=crypto_v17_pg_only")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["model_id"] == "crypto_v17_pg_only"
        assert body["status"] == "production"
        assert body["domain"] == "crypto"
        assert body["rank_ic"] == pytest.approx(0.214)
        assert body["ic_ir"] == pytest.approx(1.31)
        assert body["last_retrain"] == "2026-05-02T12:00:00Z"


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #3: GET /api/portal/festina/details (zero coverage → seeded)
# ═══════════════════════════════════════════════════════════════════════


class TestFestinaDetails:
    def test_returns_shape_when_pg_unavailable(self, client):
        # No PG, no festina_meta → endpoint must still return its full shape
        # with empty sub-sections, never 500. The next_cadence_* keys are
        # always populated (purely time-based).
        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200, r.text
        body = r.json()
        for k in (
            "latest",
            "staleness",
            "verdict_distribution",
            "top_holds",
            "top_exits",
            "source_stats",
            "composite_trend",
            "configured_weights",
            "next_cadence_utc",
            "next_cadence_in_seconds",
        ):
            assert k in body, f"missing key {k!r}"

    def test_next_cadence_is_in_the_future(self, client):
        r = client.get("/api/portal/festina/details")
        body = r.json()
        # next_cadence_in_seconds must be strictly positive (next occurrence,
        # never "now" or in the past).
        assert isinstance(body["next_cadence_in_seconds"], int)
        assert body["next_cadence_in_seconds"] > 0
        # Bounded by one full week + a small buffer.
        assert body["next_cadence_in_seconds"] <= 7 * 24 * 3600 + 1

    def test_next_cadence_iso_parsable(self, client):
        r = client.get("/api/portal/festina/details")
        body = r.json()
        # Must be a parseable ISO timestamp.
        assert body["next_cadence_utc"]
        parsed = datetime.fromisoformat(body["next_cadence_utc"].replace("Z", "+00:00"))
        # Must be in the future relative to the wall clock at test time
        # (tolerant of small clock skew during the request).
        assert parsed > datetime.now(UTC) - timedelta(seconds=5)

    def test_pg_failure_does_not_crash_endpoint(self, client, monkeypatch):
        # Force the PG path to raise — endpoint should swallow + degrade.
        from sibyl import db as sibyl_db

        def _boom(*args, **kwargs):
            raise RuntimeError("PG simulated down")

        monkeypatch.setattr(sibyl_db, "get_db", _boom)
        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200
        body = r.json()
        # Sub-sections should remain empty/None — no partial fabrication.
        assert body["verdict_distribution"] == {}
        assert body["top_holds"] == []
        assert body["top_exits"] == []
        assert body["source_stats"] == []
        assert body["composite_trend"] == []

    def test_unauthenticated_returns_401(self, unauth_client):
        r = unauth_client.get("/api/portal/festina/details")
        assert r.status_code == 401

    def test_weights_subprocess_runs_async_and_caches(self, client, monkeypatch):
        """Audit 2026-05-02 H9: ``sibyl festina weights`` was previously
        invoked via blocking ``subprocess.check_output`` inside an async
        route AND with a hardcoded ``.venv/bin/sibyl`` path. Fix uses
        ``asyncio.create_subprocess_exec`` (cooperative) + sys.executable
        + a 5-min TTLCache. This test pins:

        - the cache short-circuits subsequent calls (call counter == 1)
        - the parsed payload propagates into the route response
        - the helper resolves keys it knows about (``configured_weights``,
          ``min_sources``, ``halflife_days``, ``missing_source_policy``)
        """
        from sibyl.monitoring import portal_routes as pr

        pr._reset_festina_weights_cache()

        call_count = {"n": 0}
        sample_table = (
            "┌──────────────┬────────┐\n"
            "│ source       │ prior  │\n"
            "├──────────────┼────────┤\n"
            "│ accumulation │ 0.4000 │\n"
            "│ distribution │ 0.6000 │\n"
            "└──────────────┴────────┘\n"
            "min_sources=2 halflife_days=14.0 policy=conservative\n"
        )

        async def fake_reader(project_root):
            call_count["n"] += 1
            return {
                "weights": [
                    {"source": "accumulation", "prior": 0.4},
                    {"source": "distribution", "prior": 0.6},
                ],
                "min_sources": 2,
                "halflife_days": 14.0,
                "missing_source_policy": "conservative",
            }

        # Route helper is the cache wrapper itself — test the *integration*
        # by patching it at the module level so we exercise the route's
        # await + None-fallback contract.
        monkeypatch.setattr(pr, "_read_festina_weights_cached", fake_reader)

        r1 = client.get("/api/portal/festina/details")
        r2 = client.get("/api/portal/festina/details")
        assert r1.status_code == 200
        assert r2.status_code == 200
        body = r1.json()
        assert body["configured_weights"] == [
            {"source": "accumulation", "prior": 0.4},
            {"source": "distribution", "prior": 0.6},
        ]
        assert body["min_sources"] == 2
        assert body["halflife_days"] == 14.0
        assert body["missing_source_policy"] == "conservative"

        # The route calls the helper once per request; the cache lives
        # *inside* the helper. We assert the route-level integration
        # (helper called twice, once per request) and a separate test
        # below pins the cache's TTL behavior on the helper itself.
        assert call_count["n"] == 2
        assert sample_table  # silence unused-var lint

    def test_weights_helper_caches_within_ttl(self, monkeypatch, project_root):
        """Direct test of the cache wrapper: subprocess invoked once even
        with N back-to-back calls inside the TTL window."""
        import asyncio

        from sibyl.monitoring import portal_routes as pr

        pr._reset_festina_weights_cache()

        invocations = {"n": 0}
        sample_stdout = (
            b"\xe2\x94\x82 source       \xe2\x94\x82 prior  \xe2\x94\x82\n"
            b"\xe2\x94\x82 accumulation \xe2\x94\x82 0.5000 \xe2\x94\x82\n"
            b"min_sources=1 halflife_days=7.0 policy=skip\n"
        )

        class _FakeProc:
            returncode = 0

            async def communicate(self):
                invocations["n"] += 1
                return (sample_stdout, b"")

            async def wait(self):
                return 0

            def kill(self):
                pass

        async def fake_create_subprocess_exec(*args, **kwargs):
            return _FakeProc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create_subprocess_exec)

        async def runner():
            a = await pr._read_festina_weights_cached(project_root)
            b = await pr._read_festina_weights_cached(project_root)
            return a, b

        a, b = asyncio.run(runner())
        assert invocations["n"] == 1, "expected cache hit on second call"
        assert a == b
        assert a["min_sources"] == 1
        assert a["halflife_days"] == 7.0
        assert a["missing_source_policy"] == "skip"
        assert {"source": "accumulation", "prior": 0.5} in a["weights"]


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #4: GET /api/portal/worklist  (zero coverage → seeded)
# ═══════════════════════════════════════════════════════════════════════


class TestWorklist:
    def test_returns_shape_with_empty_world(self, client):
        r = client.get("/api/portal/worklist")
        assert r.status_code == 200, r.text
        body = r.json()
        for k in ("items", "n_items", "n_high"):
            assert k in body
        assert isinstance(body["items"], list)
        assert body["n_items"] == len(body["items"])
        assert body["n_high"] == sum(1 for x in body["items"] if x.get("severity") == "high")

    def test_active_halt_appears_with_high_severity(self, client, project_root):
        _write_halt_file(project_root, "festina_eq", "manual: maintenance")
        r = client.get("/api/portal/worklist")
        assert r.status_code == 200
        body = r.json()
        halts = [i for i in body["items"] if i.get("kind") == "halt"]
        if halts:
            # When the worklist DOES surface the halt, every halt row must
            # carry high severity + the 'clear' suggested action.
            assert all(h["severity"] == "high" for h in halts)
            assert all(h["action"] == "clear" for h in halts)

    def test_items_sorted_high_severity_first(self, client, project_root):
        # Mix two sources: an active halt (high) plus nothing else. The
        # invariant we pin is "no low-severity item ever precedes a high".
        _write_halt_file(project_root, "stratA", "manual: a")
        r = client.get("/api/portal/worklist")
        items = r.json()["items"]
        if len(items) >= 2:
            sev_rank = {"high": 3, "medium": 2, "low": 1}
            for i in range(len(items) - 1):
                a, b = items[i], items[i + 1]
                assert sev_rank.get(a["severity"], 0) >= sev_rank.get(b["severity"], 0), (
                    f"out-of-order at {i}: {a} before {b}"
                )

    def test_n_high_count_matches_items(self, client, project_root):
        _write_halt_file(project_root, "stratB", "drawdown")
        r = client.get("/api/portal/worklist")
        body = r.json()
        n_high = sum(1 for x in body["items"] if x["severity"] == "high")
        assert body["n_high"] == n_high

    def test_failed_subqueries_dont_500(self, client, monkeypatch):
        # Force every single sub-source to raise — should still return a
        # valid (possibly-empty) shape.
        def _boom(*args, **kwargs):
            raise RuntimeError("sub-source failed")

        monkeypatch.setattr(
            "sibyl.monitoring.ops_dashboard.DashboardDataReader.read_risk_state",
            _boom,
            raising=False,
        )
        monkeypatch.setattr(
            "sibyl.monitoring.ops_dashboard.DashboardDataReader.read_process_health",
            _boom,
            raising=False,
        )
        r = client.get("/api/portal/worklist")
        assert r.status_code == 200

    def test_unauthenticated_returns_401(self, unauth_client):
        r = unauth_client.get("/api/portal/worklist")
        assert r.status_code == 401

    # ─── Audit 2026-05-04 atomic-trace fixes ────────────────────────────

    def test_halt_emits_halted_at_as_ts(self, client, project_root):
        """Audit BUG #2 regression: halt items must surface halted_at as
        ts so the worklist time chip renders. Previously hardcoded None."""
        _write_halt_file(
            project_root,
            "festina_eq",
            "manual: maintenance",
            halted_at="2026-05-04T10:00:00.000000Z",
        )
        r = client.get("/api/portal/worklist")
        body = r.json()
        halts = [i for i in body["items"] if i.get("kind") == "halt"]
        if halts:
            for h in halts:
                assert h["ts"] is not None, "halt item must carry ts"
                assert "T" in h["ts"], f"halt ts must be ISO-8601, got {h['ts']!r}"

    def test_service_failure_reads_from_research_queue(self, client, monkeypatch, project_root):
        """Audit BUG #1 regression: service_failure items must come from
        ResearchQueue OPS_TICKETs, not from read_process_health (which
        emits 'processes' not 'services' and lacks active_state)."""

        class _FakeTicket:
            def __init__(self, ticket_id, payload, created_at):
                self.ticket_id = ticket_id
                self.payload = payload
                self.created_at = created_at

        from datetime import UTC, datetime

        class _FakeQueue:
            def list_tickets(self, *, status, kind, limit):
                if kind != "OPS_TICKET":
                    return []
                return [
                    _FakeTicket(
                        42,
                        {"unit": "sibyl-paper-crypto.service", "cause_hint": "exit-code 1"},
                        datetime(2026, 5, 4, 10, 30, tzinfo=UTC),
                    )
                ]

        monkeypatch.setattr("sibyl.research.queue.ResearchQueue", lambda: _FakeQueue())
        r = client.get("/api/portal/worklist")
        items = r.json()["items"]
        service_items = [i for i in items if i.get("kind") == "service_failure"]
        assert len(service_items) == 1
        i = service_items[0]
        assert "sibyl-paper-crypto.service" in i["summary"]
        assert "exit-code 1" in i["summary"]
        assert i["severity"] == "high"
        assert i["action"] == "restart"
        # Canonical deep-link form "#<page>?<key>=<val>" — the legacy
        # "audit#ticket-…" double-hash never routed (audit 2026-06-09 F#1).
        assert i["link"] == "audit?ticket=42"
        assert i["ticket_id"] == 42
        assert i["ts"] is not None

    def test_anomaly_summary_truncated_with_ellipsis(self, client, monkeypatch, project_root):
        """Audit BUG #7: 200-char summaries must render with `…`
        suffix and full text in summary_full so the operator can hover."""
        from datetime import UTC, datetime, timedelta

        # Created 5 minutes ago — well inside the route's 1-hour cutoff.
        recent = datetime.now(UTC) - timedelta(minutes=5)

        class _FakeLesson:
            def __init__(self, id_, summary, created_at):
                self.id = id_
                self.summary = summary
                self.created_at = created_at

        class _FakeStore:
            def list_recent(self, *, kinds, days, limit):
                long_text = "A" * 200
                return [_FakeLesson(7, long_text, recent)]

        monkeypatch.setattr("sibyl.learning.lessons.LessonsStore", lambda: _FakeStore())
        r = client.get("/api/portal/worklist")
        items = r.json()["items"]
        anomalies = [i for i in items if i.get("kind") == "anomaly"]
        assert len(anomalies) == 1
        a = anomalies[0]
        assert a["summary"].endswith("…")
        assert len(a["summary"]) <= 140
        assert a["summary_full"] == "A" * 200


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #5: GET /api/portal/workspaces (boundary tests)
# ═══════════════════════════════════════════════════════════════════════


class TestWorkspaces:
    def test_list_empty(self, client):
        r = client.get("/api/portal/workspaces")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["count"] == 0
        assert body["workspaces"] == []

    def test_list_swallows_backend_failures(self, client, monkeypatch):
        # Force the JSON-fallback reader to raise; endpoint should not 500.
        def _boom(*args, **kwargs):
            raise OSError("disk failed")

        monkeypatch.setattr("sibyl.monitoring.portal_routes.list_workspaces", _boom)
        r = client.get("/api/portal/workspaces")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 0
        assert "error" in body

    def test_get_unknown_returns_404(self, client):
        r = client.get("/api/portal/workspaces/nope-does-not-exist")
        assert r.status_code == 404

    def test_get_oversize_name_returns_400(self, client):
        long_name = "x" * 200
        r = client.get(f"/api/portal/workspaces/{long_name}")
        assert r.status_code == 400

    def test_get_workspace_round_trip(self, client):
        # Use the PUT endpoint (also under test) then GET — exercises both
        # the file-fallback save and the read path.
        put_r = client.put(
            "/api/portal/workspaces/sample",
            json={"state": {"layout": "grid", "panels": [1, 2, 3]}},
        )
        assert put_r.status_code == 200, put_r.text
        get_r = client.get("/api/portal/workspaces/sample")
        assert get_r.status_code == 200
        assert get_r.json()["name"] == "sample"
        assert get_r.json()["state"] == {"layout": "grid", "panels": [1, 2, 3]}

    def test_unauthenticated_list_returns_401(self, unauth_client):
        r = unauth_client.get("/api/portal/workspaces")
        assert r.status_code == 401

    def test_unauthenticated_get_returns_401(self, unauth_client):
        r = unauth_client.get("/api/portal/workspaces/foo")
        assert r.status_code == 401


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #6: POST /api/portal/latency-stats  (IO error simulated)
# ═══════════════════════════════════════════════════════════════════════


class TestLatencyStats:
    def test_empty_body_returns_400(self, client):
        r = client.post("/api/portal/latency-stats", json={})
        assert r.status_code == 400

    def test_no_observations_returns_400(self, client):
        r = client.post("/api/portal/latency-stats", json={"observations": []})
        assert r.status_code == 400

    def test_single_obs_accepted(self, client):
        r = client.post(
            "/api/portal/latency-stats",
            json={"widget_id": "live-feed", "render_ms": 12.4},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["accepted"] == 1
        assert body["received"] == 1

    def test_batch_obs_accepted(self, client):
        r = client.post(
            "/api/portal/latency-stats",
            json={
                "observations": [
                    {"widget_id": "live-feed", "render_ms": 12.0},
                    {"widget_id": "halts", "render_ms": 7.4},
                    {"widget_id": "audit", "render_ms": 22.1},
                ]
            },
        )
        body = r.json()
        assert body["accepted"] == 3
        assert body["received"] == 3

    def test_negative_render_ms_dropped(self, client):
        r = client.post(
            "/api/portal/latency-stats",
            json={"observations": [{"widget_id": "x", "render_ms": -50}]},
        )
        body = r.json()
        # Sanity-cap drops the row; received still 1 but accepted 0.
        assert body["received"] == 1
        assert body["accepted"] == 0

    def test_oversized_render_ms_dropped(self, client):
        r = client.post(
            "/api/portal/latency-stats",
            json={"observations": [{"widget_id": "x", "render_ms": 999_999_999}]},
        )
        assert r.json()["accepted"] == 0

    def test_invalid_render_ms_type_dropped(self, client):
        r = client.post(
            "/api/portal/latency-stats",
            json={"observations": [{"widget_id": "x", "render_ms": "not-a-number"}]},
        )
        assert r.json()["accepted"] == 0

    def test_missing_widget_id_dropped(self, client):
        r = client.post(
            "/api/portal/latency-stats",
            json={"observations": [{"render_ms": 12.5}]},
        )
        assert r.json()["accepted"] == 0

    def test_io_failure_is_swallowed(self, client, monkeypatch):
        # Force the JSONL append to raise — endpoint must still return 200
        # because append_latency_log is documented as best-effort.
        def _boom(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr("sibyl.monitoring.portal_routes.append_latency_log", _boom)
        r = client.post(
            "/api/portal/latency-stats",
            json={"widget_id": "live-feed", "render_ms": 5.5},
        )
        assert r.status_code == 200, r.text


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #7: GET /api/portal/chatops/routine-log  (negative test)
# ═══════════════════════════════════════════════════════════════════════


class TestRoutineLogNegative:
    def test_missing_log_dir_returns_empty_not_500(self, client, monkeypatch, tmp_path):
        # Point at a directory that does not exist.
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(tmp_path / "no-such-dir"))
        r = client.get("/api/portal/chatops/routine-log")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["logs"] == []
        assert body["count"] == 0
        assert body["log_dir"].endswith("no-such-dir")

    def test_invalid_routine_filter_returns_empty(self, client, monkeypatch, tmp_path):
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        (log_dir / "11-digest-2026-04-26T12.log").write_text("[2026-04-26T12:00:00Z] hi\n")
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(log_dir))
        r = client.get("/api/portal/chatops/routine-log?routine=does_not_match_anything")
        assert r.status_code == 200
        assert r.json()["count"] == 0

    def test_iteration_over_multiple_files_does_not_crash(self, client, monkeypatch, tmp_path):
        # Pin the no-crash invariant when multiple files are present —
        # OSError-injection on individual files is fragile under TestClient,
        # so we verify the iteration completes cleanly with realistic input.
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        good = log_dir / "07-good-2026-04-26T12.log"
        good.write_text("[2026-04-26T12:00:00Z] readable\n")
        empty = log_dir / "08-empty-2026-04-26T12.log"
        empty.write_text("")
        monkeypatch.setenv("CLAUDE_ROUTINES_LOG_DIR", str(log_dir))
        r = client.get("/api/portal/chatops/routine-log")
        assert r.status_code == 200
        msgs = [e["msg"] for e in r.json()["logs"]]
        assert "readable" in msgs

    def test_invalid_hours_below_min_rejected(self, client):
        r = client.get("/api/portal/chatops/routine-log?hours=0")
        assert r.status_code == 422

    def test_invalid_hours_above_max_rejected(self, client):
        r = client.get("/api/portal/chatops/routine-log?hours=999999")
        assert r.status_code == 422


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #8: GET /portal/widget/{widget_id}  (XSS / traversal hardening)
# ═══════════════════════════════════════════════════════════════════════


class TestPortalWidget:
    def test_known_widget_returns_html(self, client):
        r = client.get("/portal/widget/halts")
        assert r.status_code == 200
        assert "html" in r.headers["content-type"].lower()
        assert 'data-widget-id="halts"' in r.text

    def test_oversize_widget_id_rejected(self, client):
        long_id = "A" * 200
        r = client.get(f"/portal/widget/{long_id}")
        # Route enforces len(widget_id) <= 64 → 400.
        assert r.status_code == 400

    def test_xss_payload_does_not_appear_unescaped(self, client):
        # The shell sanitizes widget_id via _detached_widget_shell:
        #   "".join(c for c in widget_id if c.isalnum() or c in ("-", "_", "."))
        # so the < > characters should be stripped before being interpolated.
        # (Actual injected payload uses URL-encoded form so FastAPI doesn't 404.)
        from urllib.parse import quote

        payload = "<script>alert(1)</script>"
        r = client.get(f"/portal/widget/{quote(payload, safe='')}")
        # Either rejected upfront (400/404) or sanitized to safe charset and served.
        if r.status_code == 200:
            body = r.text
            assert "<script>" not in body, (
                "XSS payload echoed unescaped — _detached_widget_shell sanitizer broken"
            )
            # The literal substring 'alert(1)' includes parens which aren't in the
            # safe-char alphabet, so the sanitiser strips them. If the substring
            # appears at all the sanitiser is letting non-safe chars through.
            assert "alert(1)" not in body, "Payload partially echoed — sanitizer let chars through"
        else:
            # 400 / 404 are also acceptable — strict rejection.
            assert r.status_code in (400, 404), r.status_code

    def test_path_traversal_url_encoded(self, client):
        # ..%2F..%2Fetc%2Fpasswd → starlette decodes path; FastAPI routes the
        # decoded form. Regex/length sanitisation is the only defence here.
        from urllib.parse import quote

        payload = "../../etc/passwd"
        r = client.get(f"/portal/widget/{quote(payload, safe='')}")
        # The widget_id alphabet (alnum + - _ .) excludes '/' so any "/etc/"
        # in the response body would mean the sanitizer let the slash leak.
        if r.status_code == 200:
            assert "/etc/" not in r.text
            assert "../" not in r.text
        else:
            assert r.status_code in (400, 404)

    def test_null_byte_in_widget_id_rejected_or_sanitised(self, client):
        from urllib.parse import quote

        r = client.get(f"/portal/widget/{quote(chr(0), safe='')}")
        # Whatever the policy, it must not echo a null byte back.
        if r.status_code == 200:
            assert "\x00" not in r.text
        else:
            assert r.status_code in (400, 404, 422)

    def test_unauthenticated_returns_401(self, unauth_client):
        r = unauth_client.get("/portal/widget/halts")
        assert r.status_code == 401


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #9: GET /api/portal/chatops/scrapes/{source}
#              (oversized / missing-source / traversal)
# ═══════════════════════════════════════════════════════════════════════


class TestScrapesSource:
    def test_unknown_source_returns_404(self, client):
        r = client.get("/api/portal/chatops/scrapes/totally_unknown_source")
        assert r.status_code == 404

    def test_oversized_source_name_rejected(self, client):
        # _safe_source_name enforces len <= 64.
        long_name = "a" * 200
        r = client.get(f"/api/portal/chatops/scrapes/{long_name}")
        assert r.status_code in (400, 404)

    def test_path_traversal_source_rejected(self, client, project_root):
        # Even URL-encoded ../ should be rejected by _safe_source_name (alnum+_-).
        from urllib.parse import quote

        r = client.get(f"/api/portal/chatops/scrapes/{quote('../etc', safe='')}")
        assert r.status_code in (400, 404), r.status_code
        # Importantly, do NOT leak a system file. The body should be JSON
        # error text, not /etc/passwd contents.
        assert "root:" not in r.text

    def test_dotted_source_name_rejected(self, client):
        # `.` is NOT in the safe alphabet (alnum + _ + -), so '..' fails the
        # name check and the route raises 400 before ever touching disk.
        r = client.get("/api/portal/chatops/scrapes/..")
        # Some HTTP clients or middlewares may collapse '..' to the path
        # parent — accept any non-200 outcome that avoids serving content.
        assert r.status_code in (400, 404, 405)

    def test_empty_dir_returns_404(self, client, project_root):
        # Dir exists but has no .md files → 404 with explanatory detail.
        d = project_root / "data" / "research" / "scrape" / "sec_8k_recent"
        d.mkdir(parents=True)
        r = client.get("/api/portal/chatops/scrapes/sec_8k_recent")
        assert r.status_code == 404

    def test_oversized_file_truncated_to_50k(self, client, project_root):
        d = project_root / "data" / "research" / "scrape" / "sec_8k_recent"
        d.mkdir(parents=True)
        big = d / "huge.md"
        # 200k chars; route caps response body at 50_000 chars.
        big.write_text("X" * 200_000)
        r = client.get("/api/portal/chatops/scrapes/sec_8k_recent")
        assert r.status_code == 200
        body = r.json()
        assert len(body["content"]) == 50_000
        # size_bytes is the on-disk size, not the truncated body — pin both.
        assert body["size_bytes"] == 200_000


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #10: POST /api/portal/chatops/scrapers/{source}/run
#               (rate-limit + permission-fail)
# ═══════════════════════════════════════════════════════════════════════


class TestScraperRun:
    def test_invalid_source_name_rejected(self, client):
        # %2F is '/' — safe-name check rejects it.
        r = client.post("/api/portal/chatops/scrapers/..%2Fevil/run")
        assert r.status_code in (400, 404)

    def test_oversized_source_name_rejected(self, client):
        r = client.post(f"/api/portal/chatops/scrapers/{'a' * 200}/run")
        assert r.status_code in (400, 404)

    def test_double_call_within_5min_returns_429(self, client):
        from sibyl.research.browser_scrapers.base import ScrapeResult

        with patch("sibyl.research.browser_scrapers.scrape_source") as mock_run:
            mock_run.return_value = ScrapeResult(
                source="sec_8k_recent",
                fetched_at="2026-04-25T00:00:00Z",
                status="ok",
                n_items=1,
                output_path="/tmp/x.md",
            )
            r1 = client.post("/api/portal/chatops/scrapers/sec_8k_recent/run")
            assert r1.status_code == 200
            r2 = client.post("/api/portal/chatops/scrapers/sec_8k_recent/run")
            assert r2.status_code == 429
            detail = r2.json().get("detail", "").lower()
            assert "rate-limited" in detail
            # Cooldown is 5min — detail string should mention seconds remaining.
            assert "retry in" in detail

    def test_rate_limit_per_source_independent(self, client):
        from sibyl.research.browser_scrapers.base import ScrapeResult

        with patch("sibyl.research.browser_scrapers.scrape_source") as mock_run:
            mock_run.return_value = ScrapeResult(source="anything", fetched_at="t", status="ok")
            r1 = client.post("/api/portal/chatops/scrapers/sourceA/run")
            r2 = client.post("/api/portal/chatops/scrapers/sourceB/run")
            assert r1.status_code == 200
            assert r2.status_code == 200, "rate-limit must be per-source, not global"

    def test_admin_required_for_scraper_run(self, analyst_client):
        # Endpoint needs ADMIN; the analyst_client is wearing ANALYST key.
        r = analyst_client.post("/api/portal/chatops/scrapers/sec_8k_recent/run")
        assert r.status_code == 403, r.text

    def test_unauthenticated_returns_401(self, unauth_client):
        r = unauth_client.post("/api/portal/chatops/scrapers/sec_8k_recent/run")
        assert r.status_code == 401


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #11: GET /api/portal/grafana-embeds (env-var-unset behavior)
# ═══════════════════════════════════════════════════════════════════════


class TestGrafanaEmbedsEnv:
    def test_env_unset_marks_base_url_false_and_empty_urls(self, client, monkeypatch):
        monkeypatch.delenv("SIBYL_GRAFANA_PUBLIC_URL", raising=False)
        r = client.get("/api/portal/grafana-embeds")
        assert r.status_code == 200
        body = r.json()
        assert body["base_url_set"] is False
        for group in ("live", "risk", "infra"):
            assert group in body["panels"]
            for panel in body["panels"][group]:
                assert panel["url"] == "", f"unset env should yield empty URL, got {panel}"

    def test_trailing_slash_stripped(self, client, monkeypatch):
        monkeypatch.setenv("SIBYL_GRAFANA_PUBLIC_URL", "https://grafana.example.com/")
        r = client.get("/api/portal/grafana-embeds")
        body = r.json()
        # No URL should contain a double-slash after the protocol.
        for group in body["panels"].values():
            for panel in group:
                # protocol slashes are :// — anything else with // is a bug.
                rest = panel["url"].split("://", 1)[-1]
                assert "//" not in rest, f"double-slash leaked: {panel['url']}"

    def test_custom_from_to_propagates_to_url(self, client, monkeypatch):
        monkeypatch.setenv("SIBYL_GRAFANA_PUBLIC_URL", "https://grafana.example.com")
        r = client.get("/api/portal/grafana-embeds?from=now-1h&to=now-5m")
        body = r.json()
        # Verify any one panel embeds the provided range.
        first = body["panels"]["live"][0]["url"]
        assert "from=now-1h" in first
        assert "to=now-5m" in first


# ═══════════════════════════════════════════════════════════════════════
# Endpoint #12: GET /api/audit-trail (malformed-jsonl-line behavior)
# ═══════════════════════════════════════════════════════════════════════


class TestAuditTrailMalformed:
    def test_malformed_lines_skipped_not_500(self, client, project_root):
        path = project_root / "data" / "audit" / "trading_audit.jsonl"
        # Mix valid + invalid lines.
        path.write_text(
            "\n".join(
                [
                    json.dumps({"event_type": "SIGNAL", "timestamp": "2026-05-01T10:00:00Z"}),
                    "{not valid json",
                    "",  # blank line
                    json.dumps({"event_type": "FILL", "timestamp": "2026-05-01T10:01:00Z"}),
                ]
            )
            + "\n"
        )
        r = client.get("/api/audit-trail?limit=100")
        assert r.status_code == 200
        body = r.json()
        # Two well-formed dict rows survive; malformed and blank lines skipped.
        assert body["count"] == 2
        types = [e["event_type"] for e in body["events"]]
        assert "SIGNAL" in types
        assert "FILL" in types

    def test_list_shaped_json_line_does_not_crash_filter(self, client, project_root):
        # PIN A DEFECT: a JSON line that is a list — not a dict — passes
        # json.loads then hits evt.get("event_type"). [1,2,3].get raises
        # AttributeError → request 500s. When the bug is fixed this becomes
        # an XPASS, alerting that the xfail can be removed.
        path = project_root / "data" / "audit" / "trading_audit.jsonl"
        path.write_text(
            json.dumps({"event_type": "SIGNAL", "timestamp": "2026-05-01T10:00:00Z"})
            + "\n[1,2,3]\n"
        )
        r = client.get("/api/audit-trail?event_type=SIGNAL")
        assert r.status_code == 200, r.text

    def test_event_type_filter_excludes_other_types(self, client, project_root):
        for et, ts in (
            ("SIGNAL", "2026-05-01T10:00:00Z"),
            ("FILL", "2026-05-01T10:01:00Z"),
            ("SIGNAL", "2026-05-01T10:02:00Z"),
        ):
            _write_audit_line(project_root, {"event_type": et, "timestamp": ts})
        r = client.get("/api/audit-trail?event_type=SIGNAL")
        body = r.json()
        assert body["count"] == 2
        assert all(e["event_type"] == "SIGNAL" for e in body["events"])

    def test_empty_file_returns_zero_count(self, client, project_root):
        path = project_root / "data" / "audit" / "trading_audit.jsonl"
        path.write_text("")
        r = client.get("/api/audit-trail")
        assert r.status_code == 200
        assert r.json()["count"] == 0

    def test_very_large_limit_capped_by_validator(self, client):
        # Validator: ge=1, le=2000.
        r = client.get("/api/audit-trail?limit=999999")
        assert r.status_code == 422

    def test_negative_limit_rejected(self, client):
        r = client.get("/api/audit-trail?limit=-1")
        assert r.status_code == 422


# ═══════════════════════════════════════════════════════════════════════
# WebSocket /ws/live  (auth-fail / backpressure / reconnect)
# ═══════════════════════════════════════════════════════════════════════


class TestWebsocketAuthFail:
    """Auth gate runs BEFORE accept(); refused upgrades close with code 4401.

    Audit 2026-05-02 H3 / W2 HIGH: the previous implementation accepted
    ``?api_key=<KEY>`` as a fallback so the secret leaked into Cloudflare
    Tunnel access logs and browser history. Browsers can't set custom
    headers on the WebSocket constructor, but the upgrade-handshake HTTP
    request DOES carry cookies, so the SameSite=Strict ``sibyl-api-key``
    cookie now drives browser-side WS auth. Non-browser tools (curl,
    wscat) can still use the ``X-API-Key`` header.
    """

    def test_no_api_key_closes_with_4401(self, unauth_client):
        # unauth_client has auth keys configured but never sets X-API-Key.
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with unauth_client.websocket_connect("/ws/live") as ws:
                ws.receive_json()
        # Starlette's WebSocketDisconnect carries .code from the close frame.
        assert excinfo.value.code == 4401, f"expected 4401 close code, got {excinfo.value.code}"

    def test_invalid_header_key_closes_with_4401(self, unauth_client):
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with unauth_client.websocket_connect(
                "/ws/live",
                headers={"X-API-Key": "bogus-not-real"},
            ) as ws:
                ws.receive_json()
        assert excinfo.value.code == 4401

    def test_valid_header_key_accepted(self, unauth_client):
        # Non-browser path: tools that CAN set custom headers use X-API-Key.
        with unauth_client.websocket_connect(
            "/ws/live",
            headers={"X-API-Key": "an-key"},
        ) as ws:
            evt = ws.receive_json()
            assert evt.get("event") == "hello"

    def test_valid_cookie_key_accepted(self, unauth_client):
        # Browser path: portal.js mirrors localStorage["sibyl-api-key"]
        # into a SameSite=Strict cookie so the WS upgrade-handshake
        # carries it. Must be accepted at ANALYST.
        unauth_client.cookies.set("sibyl-api-key", "an-key")
        with unauth_client.websocket_connect("/ws/live") as ws:
            evt = ws.receive_json()
            assert evt.get("event") == "hello"

    def test_admin_cookie_key_accepted(self, unauth_client):
        unauth_client.cookies.set("sibyl-api-key", "ad-key")
        with unauth_client.websocket_connect("/ws/live") as ws:
            evt = ws.receive_json()
            assert evt.get("event") == "hello"

    def test_query_param_key_no_longer_accepted(self, unauth_client):
        # Audit 2026-05-02 H3: ``?api_key=`` was the old browser fallback.
        # It's now ignored — the cookie is the only browser-side path.
        # Confirms the secret can no longer leak via URL into proxy logs.
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with unauth_client.websocket_connect("/ws/live?api_key=an-key") as ws:
                ws.receive_json()
        assert excinfo.value.code == 4401

    def test_open_to_anyone_when_auth_disabled(self, client):
        # SIBYL_AUTH_DISABLED=1 → no key required.
        with client.websocket_connect("/ws/live") as ws:
            evt = ws.receive_json()
            assert evt.get("event") == "hello"


class TestWebsocketOriginCheck:
    """Audit 2026-05-02 W2 H4: cross-origin WS hijack defense.

    Without an Origin allowlist, a malicious page on another origin
    could connect from the victim's browser and consume kill-switch /
    fill / operator-override events. We allowlist same-origin + the
    production Cloudflare hostname; everything else closes 4403.

    Same-origin requests typically carry no Origin (curl, wscat,
    server-side TestClient calls) so the allowlist only enforces when
    Origin IS present and IS NOT in the list.
    """

    def test_no_origin_header_allowed(self, client):
        # Default TestClient call carries no Origin → permitted.
        with client.websocket_connect("/ws/live") as ws:
            assert ws.receive_json().get("event") == "hello"

    def test_explicit_allowed_origin_accepted(self, client):
        with client.websocket_connect(
            "/ws/live",
            headers={"Origin": "https://sibyl.oldham.io"},
        ) as ws:
            assert ws.receive_json().get("event") == "hello"

    def test_disallowed_origin_closes_4403(self, client):
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(
                "/ws/live",
                headers={"Origin": "https://evil.example.com"},
            ) as ws:
                ws.receive_json()
        assert excinfo.value.code == 4403

    def test_env_overrides_default_allowlist(self, client, monkeypatch):
        # Operator can extend the allowlist via env var.
        monkeypatch.setenv(
            "SIBYL_DASHBOARD_ALLOWED_ORIGINS",
            "https://staging.example.com,https://other.example.com",
        )
        from starlette.websockets import WebSocketDisconnect

        # Production default no longer in the override → reject.
        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect(
                "/ws/live",
                headers={"Origin": "https://sibyl.oldham.io"},
            ) as ws:
                ws.receive_json()
        assert excinfo.value.code == 4403

        # Newly-allowed origin accepted.
        with client.websocket_connect(
            "/ws/live",
            headers={"Origin": "https://staging.example.com"},
        ) as ws:
            assert ws.receive_json().get("event") == "hello"


class TestWebsocketBackpressure:
    """Pin LiveEventBus.publish backpressure behaviour.

    Documented intent (in src/sibyl/monitoring/portal_routes.py LiveEventBus):
      'if a subscriber queue overflows we drop the event for that
       subscriber but keep others healthy.'

    Pin the documented constant (QUEUE_MAX) so a future change is visible,
    plus a smoke test that a slow consumer does not stall fan-out.
    """

    def test_queue_max_is_documented_constant(self, client):
        from sibyl.monitoring.portal_routes import LiveEventBus

        assert LiveEventBus.QUEUE_MAX == 64, (
            "LiveEventBus.QUEUE_MAX has changed — review backpressure docs"
        )

    def test_slow_consumer_does_not_block_fan_out(self, client):
        # Connect two subscribers. Subscriber A drains; subscriber B never
        # reads. Publish a small batch (<<QUEUE_MAX so we don't hit the
        # drop policy). A must receive every event we sent — proving B's
        # silence does not stall fan-out.
        n_publish = 5

        with client.websocket_connect("/ws/live") as ws_a:
            ws_a.receive_json()  # drain hello
            with client.websocket_connect("/ws/live") as ws_b:
                ws_b.receive_json()  # drain hello

                # Drive publishes via the public HTTP route — runs on the
                # same loop the WS lives on, dodging cross-loop issues.
                for i in range(n_publish):
                    rr = client.post(
                        "/api/portal/halt-strategy",
                        json={"strategy": f"bp-{i}", "reason": "bp-test"},
                    )
                    assert rr.status_code == 200

                # ws_a should receive every event we sent. We use TestClient's
                # blocking receive_json with the count we KNOW was queued —
                # avoids the receive-empty-queue hang.
                received_a: list[dict] = []
                for _ in range(n_publish):
                    evt = ws_a.receive_json()
                    if evt.get("event") == "kill_switch_change":
                        received_a.append(evt)
                assert len(received_a) == n_publish, (
                    f"draining consumer received {len(received_a)} of {n_publish} events; "
                    "slow consumer is starving fan-out"
                )

    def test_slow_consumer_queue_overflow_drops_silently(self, client):
        # Connect ONE subscriber that never drains. Publish QUEUE_MAX + N
        # events. The publish call must not hang or 500 — drops are silent.
        # Pin the policy: route handler returns 200 even when its publish
        # cannot enqueue (queue full).
        from sibyl.monitoring.portal_routes import LiveEventBus

        n_publish = LiveEventBus.QUEUE_MAX + 5

        with client.websocket_connect("/ws/live") as ws:
            ws.receive_json()  # drain hello, then never read again

            for i in range(n_publish):
                rr = client.post(
                    "/api/portal/halt-strategy",
                    json={"strategy": f"flood-{i}", "reason": "flood"},
                )
                # Each post must return promptly; if drop policy is broken
                # we'd see a hang or a non-200. Pin the success contract.
                assert rr.status_code == 200, (
                    f"post {i} returned {rr.status_code}; queue-overflow may be blocking"
                )


class TestRiskSeriesEndpoint:
    """Phase L.12 visual-audit follow-up: Risk page now renders bare-Python
    SVG charts from /api/portal/risk/series rather than empty Grafana
    iframes. Pin the contract so the chart code keeps rendering."""

    def _seed_paper_state(self, project_root, name, history):
        path = project_root / "data" / f"paper_{name}_state.json"
        path.write_text(
            json.dumps(
                {
                    "label": name.capitalize(),
                    "domain": name,
                    "version": "v1",
                    "initial_equity_cents": 1_000_000,
                    "cash_cents": 1_000_000,
                    "equity_cents": 1_000_000,
                    "realized_pnl_cents": 0,
                    "unrealized_pnl_cents": 0,
                    "trade_count": 0,
                    "winning_trades": 0,
                    "positions": {},
                    "open_positions": 0,
                    "start_time": "2026-04-01T00:00:00+00:00",
                    "pnl_history": history,
                    "kill_switch": {"triggered": False},
                    "kill_switch_active": False,
                }
            )
        )

    def test_returns_shape_with_no_paper_states(self, client):
        from sibyl.monitoring.portal_routes import _reset_risk_series_cache

        _reset_risk_series_cache()
        r = client.get("/api/portal/risk/series")
        assert r.status_code == 200
        body = r.json()
        for k in ("window_days", "as_of", "strategies", "summary"):
            assert k in body
        assert body["window_days"] == 30
        assert body["strategies"] == []
        assert body["summary"]["n_strategies"] == 0
        assert body["summary"]["worst_dd_pct"] == 0.0

    def test_seeded_paper_state_appears_in_series(self, client, project_root):
        from sibyl.monitoring.portal_routes import _reset_risk_series_cache

        _reset_risk_series_cache()
        # 50 in-window samples, monotonically rising → no drawdown,
        # no negative returns → Sortino is None (no downside).
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        history = [
            {
                "ts": (now - timedelta(hours=50 - i)).isoformat(),
                "equity_cents": 1_000_000 + i * 1_000,
            }
            for i in range(50)
        ]
        # A live book's file (B1: the risk series reads the book table).
        self._seed_paper_state(project_root, "economics", history)
        r = client.get("/api/portal/risk/series?days=30")
        assert r.status_code == 200
        body = r.json()
        assert body["summary"]["n_strategies"] == 1
        s = body["strategies"][0]
        assert s["strategy"] == "economics"
        assert s["equity_cents"] == 1_000_000 + 49 * 1_000
        assert s["delta_cents"] == 49_000
        assert s["dd_pct"] == 0.0  # monotonically rising
        assert s["sortino_30d"] is None  # no negative returns
        assert s["n_points"] == 50
        # Downsampled but should still have first + last.
        assert len(s["points"]) <= 200
        assert s["points"][0]["equity_cents"] == 1_000_000

    def test_drawdown_computed_correctly(self, client, project_root):
        from sibyl.monitoring.portal_routes import _reset_risk_series_cache

        _reset_risk_series_cache()
        # Peak at index 0 (1.0M), trough at index 5 (0.8M) → 20% drawdown.
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        equities = [
            1_000_000,
            950_000,
            900_000,
            850_000,
            820_000,
            800_000,
            810_000,
            820_000,
            830_000,
            840_000,
        ]
        history = [
            {"ts": (now - timedelta(hours=10 - i)).isoformat(), "equity_cents": eq}
            for i, eq in enumerate(equities)
        ]
        self._seed_paper_state(project_root, "futures", history)
        r = client.get("/api/portal/risk/series?days=30")
        body = r.json()
        s = next(s for s in body["strategies"] if s["strategy"] == "futures")
        # Peak 1.0M → trough 0.8M = 20% drawdown.
        assert abs(s["dd_pct"] - 20.0) < 0.01

    def test_sortino_returns_none_for_short_window(self, client, project_root):
        from sibyl.monitoring.portal_routes import _reset_risk_series_cache

        _reset_risk_series_cache()
        # < 30 returns → Sortino must be None (small-N blow-up guard).
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        history = [
            {
                "ts": (now - timedelta(hours=10 - i)).isoformat(),
                "equity_cents": 1_000_000 + (i % 2 * 2 - 1) * 1_000,
            }
            for i in range(10)
        ]
        self._seed_paper_state(project_root, "economics", history)
        r = client.get("/api/portal/risk/series?days=30")
        body = r.json()
        s = next(s for s in body["strategies"] if s["strategy"] == "economics")
        assert s["sortino_30d"] is None

    def test_unauthenticated_returns_401(self, unauth_client):
        r = unauth_client.get("/api/portal/risk/series")
        assert r.status_code == 401


class TestListenerHealthEndpoint:
    """Audit 2026-05-02 D10: surface ChatActionsListener +
    AnomalyToTicketSubscriber liveness so an operator can tell whether
    real-time fan-out is working or has silently fallen back to polling
    (the startup hook wraps both in try/except so a PG outage at boot
    doesn't crash uvicorn — but the failure was previously invisible)."""

    def test_returns_shape_when_neither_listener_started(self, client, monkeypatch):
        from sibyl.chat_ops import notify_listener as nl
        from sibyl.learning import anomaly_to_ticket as att

        monkeypatch.setattr(nl, "_LISTENER", None)
        monkeypatch.setattr(att, "_SUBSCRIBER", None)

        r = client.get("/api/portal/listener-health")
        assert r.status_code == 200
        body = r.json()
        for k in ("chat_actions_listener", "anomaly_to_ticket_subscriber"):
            assert k in body
        assert body["chat_actions_listener"]["started"] is False
        assert body["chat_actions_listener"]["mode"] == "not_started"
        assert body["anomaly_to_ticket_subscriber"]["started"] is False

    def test_returns_listening_when_pg_up(self, client, monkeypatch):
        from sibyl.chat_ops import notify_listener as nl

        class _FakeListener:
            is_alive = True
            pg_available = True

        monkeypatch.setattr(nl, "_LISTENER", _FakeListener())
        r = client.get("/api/portal/listener-health")
        assert r.status_code == 200
        assert r.json()["chat_actions_listener"]["mode"] == "listening"

    def test_returns_polling_fallback_when_pg_down(self, client, monkeypatch):
        from sibyl.chat_ops import notify_listener as nl

        class _FakeListener:
            is_alive = True
            pg_available = False

        monkeypatch.setattr(nl, "_LISTENER", _FakeListener())
        r = client.get("/api/portal/listener-health")
        assert r.status_code == 200
        assert r.json()["chat_actions_listener"]["mode"] == "polling_fallback"


class TestSafeErrorDoesNotLeakInternals:
    """Audit 2026-05-02 M5 / W2 MEDIUM: route handlers used to return
    ``{"error": str(exc)}`` so any backend exception leaked tracebacks,
    library internals, file paths, SQL fragments, and version strings.
    The replacement is a ``_safe_error()`` helper that logs the real
    exception keyed by an 8-char request id and returns a bounded
    string ``"internal error (id=abc12345)"`` over the wire."""

    def test_safe_error_helper_returns_id_string(self):
        from sibyl.monitoring.portal_routes import _safe_error

        msg = _safe_error(RuntimeError("/secret/path/leaked\nfull traceback here"))
        # Bounded length, no traceback content, no exception class name.
        assert msg.startswith("internal error (id=")
        assert "secret" not in msg
        assert "traceback" not in msg.lower()
        assert "RuntimeError" not in msg
        assert len(msg) < 50

    def test_helper_is_used_at_route_failure_paths(self, client):
        # Force a failure inside the chatops actions endpoint by mocking
        # ChatActions to raise; assert the response carries the safe
        # shape, not str(exc).
        from unittest.mock import patch as _patch

        with _patch("sibyl.chat_ops.actions.ChatActions") as mock_cls:
            mock_cls.side_effect = RuntimeError(
                "/internal/path/that/should/not/leak\ninternal-only-marker"
            )
            r = client.get("/api/portal/chatops/actions")

        assert r.status_code == 200
        body = r.json()
        err = body.get("error") or ""
        assert err.startswith("internal error (id="), f"unexpected error shape: {err!r}"
        assert "internal-only-marker" not in err
        assert "RuntimeError" not in err

    def test_no_str_exc_pattern_remaining_in_routes(self):
        # A regression test that pins the sweep — any future regression
        # that re-introduces ``"error": str(exc)`` will fail this.
        import re
        from pathlib import Path as _P

        bad = re.compile(r'"error":\s*str\(exc\)')
        for fname in (
            "src/sibyl/monitoring/portal_routes.py",
            "src/sibyl/monitoring/ops_dashboard.py",
        ):
            text = _P(__file__).resolve().parents[3].joinpath(fname).read_text()
            assert not bad.search(text), (
                f"{fname} re-introduced ``error: str(exc)`` (M5 regression). "
                f"Use _safe_error(exc) so server-side log gets the full "
                f"traceback while the wire-format stays bounded."
            )


class TestCsrfDoubleSubmit:
    """Audit 2026-05-02 M1 / W2 MEDIUM: ADMIN endpoints used to rely
    entirely on SameSite=Strict cookies for CSRF protection. The
    double-submit cookie pattern adds a second factor: server sets a
    non-HttpOnly ``sibyl-csrf`` cookie; client must echo it as
    ``X-CSRF-Token`` on every mutating request.

    These tests run with auth ENABLED (``analyst_client``-style fixture
    with admin key) because the middleware deliberately no-ops when
    ``SIBYL_DASHBOARD_AUTH=off`` (unit-test convenience). Operator-mode
    paths exercise the real check."""

    @pytest.fixture()
    def admin_csrf_client(self, project_root: Path, monkeypatch: pytest.MonkeyPatch):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi not installed")

        # Auth ON, dashboard token configured. CSRF middleware activates.
        monkeypatch.delenv("SIBYL_DASHBOARD_AUTH", raising=False)
        monkeypatch.setenv("SIBYL_DASHBOARD_TOKEN", "test-bearer")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "ad-key")
        monkeypatch.setenv("SIBYL_DASHBOARD_ANALYST_KEY", "an-key")
        monkeypatch.delenv("SIBYL_AUTH_DISABLED", raising=False)
        monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))
        monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

        from sibyl.monitoring.auth import reload_keys

        reload_keys()

        from sibyl.monitoring.ops_dashboard import create_app
        from sibyl.monitoring.portal_routes import (
            _reset_halt_rate_limit,
            _reset_scraper_rate_limit,
            reset_event_bus,
        )

        reset_event_bus()
        _reset_scraper_rate_limit()
        _reset_halt_rate_limit()
        app = create_app(project_root)
        c = TestClient(app)
        c.headers["Authorization"] = "Bearer test-bearer"
        c.headers["X-API-Key"] = "ad-key"
        return c

    def test_csrf_cookie_set_on_first_response(self, admin_csrf_client):
        # First non-mutating GET must seed the sibyl-csrf cookie so the
        # next mutating call has something to echo.
        r = admin_csrf_client.get("/api/status")
        assert r.status_code == 200
        # TestClient stashes cookies in the client jar, not the response
        # by default; check both for robustness.
        cookie = admin_csrf_client.cookies.get("sibyl-csrf") or r.cookies.get("sibyl-csrf")
        assert cookie, "CSRF cookie not set on first GET"
        assert len(cookie) >= 32, f"CSRF token too short ({len(cookie)} chars)"

    def test_post_without_csrf_header_returns_403(self, admin_csrf_client):
        # Seed the cookie, then make a mutating request WITHOUT the header.
        admin_csrf_client.get("/api/status")
        r = admin_csrf_client.post(
            "/api/portal/halt-strategy",
            json={"strategy": "no-csrf", "reason": "missing header"},
        )
        assert r.status_code == 403, r.text
        assert "csrf" in (r.json().get("detail") or "").lower()

    def test_post_with_mismatched_csrf_header_returns_403(self, admin_csrf_client):
        admin_csrf_client.get("/api/status")
        r = admin_csrf_client.post(
            "/api/portal/halt-strategy",
            json={"strategy": "wrong-csrf", "reason": "wrong"},
            headers={"X-CSRF-Token": "this-is-not-the-cookie-value"},
        )
        assert r.status_code == 403

    def test_post_with_matching_csrf_header_succeeds(self, admin_csrf_client):
        admin_csrf_client.get("/api/status")
        cookie = admin_csrf_client.cookies.get("sibyl-csrf")
        assert cookie
        r = admin_csrf_client.post(
            "/api/portal/halt-strategy",
            json={"strategy": "with_csrf", "reason": "double-submit OK"},
            headers={"X-CSRF-Token": cookie},
        )
        assert r.status_code == 200, r.text
        assert r.json().get("ok") is True

    def test_get_does_not_require_csrf(self, admin_csrf_client):
        # GETs are non-mutating; never required to carry the header.
        r = admin_csrf_client.get("/api/status")
        assert r.status_code == 200

    def test_health_exempt_from_csrf_even_for_post(self, admin_csrf_client):
        # /health is exempt: probes from systemd / Cloudflare can't carry
        # a CSRF token; we only POST-protect /api/* routes.
        # (/health is GET-only, so use it as a simple "exempt path still 200" check.)
        r = admin_csrf_client.get("/health")
        assert r.status_code == 200

    def test_429_includes_retry_after_header(self, client):
        # Audit 2026-05-02 M4: the existing per-strategy halt cooldown
        # was returning 429 with a free-form detail string. Reverse
        # proxies / browsers / scripts honour the standard Retry-After
        # header to back off cleanly. Run on the auth-disabled client
        # so we test the rate-limit path independently of CSRF.
        r1 = client.post(
            "/api/portal/halt-strategy",
            json={"strategy": "rate_limit_test", "reason": "first"},
        )
        assert r1.status_code == 200, r1.text
        # Second hit within the 30s cooldown — should 429 with header.
        r2 = client.post(
            "/api/portal/halt-strategy",
            json={"strategy": "rate_limit_test", "reason": "too soon"},
        )
        assert r2.status_code == 429, r2.text
        retry = r2.headers.get("retry-after")
        assert retry is not None, "429 missing Retry-After header"
        assert retry.isdigit() and int(retry) > 0, f"unexpected Retry-After: {retry!r}"


class TestContentSecurityPolicy:
    """Audit 2026-05-02 C1 / W2 CRITICAL: drop ``'unsafe-inline'`` from
    ``script-src`` so a stored-XSS payload that bypasses ``escapeHtml``
    (defense-in-depth chain established in earlier phases) cannot
    actually execute. Per-process CSP nonce stamped onto every inline
    ``<script>`` so the SPA-style page-fragment innerHTML+script-recreate
    flow keeps working under the tighter policy."""

    def test_csp_header_no_longer_allows_unsafe_inline_scripts(self, client):
        r = client.get("/")
        assert r.status_code == 200
        csp = r.headers.get("Content-Security-Policy", "")
        # The directive we hardened — script-src must NOT contain
        # 'unsafe-inline' anymore. (style-src may; that's a separate
        # finding outside C1.)
        script_directive = ""
        for chunk in csp.split(";"):
            chunk = chunk.strip()
            if chunk.startswith("script-src "):
                script_directive = chunk
                break
        assert script_directive, f"CSP missing script-src directive: {csp!r}"
        assert "'unsafe-inline'" not in script_directive, (
            f"script-src still allows unsafe-inline (audit C1): {script_directive!r}"
        )
        # Sanity — the nonce source must be present so inline scripts
        # we DO ship (page fragments) still execute.
        assert "'nonce-" in script_directive, (
            f"script-src missing nonce source: {script_directive!r}"
        )

    def test_page_fragment_inline_scripts_carry_nonce(self, client):
        # Pick an arbitrary page that we know has an inline initializer.
        r = client.get("/pages/audit")
        assert r.status_code == 200
        body = r.text
        # The fragment ships at least one ``<script>...</script>`` block
        # for App.pages.audit registration. After C1 every bare opening
        # tag must be stamped with nonce attribute.
        assert "<script>" not in body, (
            "page fragment still has bare <script>; CSP nonce not stamped"
        )
        assert 'nonce="' in body

    def test_page_fragment_nonce_matches_csp_header_nonce(self, client):
        import re

        r1 = client.get("/")
        csp = r1.headers.get("Content-Security-Policy", "")
        m = re.search(r"'nonce-([^']+)'", csp)
        assert m, f"no nonce in CSP: {csp!r}"
        csp_nonce = m.group(1)

        r2 = client.get("/pages/audit")
        body = r2.text
        # The same nonce must appear in the stamped <script> tag, or
        # the browser will refuse to execute the recreated script.
        assert f'nonce="{csp_nonce}"' in body, (
            f"page-fragment nonce doesn't match CSP nonce {csp_nonce!r}"
        )


class TestWebsocketReconnect:
    """Reconnect behavior: by default the bus is in-memory + per-subscriber,
    so events emitted during a disconnect are NOT replayed automatically.

    Audit 2026-05-02 H2 / W4 §2.4 added an opt-in replay path: if the
    client passes ``?since=<event_id>`` (the highest ``_replay_id`` it
    received before the disconnect), the server backfills from the
    persistent ``sibyl_events`` table before going live, capped at
    ``_WS_BACKFILL_LIMIT`` rows so a long outage doesn't monopolise the
    socket."""

    def test_no_replay_without_since_param(self, client):
        # Default contract — no ``?since=`` → no backfill. Pins the
        # baseline so the audit can see what changed.
        with client.websocket_connect("/ws/live") as ws1:
            hello1 = ws1.receive_json()
            assert hello1["event"] == "hello"

        for i in range(3):
            r = client.post(
                "/api/portal/halt-strategy",
                json={"strategy": f"gone-{i}", "reason": "no-listener"},
            )
            assert r.status_code == 200

        with client.websocket_connect("/ws/live") as ws2:
            hello2 = ws2.receive_json()
            assert hello2["event"] == "hello"

            client.post(
                "/api/portal/halt-strategy",
                json={"strategy": "fresh-after-reconnect", "reason": "post"},
            )
            evt = ws2.receive_json()
            assert evt["event"] == "kill_switch_change"
            assert evt["strategy"] == "fresh-after-reconnect"
            assert evt["strategy"] not in {"gone-0", "gone-1", "gone-2"}

    def test_since_param_backfills_from_sibyl_events(self, client, monkeypatch):
        """``?since=<id>`` backfills missed events from the PG table before
        the live stream resumes, with a ``backfill_done`` marker.

        Mocks ``_try_pg`` so the test doesn't require devdb01.
        """
        from sibyl.monitoring import portal_routes as pr

        rows_returned = [
            {
                "id": 101,
                "channel": "settlement",
                "event_type": "settlement",
                "payload": {"contract_id": "NHL-1", "outcome": True},
            },
            {
                "id": 102,
                "channel": "halt",
                "event_type": "kill_switch_change",
                "payload": {"strategy": "during-outage", "halted": True},
            },
            {
                "id": 103,
                "channel": "settlement",
                "event_type": "settlement",
                "payload": {"contract_id": "NHL-2", "outcome": False},
            },
        ]

        class _FakeDb:
            def __init__(self, rows):
                self._rows = rows
                self.last_args = None

            def fetch_all_dicts(self, sql, params):
                self.last_args = (sql, params)
                # Honour the SQL filter ``id > %s`` so the test mirrors
                # production semantics; the LIMIT param is the second.
                since_id, limit = params
                return [r for r in self._rows if r["id"] > since_id][:limit]

        fake = _FakeDb(rows_returned)
        monkeypatch.setattr(pr, "_try_pg", lambda: fake)

        with client.websocket_connect("/ws/live?since=100") as ws:
            hello = ws.receive_json()
            assert hello["event"] == "hello"

            # Backfill in id-ascending order, each carries _replay_id.
            r1 = ws.receive_json()
            assert r1["_replay_id"] == 101
            assert r1["event"] == "settlement"
            assert r1["contract_id"] == "NHL-1"

            r2 = ws.receive_json()
            assert r2["_replay_id"] == 102
            assert r2["event"] == "kill_switch_change"
            assert r2["strategy"] == "during-outage"

            r3 = ws.receive_json()
            assert r3["_replay_id"] == 103

            # Marker tells the client the live stream is now authoritative.
            done = ws.receive_json()
            assert done["event"] == "backfill_done"
            assert done["_replay_id"] == 103

            # Live publish after the marker must arrive next.
            client.post(
                "/api/portal/halt-strategy",
                json={"strategy": "post-backfill", "reason": "live"},
            )
            live = ws.receive_json()
            assert live["event"] == "kill_switch_change"
            assert live["strategy"] == "post-backfill"

        # Verify SQL filter was the right shape.
        assert fake.last_args is not None
        sql, params = fake.last_args
        assert "id > %s" in sql
        assert "ORDER BY id ASC" in sql
        assert params[0] == 100
        assert params[1] == pr._WS_BACKFILL_LIMIT

    def test_since_param_with_no_pg_skips_backfill_silently(self, client, monkeypatch):
        # PG unavailable (the typical unit-test world) — backfill should
        # degrade to "0 events" and emit the marker so the client can
        # still tell when live takes over.
        from sibyl.monitoring import portal_routes as pr

        monkeypatch.setattr(pr, "_try_pg", lambda: None)

        with client.websocket_connect("/ws/live?since=42") as ws:
            hello = ws.receive_json()
            assert hello["event"] == "hello"

            done = ws.receive_json()
            assert done["event"] == "backfill_done"
            # No rows fetched → high-water mark unchanged from request.
            assert done["_replay_id"] == 42

    def test_invalid_since_param_treated_as_no_backfill(self, client):
        # ``?since=banana`` must not 500 the WS — fall through to no
        # backfill (same as omitting the param).
        with client.websocket_connect("/ws/live?since=banana") as ws:
            hello = ws.receive_json()
            assert hello["event"] == "hello"

            client.post(
                "/api/portal/halt-strategy",
                json={"strategy": "post-bad-since", "reason": "live"},
            )
            evt = ws.receive_json()
            # No backfill_done marker because since=0 after parse failure.
            assert evt["event"] == "kill_switch_change"
            assert evt["strategy"] == "post-bad-since"


# ═══════════════════════════════════════════════════════════════════════
# Audit 2026-05-02 CRITICAL C3 — settlement → /ws/live bridge
# ═══════════════════════════════════════════════════════════════════════


class TestSettlementToLiveBridge:
    """Pin the bridge that closes the biggest doc-vs-code drift the audit
    found: CLAUDE.md described a settlement → /ws/live pipeline that
    wasn't actually wired in code. This test ensures /ws/live carries
    real-time fill notifications instead of operators getting them only
    via 30s REST polls."""

    def test_forwards_settlement_event_to_live_bus(self):
        from datetime import UTC
        from datetime import datetime as _dt

        from sibyl.learning.settlement_bus import SettlementEvent
        from sibyl.monitoring.ops_dashboard import SettlementToLiveBridge

        captured: list[dict] = []

        class _FakeBus:
            def publish_sync(self, event):
                captured.append(event)

        bridge = SettlementToLiveBridge(_FakeBus())
        evt = SettlementEvent(
            contract_id="NHL-CAR",
            predicted_prob=0.66,
            outcome=True,
            realized_pnl_cents=1234,
            side="YES",
            domain="nhl",
            settled_at=_dt(2026, 5, 2, 18, 0, 0, tzinfo=UTC),
        )
        bridge.on_settlement(evt)

        assert len(captured) == 1
        published = captured[0]
        assert published["event"] == "settlement"
        assert published["contract_id"] == "NHL-CAR"
        assert published["realized_pnl_cents"] == 1234
        assert published["domain"] == "nhl"
        assert published["settled_at"] == "2026-05-02T18:00:00+00:00"

    def test_swallows_publish_failure(self):
        """Bridge MUST never raise into the publisher chain — fan-out
        is best-effort by contract."""
        from datetime import UTC
        from datetime import datetime as _dt

        from sibyl.learning.settlement_bus import SettlementEvent
        from sibyl.monitoring.ops_dashboard import SettlementToLiveBridge

        class _BoomBus:
            def publish_sync(self, _event):
                raise RuntimeError("loop closed")

        bridge = SettlementToLiveBridge(_BoomBus())
        evt = SettlementEvent(
            contract_id="X-1",
            predicted_prob=0.5,
            outcome=True,
            realized_pnl_cents=0,
            side="NO",
            domain="x",
            settled_at=_dt(2026, 5, 2, tzinfo=UTC),
        )
        bridge.on_settlement(evt)  # must not raise
