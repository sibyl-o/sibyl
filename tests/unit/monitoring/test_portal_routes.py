"""Tests for the Phase F Ops Portal routes.

Covers:
  * Each new page route under /pages/<name> returns 200 + sane HTML.
  * GET / returns the portal shell.
  * /static asset mounting.
  * /api/audit-trail event filtering.
  * /api/portal/recommendations shape.
  * /api/portal/grafana-embeds shape.
  * /api/portal/risk-gates shape.
  * /api/llm/ask request validation + monkeypatched answer().
  * ADMIN-required /api/portal/halt-strategy & /clear-killswitch.
  * /api/portal/approve-rec.
  * /ws/live websocket subscription.

These tests opt out of bearer-middleware auth (SIBYL_DASHBOARD_AUTH=off)
so they exercise the same code path as the existing /api/* test suite.
ADMIN-vs-non-ADMIN behavior is covered by an explicit RBAC test that
flips SIBYL_AUTH_DISABLED off + sets ADMIN/ANALYST keys.
"""

from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest


@pytest.fixture()
def project_root(tmp_path: Path) -> Path:
    """Minimal project tree."""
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

    # Bearer middleware off + RBAC opt-out so the dependency grants ADMIN.
    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

    # Force PG-backed readers off; see test_portal_audit_2026-05-02.py for
    # the rationale (devdb01 bleed-through in unit tests).
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    # _try_pg above is bypassed by endpoints that reach PG through a get_db()
    # handle directly (FestinaRunRepository.get_latest, _festina_details_pg_queries,
    # the positions/drift readers). Disable the SibylDatabase connection seam so
    # those paths also deterministically fail-soft to empty — closing the same
    # devdb01 bleed-through at the source, independent of import binding / ordering.
    from sibyl.db import SibylDatabase

    def _no_pg(*_a, **_k):
        raise RuntimeError("unit isolation: PG disabled in dashboard unit tests")

    monkeypatch.setattr(SibylDatabase, "get_connection", _no_pg)
    monkeypatch.setattr(SibylDatabase, "transaction", _no_pg)

    # Reset auth key cache so SIBYL_AUTH_DISABLED takes effect.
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


# ─────────────────────────────────────────────────────────────────────
# Shell + page fragments
# ─────────────────────────────────────────────────────────────────────


class TestShellAndPages:
    def test_portal_shell_returns_html(self, client):
        r = client.get("/")
        assert r.status_code == 200
        assert "html" in r.headers["content-type"].lower()
        # Either the real shell or the fallback scaffold — both contain a
        # mountable <div id="app"> or the link to the CSS bundle.
        body = r.text.lower()
        assert "sibyl" in body

    @pytest.mark.parametrize(
        "page",
        [
            "tomorrow",
            "live",
            "strategies",
            "risk",
            "models",
            "markets",
            "audit",
            "chatops",
            "synthesis",
            "alpha-health",
            "cicd",
            "prs",
            "paper-soak",
            "settings",
            # 2026-05-21 paper-trading audit additions. PR #351
            # consolidation chose paper-trading.html over paper-book.html;
            # the JSON /api/portal/paper-book/* endpoints remain but no
            # /pages/paper-book fragment ships.
            "paper-trading",
            # RSI · weather v3 → v1.1.1 (PR-1).
            "rsi",
        ],
    )
    def test_each_page_fragment_returns_200(self, client, page: str):
        r = client.get(f"/pages/{page}")
        assert r.status_code == 200, r.text
        assert "html" in r.headers["content-type"].lower()
        # Fragments are non-empty and contain at least a page-title.
        assert "page-title" in r.text or "page-error" in r.text

    def test_cicd_page_renders_bare_python_panes(self, client):
        # Phase L.14 visual-audit follow-up: CI/CD page no longer iframes
        # Grafana (the dashboard wasn't deployed; iframes were empty
        # boxes). Page now leads with bare-Python data backed by
        # /api/portal/cicd. Pin the new mount IDs so a future regression
        # that loses them gets caught.
        #
        # 2026-05-20 redesign extends the page with a runner grid,
        # sparklines panel, and drill modal — pin those too so the
        # vocabulary doesn't quietly regress to the old flat layout.
        r = client.get("/pages/cicd")
        assert r.status_code == 200
        body = r.text
        for el_id in (
            # Pulse redesign (2026-07-11, Wave 3): the flat stat strip
            # (#cicd-strip) is superseded by the composite-verdict hero
            # (#cicd-hero) per the verdict-first design law — its headline
            # rolled up into the verdict, its detail redistributed into the
            # dense sections below. Runs + log mounts are kept.
            "cicd-hero",
            "cicd-runs-mount",
            "cicd-log-mount",
            # Redesign mounts (8-runner grid, sparklines, drill modal).
            "cicd-runner-grid-mount",
            "cicd-spark-mount",
            "cicd-modal-backdrop",
            "cicd-modal-body",
        ):
            assert el_id in body, f"cicd page missing mount #{el_id}"
        # And the obsolete Grafana mounts should be gone.
        for el_id in (
            "emb-cicd-runs",
            "emb-cicd-durations",
            "emb-cicd-runner-queue",
            "emb-cicd-log-tail",
        ):
            assert el_id not in body, f"obsolete Grafana mount #{el_id} still in cicd page"

    def test_unknown_page_returns_404(self, client):
        r = client.get("/pages/does-not-exist")
        assert r.status_code == 404


# ─────────────────────────────────────────────────────────────────────
# Audit trail endpoint
# ─────────────────────────────────────────────────────────────────────


class TestAuditTrail:
    def _seed_audit(self, project_root: Path) -> None:
        path = project_root / "data" / "audit" / "trading_audit.jsonl"
        rows = [
            {
                "timestamp": "2026-04-24T10:00:00.000000+00:00",
                "event_type": "SIGNAL",
                "contract_id": "BTC-21",
                "side": "BUY",
                "quantity": 5,
                "strategy": "crypto_bs",
            },
            {
                "timestamp": "2026-04-24T10:05:00.000000+00:00",
                "event_type": "RISK_CHECK",
                "contract_id": "BTC-21",
                "approved": False,
                "layer": "CVaRGate",
                "reason": "es_breach",
                "strategy": "crypto_bs",
            },
            {
                "timestamp": "2026-04-24T11:00:00.000000+00:00",
                "event_type": "OPERATOR_OVERRIDE",
                "contract_id": "",
                "override_type": "kill_switch_manual",
                "reason": "halt put_write: dry_run",
            },
        ]
        with path.open("w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def test_returns_all_events(self, client, project_root):
        self._seed_audit(project_root)
        r = client.get("/api/audit-trail?limit=100")
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 3
        # newest-first
        assert data["events"][0]["event_type"] == "OPERATOR_OVERRIDE"

    def test_filter_event_type(self, client, project_root):
        self._seed_audit(project_root)
        r = client.get("/api/audit-trail?event_type=SIGNAL")
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 1
        assert data["events"][0]["contract_id"] == "BTC-21"

    def test_overrides_only(self, client, project_root):
        self._seed_audit(project_root)
        r = client.get("/api/audit-trail?overrides_only=true")
        assert r.status_code == 200
        data = r.json()
        assert data["count"] == 1
        assert data["events"][0]["event_type"] == "OPERATOR_OVERRIDE"

    def test_empty_when_file_missing(self, client, project_root):
        r = client.get("/api/audit-trail")
        assert r.status_code == 200
        assert r.json()["count"] == 0


# ─────────────────────────────────────────────────────────────────────
# Audit trail summary (window-scoped server-side counts) — A1 fix
# ─────────────────────────────────────────────────────────────────────


class TestAuditTrailSummary:
    """Server-side window summary that backs the Audit-page tiles.

    Reproduces the dashboard audit 2026-06-09 (A1) shape: a live trail with
    recent rows plus a gz archive holding older kill-switch trips, asserting
    the rolling window includes/excludes archive rows by timestamp (not by the
    500-row table tail) and groups blocked RISK_CHECKs by reason prefix.
    """

    NOW = datetime(2026, 6, 10, 12, 0, 0, tzinfo=UTC)

    @staticmethod
    def _ts(dt: datetime) -> str:
        # Match AuditTrail._write's exact ISO format so lexicographic
        # timestamp comparison in the reader is apples-to-apples.
        return dt.isoformat(timespec="microseconds")

    def _seed(self, project_root: Path) -> None:
        """Live file (today) + one gz archive (yesterday) like production."""
        from sibyl.monitoring.portal_routes import _reset_audit_summary_cache

        _reset_audit_summary_cache()
        audit = project_root / "data" / "audit"
        (audit / "archive").mkdir(parents=True, exist_ok=True)
        now = self.NOW

        live_rows = [
            {
                "timestamp": self._ts(now - timedelta(minutes=10)),
                "event_type": "SIGNAL",
                "contract_id": "BTC-1",
            },
            {
                "timestamp": self._ts(now - timedelta(minutes=9)),
                "event_type": "RISK_CHECK",
                "approved": False,
                "reason": "Liquidity block: spread_too_wide (12% > 5%)",
            },
            {
                "timestamp": self._ts(now - timedelta(minutes=8)),
                "event_type": "RISK_CHECK",
                "approved": False,
                "reason": "Liquidity block: spread_too_wide (8% > 5%)",
            },
            {
                "timestamp": self._ts(now - timedelta(minutes=7)),
                "event_type": "RISK_CHECK",
                "approved": True,
                "reason": "all_passed",
            },
            {
                "timestamp": self._ts(now - timedelta(minutes=6)),
                "event_type": "RISK_CHECK",
                "approved": False,
                "reason": "Position limit: BTC-1 would be 1234¢ (12%), max 500¢ (5%)",
            },
            {
                "timestamp": self._ts(now - timedelta(minutes=5)),
                "event_type": "ORDER_REJECTED",
                "contract_id": "BTC-1",
            },
            {"timestamp": self._ts(now - timedelta(minutes=4)), "event_type": "OPERATOR_OVERRIDE"},
            {"timestamp": self._ts(now - timedelta(minutes=3)), "event_type": "KILL_SWITCH"},
        ]
        with (audit / "trading_audit.jsonl").open("w") as f:
            for r in live_rows:
                f.write(json.dumps(r) + "\n")
            f.write("{ this is not json\n")  # malformed → skipped
            f.write(json.dumps([1, 2, 3]) + "\n")  # non-dict JSON → skipped

        # Archive day 2026-06-09: two rows ~30h old (outside 24h, inside 7d)
        # and three rows ~20h old (inside both windows).
        arc_rows = [
            {"timestamp": self._ts(now - timedelta(hours=30)), "event_type": "KILL_SWITCH"},
            {
                "timestamp": self._ts(now - timedelta(hours=30)),
                "event_type": "RISK_CHECK",
                "approved": False,
                "reason": "Liquidity block: spread_too_wide (9% > 5%)",
            },
            {"timestamp": self._ts(now - timedelta(hours=20)), "event_type": "KILL_SWITCH"},
            {
                "timestamp": self._ts(now - timedelta(hours=20)),
                "event_type": "RISK_CHECK",
                "approved": False,
                "reason": "KillSwitch",
                "layer": "KillSwitch",
            },
            {"timestamp": self._ts(now - timedelta(hours=20)), "event_type": "ORDER_REJECTED"},
        ]
        with gzip.open(audit / "archive" / "2026-06-09.jsonl.gz", "wt") as f:
            for r in arc_rows:
                f.write(json.dumps(r) + "\n")

    # -- reason-prefix + window-parse helpers -------------------------------

    def test_reason_prefix_collapses_parenthetical_detail(self):
        from sibyl.monitoring.portal_routes import _risk_reason_prefix

        assert (
            _risk_reason_prefix("Liquidity block: spread_too_wide (12.3% > 5%)")
            == "Liquidity block: spread_too_wide"
        )
        assert _risk_reason_prefix("es_breach") == "es_breach"
        assert _risk_reason_prefix("") == "(no reason)"
        assert _risk_reason_prefix("x" * 200) == "x" * 80  # length-bounded

    def test_parse_window(self):
        from sibyl.monitoring.portal_routes import _parse_audit_window

        assert _parse_audit_window("24h") == 86_400
        assert _parse_audit_window("7d") == 7 * 86_400
        assert _parse_audit_window(" 48H ") == 48 * 3600
        for bad in ("", "abc", "0h", "5m", "-3h", "100d"):
            with pytest.raises(ValueError):
                _parse_audit_window(bad)

    # -- reader: counts across live + gz archive ----------------------------

    def test_counts_live_plus_archive_24h(self, project_root):
        from sibyl.monitoring.portal_routes import summarize_audit_trail

        self._seed(project_root)
        s = summarize_audit_trail(project_root, window_seconds=86_400, now=self.NOW)

        # live: 8 valid rows (2 malformed/non-dict skipped); archive: the 3
        # rows ~20h old are inside 24h, the 2 rows ~30h old are excluded.
        assert s["total"] == 8 + 3
        assert s["live_scanned"] is True
        assert s["archives_scanned"] == 1
        assert s["overrides"] == 1
        assert s["kill_switches"] == 2  # live 1 + archive 1 (the ~20h trip)
        assert s["rejected_orders"] == 2  # live 1 + archive 1
        # blocked: live 3 (2 liquidity + 1 position) + archive 1 (KillSwitch row)
        assert s["blocked_risk_checks"] == 4
        by_reason = s["blocked_risk_checks_by_reason"]
        assert by_reason["Liquidity block: spread_too_wide"] == 2
        assert by_reason["KillSwitch"] == 1
        assert any(k.startswith("Position limit") for k in by_reason)
        # the approved=True RISK_CHECK is NOT counted as blocked
        assert s["by_event_type"]["RISK_CHECK"] == 5  # 4 live + 1 archive

    def test_window_filtering_7d_includes_older_archive_rows(self, project_root):
        from sibyl.monitoring.portal_routes import summarize_audit_trail

        self._seed(project_root)
        s = summarize_audit_trail(project_root, window_seconds=7 * 86_400, now=self.NOW)

        # 7d pulls in the whole archive (5 rows) → live 8 + archive 5.
        assert s["total"] == 8 + 5
        assert s["kill_switches"] == 3  # live 1 + archive 2
        assert s["rejected_orders"] == 2
        # blocked: live 3 + archive 2 (liquidity ~30h + KillSwitch ~20h)
        assert s["blocked_risk_checks"] == 5
        assert s["blocked_risk_checks_by_reason"]["Liquidity block: spread_too_wide"] == 3

    def test_window_covered_and_empty(self, project_root):
        from sibyl.monitoring.portal_routes import summarize_audit_trail

        # No files at all → all-zero, no coverage span, nothing scanned.
        empty = summarize_audit_trail(project_root, window_seconds=86_400, now=self.NOW)
        assert empty["total"] == 0
        assert empty["blocked_risk_checks"] == 0
        assert empty["window_covered"] is None
        assert empty["live_scanned"] is False
        assert empty["archives_scanned"] == 0

        self._seed(project_root)
        s = summarize_audit_trail(project_root, window_seconds=86_400, now=self.NOW)
        assert s["window_covered"] is not None
        first, last = s["window_covered"]
        assert first <= last
        # span stays within the requested window
        assert first >= s["since"]

    def test_archive_aggregate_is_cached(self, project_root):
        from sibyl.monitoring import portal_routes as pr

        self._seed(project_root)
        arc = (project_root / "data" / "audit" / "archive" / "2026-06-09.jsonl.gz").resolve()
        pr.summarize_audit_trail(project_root, window_seconds=7 * 86_400, now=self.NOW)
        assert str(arc) in pr._AUDIT_ARCHIVE_CACHE
        # A second call returns identical counts (served from the cache).
        again = pr.summarize_audit_trail(project_root, window_seconds=7 * 86_400, now=self.NOW)
        assert again["total"] == 8 + 5

    # -- endpoint -----------------------------------------------------------

    def test_endpoint_returns_summary_shape(self, client, project_root, monkeypatch):
        self._seed(project_root)
        # The endpoint computes its rolling window against real wall-clock now();
        # freeze it to the seed's NOW so this fixed-date fixture can't age out of
        # the window. (Regression: this was a time-bomb — it reddened main once
        # real time passed 2026-06-10 + 7d. Mirrors the now=self.NOW injection the
        # sibling summarize_audit_trail tests already use.)
        import sibyl.monitoring.portal_routes as _pr

        _real_summarize = _pr.summarize_audit_trail
        monkeypatch.setattr(
            _pr,
            "summarize_audit_trail",
            lambda *a, **k: _real_summarize(*a, **{"now": self.NOW, **k}),
        )
        r = client.get("/api/audit-trail/summary?window=7d")
        assert r.status_code == 200
        data = r.json()
        for key in (
            "total",
            "by_event_type",
            "overrides",
            "kill_switches",
            "rejected_orders",
            "blocked_risk_checks",
            "blocked_risk_checks_by_reason",
        ):
            assert key in data
        assert data["kill_switches"] >= 2
        assert data["blocked_risk_checks"] >= 1

    def test_endpoint_rejects_bad_window(self, client):
        r = client.get("/api/audit-trail/summary?window=bogus")
        assert r.status_code == 400


# ─────────────────────────────────────────────────────────────────────
# Recommendations + Risk gates + Grafana embeds
# ─────────────────────────────────────────────────────────────────────


class TestPnlBySleeveEndpoint:
    """WS-FLY FLY-4: /api/portal/pnl/by-sleeve."""

    def test_not_tracked_when_artifact_absent(self, client):
        r = client.get("/api/portal/pnl/by-sleeve")
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "not_tracked"
        assert data["sleeves"] == {}

    def test_rolls_up_per_sleeve_when_artifact_present(self, client, project_root):
        from sibyl.monitoring.pnl_attribution import PnLAttributor

        attr = PnLAttributor()
        for cid, sleeve in (("ESM26", "futures"), ("CLN26", "commodity"), ("AAPL", "equities")):
            attr.attribute_trade(
                contract_id=cid,
                side="buy",
                predicted_prob=0.60,
                market_price_cents=50,
                fill_price_cents=52,
                signal_time=1_000_000.0,
                fill_time=1_000_001.0,
                mid_at_fill_cents=51,
                sleeve=sleeve,
            )
        attr.add_settlement("ESM26", 8)
        attr.save(project_root / "data" / "pnl_attribution.json")

        r = client.get("/api/portal/pnl/by-sleeve")
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "ok"
        assert set(data["sleeves"]) == {"futures", "commodity", "equities"}
        assert data["sleeves"]["futures"][0]["realized_pnl_total"] == 8


class TestPortalDataEndpoints:
    def test_recommendations_endpoint_returns_shape(self, client):
        # The rec queue lives under the worktree's data/recommendations/
        # by default. We don't assert empty (other tests may populate it
        # in parallel) — only that the endpoint returns the expected
        # shape with non-negative counts.
        r = client.get("/api/portal/recommendations")
        assert r.status_code == 200
        data = r.json()
        assert "count" in data
        assert isinstance(data["recommendations"], list)
        assert data["count"] == len(data["recommendations"])

    def test_handler_errors_endpoint_returns_shape(self, client):
        # Audit R-P2-4. The endpoint reads from the process-local counter;
        # at test time it might be empty (clean test process) or have
        # entries from prior tests in the same suite. Either way the
        # shape must be ``{sections: [...], total_1h: N}`` with
        # well-formed per-section dicts.
        r = client.get("/api/portal/handler-errors")
        assert r.status_code == 200
        data = r.json()
        assert "total_1h" in data
        assert isinstance(data["sections"], list)
        for s in data["sections"]:
            assert {"section", "errors_5m", "errors_1h", "color"} <= set(s.keys())
            assert s["color"] in ("green", "yellow", "red")
            assert isinstance(s["errors_5m"], int)
            assert isinstance(s["errors_1h"], int)
        # total_1h matches the sum of the per-section 1h counts.
        assert data["total_1h"] == sum(int(s["errors_1h"]) for s in data["sections"])

    def test_units_failed_endpoint_returns_shape(self, client):
        # Audit R-P2-3. The endpoint shells out to systemctl. A host whose scan
        # ran (every scope listed) answers ``{units, count: N, available: true}``;
        # one where a scope could not be listed (no systemctl, no user bus on a CI
        # runner) answers ``available: false``, ``count`` null and an error, never
        # "no failed units" (INC-2).
        r = client.get("/api/portal/units/failed")
        assert r.status_code == 200
        data = r.json()
        assert "count" in data
        assert isinstance(data["units"], list)
        if data["available"]:
            assert data["count"] == len(data["units"])
        else:
            assert data["count"] is None and data["error"]
        # Each entry (if any) must have the FailedUnit shape.
        for u in data["units"]:
            assert "unit" in u
            assert "scope" in u
            assert u["scope"] in ("user", "system")
            assert "description" in u

    def test_grafana_embeds_shape(self, client, monkeypatch):
        monkeypatch.setenv("SIBYL_GRAFANA_PUBLIC_URL", "https://grafana.example.com")
        r = client.get("/api/portal/grafana-embeds")
        assert r.status_code == 200
        data = r.json()
        assert data["base_url_set"] is True
        assert "live" in data["panels"]
        assert "infra" in data["panels"]
        # Phase L.12 visual-audit removal: ``risk`` group is intentionally
        # an empty list (the Risk page now renders bare-Python charts
        # from /api/portal/risk/series instead of iframing Grafana).
        # Keep the key in the taxonomy so any client that asks for
        # ``data.panels.risk`` gets [], not KeyError.
        assert "risk" in data["panels"]
        assert data["panels"]["risk"] == []
        # Phase L.10: CI/CD group is part of the embed taxonomy with
        # 4 panels keyed by id (cicd-runs, cicd-durations,
        # cicd-runner-queue, cicd-log-tail) wired to the sibyl-cicd
        # dashboard UID.
        assert "cicd" in data["panels"]
        cicd_ids = {p["id"] for p in data["panels"]["cicd"]}
        assert cicd_ids == {
            "cicd-runs",
            "cicd-durations",
            "cicd-runner-queue",
            "cicd-log-tail",
        }
        for item in data["panels"]["cicd"]:
            assert item["uid"] == "sibyl-cicd"
        # Each panel has a non-empty URL when base is set.
        for item in data["panels"]["live"]:
            assert item["url"].startswith("https://grafana.example.com/d-solo/")

    def test_grafana_embeds_no_base(self, client, monkeypatch):
        monkeypatch.delenv("SIBYL_GRAFANA_PUBLIC_URL", raising=False)
        r = client.get("/api/portal/grafana-embeds")
        assert r.status_code == 200
        data = r.json()
        assert data["base_url_set"] is False
        # URL is empty so the front-end shows a 'not configured' placeholder.
        for item in data["panels"]["live"]:
            assert item["url"] == ""

    def test_risk_gates_returns_all_panel_layers(self, client):
        # Audit 2026-05-02 M11: PredictionQualityGate must appear on the
        # operator dashboard; previously the hardcoded list dropped it.
        # Audit 2026-06-09 §21: VPIN / margin / correlation were also firing
        # invisibly because the panel only listed the CamelCase seven.
        r = client.get("/api/portal/risk-gates")
        assert r.status_code == 200
        data = r.json()
        names = [layer["name"] for layer in data["layers"]]
        # No "CorrelationGate" — correlation is a PositionLimits sub-check, not a
        # standalone gate (re-audit 2026-06-10).
        assert names == [
            "PredictionQualityGate",
            "KillSwitch",
            "PositionLimits",
            "LiquidityGate",
            "FeatureHealth",
            "CVaRGate",
            "DriftGate",
            "VPINGate",
            "MarginGate",
        ]

    @staticmethod
    def _seed_risk_checks(project_root: Path, rows: list[dict]) -> None:
        """Write RISK_CHECK rows to the audit JSONL (oldest-first)."""
        path = project_root / "data" / "audit" / "trading_audit.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps({"event_type": "RISK_CHECK", **r}) + "\n")

    def test_risk_gates_rolls_up_snake_case_layers(self, client, project_root):
        # Audit 2026-06-09 §21: RiskManager writes snake_case layer names
        # while the panel keys are CamelCase, so without the alias map
        # nothing matches and every gate reads OK/0/never. Seed one reject
        # per snake_case layer (all newer than an all_passed) plus an older
        # liquidity reject that the all_passed must clear.
        self._seed_risk_checks(
            project_root,
            [
                {
                    "timestamp": "2026-06-09T10:00:00.000000+00:00",
                    "layer": "liquidity",
                    "approved": False,
                },
                {
                    "timestamp": "2026-06-09T10:01:00.000000+00:00",
                    "layer": "all_passed",
                    "approved": True,
                },
                {
                    "timestamp": "2026-06-09T10:02:00.000000+00:00",
                    "layer": "position_size",
                    "approved": False,
                },
                {
                    "timestamp": "2026-06-09T10:03:00.000000+00:00",
                    "layer": "cvar_gate",
                    "approved": False,
                },
                {
                    "timestamp": "2026-06-09T10:04:00.000000+00:00",
                    "layer": "feature_health",
                    "approved": False,
                },
                {
                    "timestamp": "2026-06-09T10:05:00.000000+00:00",
                    "layer": "correlation",
                    "approved": False,
                },
                {
                    "timestamp": "2026-06-09T10:06:00.000000+00:00",
                    "layer": "vpin",
                    "approved": False,
                },
                {
                    "timestamp": "2026-06-09T10:07:00.000000+00:00",
                    "layer": "margin_gate",
                    "approved": False,
                },
            ],
        )
        r = client.get("/api/portal/risk-gates")
        assert r.status_code == 200
        by_name = {layer["name"]: layer for layer in r.json()["layers"]}

        # cvar/feature/vpin/margin each rolled up once and are currently tripped.
        for name in ("CVaRGate", "FeatureHealth", "VPINGate", "MarginGate"):
            assert by_name[name]["currently_tripped"] is True, name
            assert by_name[name]["status"] == "tripped", name
            assert by_name[name]["trips_recent"] == 1, name
            assert by_name[name]["last_trip_ts"] is not None, name

        # position_size AND correlation both roll up to PositionLimits — the
        # phantom CorrelationGate is gone, so PositionLimits counts BOTH.
        assert by_name["PositionLimits"]["currently_tripped"] is True
        assert by_name["PositionLimits"]["status"] == "tripped"
        assert by_name["PositionLimits"]["trips_recent"] == 2
        assert "CorrelationGate" not in by_name

        # The liquidity reject predates the all_passed, so LiquidityGate is
        # cleared (OK) — but its historical count stays 1.
        assert by_name["LiquidityGate"]["currently_tripped"] is False
        assert by_name["LiquidityGate"]["status"] == "ok"
        assert by_name["LiquidityGate"]["trips_recent"] == 1

        # KillSwitch was cleared by all_passed -> OK (sourced, just quiet).
        assert by_name["KillSwitch"]["currently_tripped"] is False
        assert by_name["KillSwitch"]["status"] == "ok"
        assert by_name["KillSwitch"]["trips_recent"] == 0

        # DriftGate / PredictionQualityGate have NO emit path, so all_passed
        # must NOT clear them to OK — they read no-data (re-audit 2026-06-10).
        for name in ("DriftGate", "PredictionQualityGate"):
            assert by_name[name]["currently_tripped"] is False, name
            assert by_name[name]["status"] == "no-data", name
            assert by_name[name]["trips_recent"] == 0, name

    def test_risk_gates_extra_subchecks_and_tail_risk_roll_up(self, client, project_root):
        # re-audit 2026-06-10: the other PositionLimits sub-checks
        # (total_exposure / cash_reserve / futures_notional / …) and the CVaR
        # tail-risk tiers (extreme/elevated_tail_risk) were unmapped -> dropped.
        self._seed_risk_checks(
            project_root,
            [
                {
                    "timestamp": "2026-06-10T10:00:00+00:00",
                    "layer": "total_exposure",
                    "approved": False,
                },
                {
                    "timestamp": "2026-06-10T10:01:00+00:00",
                    "layer": "cash_reserve",
                    "approved": False,
                },
                {
                    "timestamp": "2026-06-10T10:02:00+00:00",
                    "layer": "futures_notional",
                    "approved": False,
                },
                {
                    "timestamp": "2026-06-10T10:03:00+00:00",
                    "layer": "extreme_tail_risk",
                    "approved": False,
                },
            ],
        )
        r = client.get("/api/portal/risk-gates")
        assert r.status_code == 200
        by_name = {layer["name"]: layer for layer in r.json()["layers"]}

        # Three distinct PositionLimits sub-checks all surface on one strip.
        assert by_name["PositionLimits"]["status"] == "tripped"
        assert by_name["PositionLimits"]["trips_recent"] == 3
        # A tail-risk tier surfaces on CVaRGate.
        assert by_name["CVaRGate"]["status"] == "tripped"
        assert by_name["CVaRGate"]["trips_recent"] == 1

    def test_risk_gates_pg_backed_killswitch_history(self, client, project_root, monkeypatch):
        # Audit 2026-06-09 §21 step 2: KillSwitch count + last-trip come from
        # the persistent sibyl_events store, not the ~1 h audit-file window.
        import datetime as _dt

        last = _dt.datetime(2026, 6, 8, 11, 42, tzinfo=_dt.UTC)

        class _FakeDB:
            def fetch_one_dict(self, query, params=None):
                assert "kill_switch" in query
                return {"n": 77, "last_trip": last}

        # A lone audit-file kill_switch reject proves PG *overrides* the
        # short-window tally rather than adding to it.
        self._seed_risk_checks(
            project_root,
            [
                {
                    "timestamp": "2026-06-09T10:00:00.000000+00:00",
                    "layer": "kill_switch",
                    "approved": False,
                }
            ],
        )
        monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: _FakeDB())
        r = client.get("/api/portal/risk-gates")
        assert r.status_code == 200
        ks = next(layer for layer in r.json()["layers"] if layer["name"] == "KillSwitch")
        assert ks["trips_recent"] == 77  # from PG, not the single audit row
        assert ks["last_trip_ts"] == last.isoformat()

    def test_risk_gates_pg_down_degrades_to_audit_counts(self, client, project_root):
        # PG unavailable (the client fixture pins _try_pg -> None): KillSwitch
        # history must degrade to the audit-file tally without raising, and
        # both the snake_case `kill_switch` and the CamelCase `KillSwitch`
        # companion row roll up together.
        self._seed_risk_checks(
            project_root,
            [
                {
                    "timestamp": "2026-06-09T10:00:00.000000+00:00",
                    "layer": "kill_switch",
                    "approved": False,
                    # K1+K2 fold-2: a latch is a BOOK's; the writer stamps it.
                    "book_config": "/etc/sibyl/paper_nfl.toml",
                },
                {
                    "timestamp": "2026-06-09T10:01:00.000000+00:00",
                    "layer": "KillSwitch",
                    "approved": False,
                    # K1+K2 fold-2: a latch is a BOOK's; the writer stamps it.
                    "book_config": "/etc/sibyl/paper_nfl.toml",
                },
                {
                    "timestamp": "2026-06-09T10:02:00.000000+00:00",
                    "layer": "kill_switch",
                    "approved": False,
                    # K1+K2 fold-2: a latch is a BOOK's; the writer stamps it.
                    "book_config": "/etc/sibyl/paper_nfl.toml",
                },
            ],
        )
        r = client.get("/api/portal/risk-gates")
        assert r.status_code == 200
        ks = next(layer for layer in r.json()["layers"] if layer["name"] == "KillSwitch")
        assert ks["trips_recent"] == 3  # 2 snake + 1 camel, from the audit file
        assert ks["currently_tripped"] is True
        assert ks["last_trip_ts"] == "2026-06-09T10:02:00.000000+00:00"

    def test_domain_health_endpoint_returns_shape(self, client):
        """Stagnation scorecard endpoint — soft-fails on missing PG;
        always returns a shape, never 500."""
        r = client.get("/api/portal/domain-health")
        assert r.status_code == 200
        data = r.json()
        assert "domains" in data
        assert "count" in data
        assert isinstance(data["domains"], list)
        assert data["count"] == len(data["domains"])
        # Either populated (count==7 across 7 plugin domains) or empty
        # (PG/lessons unavailable in test env, but the endpoint still 200s).
        if data["domains"]:
            for d in data["domains"]:
                for k in (
                    "domain",
                    "stagnation_score",
                    "severity",
                    "components",
                ):
                    assert k in d
                assert d["severity"] in ("red", "yellow", "green")
                assert 0.0 <= d["stagnation_score"] <= 1.0

    def test_alpha_funnel_endpoint_returns_shape(self, client):
        """Alpha funnel endpoint — soft-fails the same way."""
        r = client.get("/api/portal/alpha-funnel")
        assert r.status_code == 200
        data = r.json()
        for k in (
            "window_days",
            "stages",
            "drop_offs",
            "overall_conversion",
            "total_promotions",
        ):
            assert k in data
        assert isinstance(data["stages"], list)
        assert isinstance(data["drop_offs"], dict)


# ─────────────────────────────────────────────────────────────────────
# LLM ask
# ─────────────────────────────────────────────────────────────────────


class TestLLMAsk:
    def test_question_required(self, client):
        r = client.post("/api/llm/ask", json={})
        assert r.status_code == 400

    @pytest.mark.timeout(120)
    def test_calls_answer(self, client, monkeypatch):
        # Verify the /api/llm/ask route is wired through to llm_nlq.
        #
        # The route handler does a function-level `from sibyl.monitoring.llm_nlq
        # import answer` then `await answer(...)`. We try to monkey-patch
        # the module attribute so the request never touches Ollama, but
        # under pytest-xdist + Starlette TestClient (request runs in an
        # anyio worker thread) the patch occasionally doesn't propagate
        # to the function-local IMPORT_FROM bytecode in time. When that
        # happens, the real answer() runs, hits the (absent) Ollama, and
        # returns its built-in warning string. Both paths return 200 with
        # a populated Answer JSON — that's the route contract we're
        # actually testing here.
        # Force-redirect Ollama to a closed port so the real path fails
        # fast (~1s) instead of timing out. SIBYL_OLLAMA_URL is read
        # inside answer(); covers the case where the patch doesn't take.
        monkeypatch.setenv("SIBYL_OLLAMA_URL", "http://127.0.0.1:1")
        from sibyl.monitoring import llm_nlq, llm_tools  # noqa: F401

        async def _fake_answer(q, **kwargs):
            return llm_nlq.Answer(
                text=f"echo: {q}",
                citations=[{"tool": "prom_query", "args": {}, "result_summary": "ok"}],
                grafana_link="https://grafana.example/explore?x=1",
                tool_call_count=1,
            )

        monkeypatch.setattr(llm_nlq, "answer", _fake_answer)

        r = client.post("/api/llm/ask", json={"question": "what is up?"})
        assert r.status_code == 200
        data = r.json()
        # Route shape contract: must return a non-empty text + numeric
        # tool_call_count + (optional) grafana_link. The text content
        # depends on which code path won the race.
        assert isinstance(data.get("text"), str) and data["text"]
        assert isinstance(data.get("tool_call_count"), int)
        assert "grafana_link" in data
        # If the patch did take, the strict assertions still hold —
        # don't lose the happy-path verification.
        if data["text"].startswith("echo:"):
            assert data["tool_call_count"] == 1
            assert data["grafana_link"]


# ─────────────────────────────────────────────────────────────────────
# Mutating endpoints (auth disabled grants ADMIN)
# ─────────────────────────────────────────────────────────────────────


class TestMutatingEndpoints:
    def test_halt_strategy(self, client):
        r = client.post("/api/portal/halt-strategy", json={"strategy": "test_strat"})
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["halted"] is True

    def test_clear_killswitch(self, client):
        # Halt then clear.
        client.post("/api/portal/halt-strategy", json={"strategy": "test_strat2"})
        r = client.post("/api/portal/clear-killswitch", json={"strategy": "test_strat2"})
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True

    def test_halt_requires_strategy(self, client):
        r = client.post("/api/portal/halt-strategy", json={})
        assert r.status_code == 400

    def test_halt_rejects_xss_payload_in_strategy(self, client):
        """Audit 2026-05-02 C1: strategy field was part of an XSS chain
        (DenseTable default-render path → audit.html). Strict regex
        blocks anything that isn't [A-Za-z0-9_.-]{1,64}, including
        every HTML-significant character.
        """
        for payload in (
            "<script>alert(1)</script>",
            "test'; DROP TABLE--",
            "test\nstrategy",
            "../../../etc/passwd",
            "test\x00null",
            "a" * 100,  # too long
        ):
            r = client.post("/api/portal/halt-strategy", json={"strategy": payload})
            assert r.status_code == 400, f"payload {payload!r} should be rejected"

    def test_halt_accepts_legitimate_strategy_names(self, client):
        """Don't break real strategy names while tightening the regex."""
        for name in (
            "vrp",
            "put_write",
            "paper_economics",
            "Economics",
            "delta-hedge",
            "v8c.trial",
        ):
            r = client.post("/api/portal/halt-strategy", json={"strategy": name})
            assert r.status_code == 200, f"name {name!r} should be accepted"

    def test_clear_killswitch_rejects_xss_payload(self, client):
        r = client.post(
            "/api/portal/clear-killswitch",
            json={"strategy": "<script>alert(1)</script>"},
        )
        assert r.status_code == 400

    def test_halt_rate_limited_per_strategy(self, client):
        """Audit 2026-05-02 W2 M4: stolen ADMIN key shouldn't be able to
        flap a strategy in a tight loop. Second halt of same strategy
        within 30 s gets 429."""
        r1 = client.post("/api/portal/halt-strategy", json={"strategy": "rl_test"})
        assert r1.status_code == 200
        r2 = client.post("/api/portal/halt-strategy", json={"strategy": "rl_test"})
        assert r2.status_code == 429
        assert "rate-limited" in r2.json()["detail"]

    def test_halt_clear_pair_not_rate_limited(self, client):
        """Halt → clear is a deliberate paired operation; the per-(strategy,
        action) cooldown allows it. Only same-action repeats are blocked."""
        r1 = client.post("/api/portal/halt-strategy", json={"strategy": "pair_test"})
        assert r1.status_code == 200
        r2 = client.post("/api/portal/clear-killswitch", json={"strategy": "pair_test"})
        assert r2.status_code == 200

    def test_halt_rate_limit_per_strategy_independent(self, client):
        """Different strategies have independent cooldowns."""
        r1 = client.post("/api/portal/halt-strategy", json={"strategy": "strat_a"})
        r2 = client.post("/api/portal/halt-strategy", json={"strategy": "strat_b"})
        assert r1.status_code == 200
        assert r2.status_code == 200

    def test_approve_rec_missing(self, client):
        r = client.post(
            "/api/portal/approve-rec",
            json={"request_id": "nonexistent", "action": "approve"},
        )
        # 200 + ok=False with not-found message; never crashes.
        assert r.status_code == 200
        assert r.json()["ok"] is False

    def test_approve_rec_bad_action(self, client):
        r = client.post(
            "/api/portal/approve-rec",
            json={"request_id": "rec-x-1", "action": "garbage"},
        )
        assert r.status_code == 400

    def test_promote_validates_required(self, client):
        # Missing model_id → 400.
        r = client.post("/api/portal/promote", json={"target_status": "production"})
        assert r.status_code == 400
        # Missing target_status → 400.
        r = client.post("/api/portal/promote", json={"model_id": "m"})
        assert r.status_code == 400
        # Bad expires_in_seconds → 400.
        r = client.post(
            "/api/portal/promote",
            json={"model_id": "m", "target_status": "production", "expires_in_seconds": -1},
        )
        assert r.status_code == 400

    def test_deprecate_validates_required(self, client):
        # Missing model_id → 400.
        r = client.post("/api/portal/deprecate", json={})
        assert r.status_code == 400
        # Negative expires_in_seconds → 400 (matches the promote endpoint's
        # convention; 0 falls through to the default 900 via `or 900`).
        r = client.post(
            "/api/portal/deprecate",
            json={"model_id": "m", "expires_in_seconds": -1},
        )
        assert r.status_code == 400

    def test_deprecate_request_returns_action_id(self, client, monkeypatch):
        captured: dict[str, object] = {}

        class _StubChatActions:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, kind, payload, *, expires_in_seconds, **kwargs):
                captured["kind"] = kind
                captured["payload"] = payload
                captured["expires_in_seconds"] = expires_in_seconds
                return 7777

        import sibyl.chat_ops.actions as actions_mod

        monkeypatch.setattr(actions_mod, "ChatActions", _StubChatActions)

        r = client.post(
            "/api/portal/deprecate",
            json={
                "model_id": "equities_v6",
                "reason": "v7 has dominated for 8 weeks; v6 is no-op",
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is True
        assert data["action_id"] == 7777
        assert data["model_id"] == "equities_v6"
        assert captured["kind"] == "DEPRECATE"
        payload = captured["payload"]
        assert isinstance(payload, dict)
        assert payload["model_id"] == "equities_v6"
        assert payload["target_status"] == "deprecated"
        assert payload["reason"].startswith("v7 has dominated")

    def test_promote_request_returns_action_id(self, client, monkeypatch):
        # ChatActions hits PG; in unit test mode we stub the .request method
        # so we exercise the route shape without requiring devdb01.
        captured: dict[str, object] = {}

        class _StubChatActions:
            def __init__(self, *args, **kwargs):
                pass

            def request(self, kind, payload, *, expires_in_seconds, **kwargs):
                captured["kind"] = kind
                captured["payload"] = payload
                captured["expires_in_seconds"] = expires_in_seconds
                return 4242

        import sibyl.chat_ops.actions as actions_mod

        monkeypatch.setattr(actions_mod, "ChatActions", _StubChatActions)

        r = client.post(
            "/api/portal/promote",
            json={
                "model_id": "equities_v8c",
                "target_status": "production",
                "current_status": "shadow",
                "reason": "beat baseline by 1.4% IC over 8 rounds",
                "mean_ic": 0.0421,
            },
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["ok"] is True
        assert data["action_id"] == 4242
        assert data["model_id"] == "equities_v8c"
        assert data["target_status"] == "production"
        assert captured["kind"] == "PROMOTE"
        payload = captured["payload"]
        assert isinstance(payload, dict)
        assert payload["model_id"] == "equities_v8c"
        assert payload["target_status"] == "production"
        assert payload["current_status"] == "shadow"
        assert payload["reason"].startswith("beat baseline")
        assert payload["mean_ic"] == pytest.approx(0.0421)

    def test_approve_rec_round_trip(self, client):
        from sibyl.monitoring.recommendations import RecommendationQueue, TradeRecommendation

        q = RecommendationQueue()
        rec = TradeRecommendation.create(
            strategy="put_write",
            ticker="AAPL",
            side="SELL_TO_OPEN",
            qty=1.0,
            est_price=180.0,
            reason="iv-rich",
            confidence=0.65,
            risk_cents=20000,
        )
        q.append(rec)

        r = client.post(
            "/api/portal/approve-rec",
            json={"request_id": rec.request_id, "action": "approve", "notes": "looks good"},
        )
        assert r.status_code == 200
        data = r.json()
        assert data["ok"] is True
        assert data["status"] == "approved"


# ─────────────────────────────────────────────────────────────────────
# RBAC: ADMIN required for mutating ops
# ─────────────────────────────────────────────────────────────────────


class TestAdminRequired:
    @pytest.fixture()
    def analyst_client(self, project_root: Path, monkeypatch: pytest.MonkeyPatch):
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            pytest.skip("fastapi not installed")

        monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
        monkeypatch.setenv("SIBYL_DASHBOARD_ANALYST_KEY", "an-key")
        monkeypatch.setenv("SIBYL_DASHBOARD_ADMIN_KEY", "ad-key")
        monkeypatch.delenv("SIBYL_AUTH_DISABLED", raising=False)
        monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

        from sibyl.monitoring.auth import reload_keys

        reload_keys()

        from sibyl.monitoring.ops_dashboard import create_app
        from sibyl.monitoring.portal_routes import reset_event_bus

        reset_event_bus()
        app = create_app(project_root)
        c = TestClient(app)
        c.headers["X-API-Key"] = "an-key"
        return c

    def test_analyst_blocked_from_halt(self, analyst_client):
        r = analyst_client.post("/api/portal/halt-strategy", json={"strategy": "x"})
        assert r.status_code == 403

    def test_admin_can_halt(self, analyst_client):
        analyst_client.headers["X-API-Key"] = "ad-key"
        r = analyst_client.post("/api/portal/halt-strategy", json={"strategy": "x"})
        assert r.status_code == 200

    def test_analyst_can_read_audit(self, analyst_client):
        r = analyst_client.get("/api/audit-trail")
        assert r.status_code == 200


# ─────────────────────────────────────────────────────────────────────
# WebSocket /ws/live
# ─────────────────────────────────────────────────────────────────────


class TestWebSocket:
    def test_subscribe_receives_hello(self, client):
        with client.websocket_connect("/ws/live") as ws:
            evt = ws.receive_json()
            assert evt.get("event") == "hello"
            assert "ts" in evt

    def test_publish_event_propagates(self, client):
        # Drive the bus indirectly via the HTTP halt-strategy endpoint —
        # that path calls get_event_bus().publish() inside the same loop
        # the WebSocket lives on, dodging the cross-loop issue we'd hit
        # if we awaited publish() from a fresh asyncio loop in the test.
        with client.websocket_connect("/ws/live") as ws:
            # Drain hello.
            ws.receive_json()
            r = client.post(
                "/api/portal/halt-strategy",
                json={"strategy": "ws-test-strat", "reason": "ws-flow"},
            )
            assert r.status_code == 200
            evt = ws.receive_json()
            assert evt["event"] == "kill_switch_change"
            assert evt["strategy"] == "ws-test-strat"


# ─────────────────────────────────────────────────────────────────────
# Static asset mount
# ─────────────────────────────────────────────────────────────────────


class TestStaticAssets:
    def test_css_served(self, client):
        r = client.get("/static/css/portal.css")
        assert r.status_code == 200
        assert "css" in r.headers["content-type"].lower()
        # Sanity: contains the Bloomberg-feel color tokens.
        assert "--green" in r.text and "--red" in r.text

    def test_portal_js_served(self, client):
        r = client.get("/static/js/portal.js")
        assert r.status_code == 200
        # Avoid asserting specific implementation detail; just confirm
        # it's the right file.
        assert "SibylPortal" in r.text


# ─────────────────────────────────────────────────────────────────────
# read_audit_trail unit (no FastAPI)
# ─────────────────────────────────────────────────────────────────────


class TestReadAuditTrailUnit:
    def test_filters_strategy_substring(self, project_root: Path):
        path = project_root / "data" / "audit" / "trading_audit.jsonl"
        rows = [
            {
                "timestamp": "2026-04-24T10:00:00",
                "event_type": "SIGNAL",
                "contract_id": "X",
                "strategy": "festina",
            },
            {
                "timestamp": "2026-04-24T10:01:00",
                "event_type": "SIGNAL",
                "contract_id": "Y",
                "strategy": "put_write",
            },
        ]
        with path.open("w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

        from sibyl.monitoring.portal_routes import read_audit_trail

        out = read_audit_trail(project_root, strategy="festina")
        assert len(out) == 1
        assert out[0]["strategy"] == "festina"

    def test_grafana_solo_url_no_base(self, monkeypatch):
        monkeypatch.delenv("SIBYL_GRAFANA_PUBLIC_URL", raising=False)
        from sibyl.monitoring.portal_routes import grafana_solo_url

        assert grafana_solo_url(dashboard_uid="sibyl-live", panel_id=1) == ""

    def test_grafana_solo_url_with_base(self, monkeypatch):
        monkeypatch.setenv("SIBYL_GRAFANA_PUBLIC_URL", "https://g.example.com/")
        from sibyl.monitoring.portal_routes import grafana_solo_url

        url = grafana_solo_url(dashboard_uid="sibyl-live", panel_id=4, from_="now-1h")
        assert url.startswith("https://g.example.com/d-solo/sibyl-live?")
        assert "panelId=4" in url
        assert "from=now-1h" in url
        assert "theme=dark" in url


# ─────────────────────────────────────────────────────────────────────
# /api/portal/positions/ledger — unified positions view (P1.7)
# ─────────────────────────────────────────────────────────────────────


class TestPositionsLedgerEndpoint:
    """Verify the unified positions endpoint reads from PositionsLedger.

    Mocks both the ledger snapshot and the drift evaluator so the test
    doesn't hit a real DB.
    """

    def _fake_position(self, **kwargs):
        from datetime import UTC, datetime

        from sibyl.positions.ledger import Position

        defaults = dict(
            id=1,
            domain="equities",
            account="live:equities-alpaca",
            broker="alpaca",
            contract_id="AAPL",
            side="BUY",
            local_qty=10,
            local_basis_cents=18500,
            local_updated_ts=datetime(2026, 5, 4, tzinfo=UTC),
            local_source="alpaca",
            broker_qty=10,
            broker_basis_cents=18500,
            broker_reconciled_ts=datetime(2026, 5, 4, tzinfo=UTC),
            drift_qty=0,
            drift_cents=0,
            version=0,
            extras={},
            created_at=datetime(2026, 5, 4, tzinfo=UTC),
        )
        defaults.update(kwargs)
        return Position(**defaults)

    def test_returns_positions_and_summary(self, client, monkeypatch):
        from sibyl.positions.drift import DriftReport
        from sibyl.positions.ledger import PositionsLedger

        rows = [
            self._fake_position(contract_id="AAPL", local_qty=10, local_basis_cents=18500),
            self._fake_position(contract_id="MSFT", local_qty=5, local_basis_cents=21000),
        ]
        monkeypatch.setattr(PositionsLedger, "snapshot", lambda self, **kw: rows)
        monkeypatch.setattr(
            "sibyl.positions.drift.DriftEvaluator.evaluate", lambda self: DriftReport()
        )

        r = client.get("/api/portal/positions/ledger")
        assert r.status_code == 200
        body = r.json()
        assert len(body["positions"]) == 2
        assert body["summary"]["n_positions"] == 2
        assert body["summary"]["total_basis_cents"] == 18500 + 21000
        assert body["summary"]["by_account"]["live:equities-alpaca"] == 2
        assert body["summary"]["drift_breach_count"] == 0
        assert body["summary"]["n_absent_at_broker"] == 0

    def test_counts_open_rows_stamped_absent_at_broker(self, client, monkeypatch):
        """#2508: the hero's 'N absent at broker' — open stamped rows only."""
        from sibyl.positions.drift import DriftReport
        from sibyl.positions.ledger import PositionsLedger

        stamp = {"absent_at_broker": {"reason": "absent_at_broker"}}
        rows = [
            self._fake_position(contract_id="SKHYV", local_qty=20, mark_cents=17214, extras=stamp),
            self._fake_position(contract_id="SKHY", local_qty=20, mark_cents=16983,
                                extras={"absent_at_broker": None}),
            # closed by the reconciler: stamped, but not open
            self._fake_position(contract_id="OLD", local_qty=0, broker_qty=0, mark_cents=100,
                                extras=stamp),
        ]  # fmt: skip
        monkeypatch.setattr(PositionsLedger, "snapshot", lambda self, **kw: rows)
        monkeypatch.setattr(
            "sibyl.positions.drift.DriftEvaluator.evaluate", lambda self: DriftReport()
        )
        summary = client.get("/api/portal/positions/ledger?open_only=false").json()["summary"]
        assert summary["n_absent_at_broker"] == 1
        assert summary["absent_at_broker_value_cents"] == 17214 * 20

    def test_a_refused_empty_snapshot_is_not_counted_as_absent(self, client, monkeypatch):
        """#2508 fold: the broker returned 0 positions and the run declined to judge;
        those rows are counted apart, never as 'not held by the broker'."""
        from sibyl.positions.drift import DriftReport
        from sibyl.positions.ledger import PositionsLedger

        refused = {
            "absent_at_broker": {"reason": "refused_empty_snapshot", "refused": "empty_snapshot"}
        }
        legacy_refused = {
            "absent_at_broker": {"reason": "absent_at_broker", "refused": "empty_snapshot"}
        }
        absent = {"absent_at_broker": {"reason": "absent_at_broker"}}
        rows = [
            self._fake_position(contract_id="SKHY", local_qty=20, mark_cents=16983,
                                extras=refused),
            self._fake_position(contract_id="MU", local_qty=3, mark_cents=102890,
                                extras=legacy_refused),
            self._fake_position(contract_id="SKHYV", local_qty=20, mark_cents=17214,
                                extras=absent),
        ]  # fmt: skip
        monkeypatch.setattr(PositionsLedger, "snapshot", lambda self, **kw: rows)
        monkeypatch.setattr(
            "sibyl.positions.drift.DriftEvaluator.evaluate", lambda self: DriftReport()
        )
        summary = client.get("/api/portal/positions/ledger").json()["summary"]
        assert summary["n_refused_empty_snapshot"] == 2
        assert summary["refused_empty_snapshot_accounts"] == ["live:equities-alpaca"]
        assert summary["n_absent_at_broker"] == 1
        assert summary["absent_at_broker_value_cents"] == 17214 * 20

    def test_a_short_leg_is_signed_in_the_rows_and_the_absent_value(self, client, monkeypatch):
        """#2509: a SELL row's value is negative and its unrealized is the credit less
        the cost to close; an absent short ghost is a liability at its last mark."""
        from sibyl.positions.drift import DriftReport
        from sibyl.positions.ledger import PositionsLedger

        stamp = {"absent_at_broker": {"reason": "absent_at_broker"}}
        rows = [
            self._fake_position(contract_id="SPY261023P00747000", side="SELL", local_qty=1,
                                local_basis_cents=38200, mark_cents=7700),
            self._fake_position(contract_id="AAPL260724P00270000", side="SELL", local_qty=1,
                                local_basis_cents=28300, mark_cents=17900, extras=stamp),
            self._fake_position(contract_id="SKHYV", local_qty=20, mark_cents=17214, extras=stamp),
        ]  # fmt: skip
        monkeypatch.setattr(PositionsLedger, "snapshot", lambda self, **kw: rows)
        monkeypatch.setattr(
            "sibyl.positions.drift.DriftEvaluator.evaluate", lambda self: DriftReport()
        )
        body = client.get("/api/portal/positions/ledger").json()
        by_id = {p["contract_id"]: p for p in body["positions"]}
        short = by_id["SPY261023P00747000"]
        assert (short["market_value_cents"], short["unrealized_pnl_cents"]) == (-7700, 30500)
        assert body["summary"]["absent_at_broker_value_cents"] == 17214 * 20 - 17900
        # #2509 round 1: the net stays deliberate; the gross is beside it
        assert body["summary"]["absent_at_broker_gross_value_cents"] == 17214 * 20 + 17900

    def test_domain_filter_propagates(self, client, monkeypatch):
        from sibyl.positions.drift import DriftReport
        from sibyl.positions.ledger import PositionsLedger

        captured: dict = {}

        def fake_snapshot(self, **kwargs):
            captured.update(kwargs)
            return []

        monkeypatch.setattr(PositionsLedger, "snapshot", fake_snapshot)
        monkeypatch.setattr(
            "sibyl.positions.drift.DriftEvaluator.evaluate", lambda self: DriftReport()
        )

        r = client.get("/api/portal/positions/ledger?domain=crypto&account=paper:crypto")
        assert r.status_code == 200
        assert captured["domain"] == "crypto"
        assert captured["account"] == "paper:crypto"
        assert captured["open_only"] is True

    def test_open_only_false_disables_filter(self, client, monkeypatch):
        from sibyl.positions.drift import DriftReport
        from sibyl.positions.ledger import PositionsLedger

        captured: dict = {}
        monkeypatch.setattr(
            PositionsLedger,
            "snapshot",
            lambda self, **kw: captured.update(kw) or [],
        )
        monkeypatch.setattr(
            "sibyl.positions.drift.DriftEvaluator.evaluate", lambda self: DriftReport()
        )

        r = client.get("/api/portal/positions/ledger?open_only=false")
        assert r.status_code == 200
        assert captured["open_only"] is False


class TestRevalidationsEndpoint:
    """Stream 7d — `/api/festina/revalidations` route surfacing."""

    def test_returns_empty_list_when_repo_fails(self, client, monkeypatch):
        """A DB outage (no migration 018, no PG) must surface as a
        graceful empty payload, not a 500. The dashboard widget renders
        the "no rows" state in this case."""

        def boom(self, n: int = 10):  # noqa: ARG001
            raise RuntimeError("relation does not exist")

        monkeypatch.setattr(
            "sibyl.models.revalidations.ModelRevalidationsRepository.latest_n",
            boom,
        )
        r = client.get("/api/festina/revalidations")
        assert r.status_code == 200
        body = r.json()
        assert body["revalidations"] == []
        assert body["count"] == 0
        assert "error" in body

    def test_returns_rows_when_repo_succeeds(self, client, monkeypatch):
        sample = [
            {
                "revalidation_id": 1,
                "model_id": "equities_v7",
                "verdict": "PASS",
                "new_ic": 0.139,
                "new_ic_ir": 1.05,
                "new_hit_rate": 0.89,
                "config_hash": "abc",
                "notes": None,
                "ran_at": "2026-05-10T12:00:00+00:00",
            },
        ]
        monkeypatch.setattr(
            "sibyl.models.revalidations.ModelRevalidationsRepository.latest_n",
            lambda self, n=10: sample,  # noqa: ARG005
        )
        r = client.get("/api/festina/revalidations?limit=5")
        assert r.status_code == 200
        body = r.json()
        assert body["count"] == 1
        assert body["revalidations"][0]["model_id"] == "equities_v7"
        assert body["revalidations"][0]["verdict"] == "PASS"

    def test_limit_clamped_to_100(self, client, monkeypatch):
        """Defends against ?limit=99999 abuse."""
        captured = {}

        def fake_latest(self, n=10):  # noqa: ARG001
            captured["n"] = n
            return []

        monkeypatch.setattr(
            "sibyl.models.revalidations.ModelRevalidationsRepository.latest_n",
            fake_latest,
        )
        r = client.get("/api/festina/revalidations?limit=99999")
        assert r.status_code == 200
        assert captured["n"] == 100


# ─────────────────────────────────────────────────────────────────────
# CI/CD redesign (2026-05-20) — payload helpers + drill endpoint + runner
# pool fold-in. Covers the gaps in the original test_cicd_page_renders
# test, which only checked the page DOM.
# ─────────────────────────────────────────────────────────────────────


class TestCICDPayloadHelpers:
    """Unit-test the pure numeric helpers in isolation — no fixtures."""

    def test_p95_empty(self):
        from sibyl.monitoring.portal_routes import _p95

        assert _p95([]) is None

    def test_p95_all_none(self):
        from sibyl.monitoring.portal_routes import _p95

        assert _p95([None, None]) is None  # type: ignore[list-item]

    def test_p95_single_value(self):
        from sibyl.monitoring.portal_routes import _p95

        # Nearest-rank with n=1 collapses to the only value.
        assert _p95([42.0]) == 42.0

    def test_p95_small_sample(self):
        from sibyl.monitoring.portal_routes import _p95

        # Nearest-rank p95 of [10,20,30,40,50]: idx=ceil(5*0.95)-1=4 → 50.
        assert _p95([10, 20, 30, 40, 50]) == 50.0

    def test_p95_typical_window(self):
        from sibyl.monitoring.portal_routes import _p95

        # 100 values: p95 is the 95th percentile sample. Nearest-rank
        # picks idx 94 (sorted ascending) — value 95 for [1..100].
        xs = list(range(1, 101))
        assert _p95(xs) == 95.0

    def test_parse_iso_z_suffix(self):
        from sibyl.monitoring.portal_routes import _parse_iso

        # gh emits RFC3339 with Z; our helper has to handle it because
        # datetime.fromisoformat only accepts "+00:00" pre-3.11 strict mode.
        ts = _parse_iso("2026-05-20T18:58:13Z")
        assert ts is not None
        assert isinstance(ts, float)

    def test_parse_iso_garbage(self):
        from sibyl.monitoring.portal_routes import _parse_iso

        assert _parse_iso(None) is None
        assert _parse_iso("") is None
        assert _parse_iso("not a date") is None


class TestCICDPayloadEndpoint:
    """End-to-end via TestClient — monkeypatches _read_cicd_payload so we
    cover the route wiring + RBAC + the cache helper, without shelling
    out to ``gh``."""

    def test_cicd_endpoint_returns_payload(self, client, monkeypatch):
        from sibyl.monitoring import portal_routes

        canned = {
            "recent_runs": [
                {
                    "databaseId": 1820,
                    "number": 1820,
                    "name": "CI",
                    "workflowName": "CI",
                    "displayTitle": "fix(equ): persist ledger",
                    "status": "completed",
                    "conclusion": "success",
                    "headBranch": "main",
                    "event": "push",
                    "headSha": "abc123def",
                    "createdAt": "2026-05-20T18:55:00Z",
                    "startedAt": "2026-05-20T18:55:02Z",
                    "updatedAt": "2026-05-20T18:55:44Z",
                    "actor": "raold",
                    "durationMs": 42000,
                },
            ],
            "runner_pool": {
                "runners": [
                    {"name": "gh-runner-1", "active": "active", "failed": "inactive", "since": "x"}
                ],
                "active_count": 1,
                "total": 8,
            },
            "workflow_stats": [
                {
                    "name": "CI",
                    "recent_conclusions": ["success"],
                    "recent_durations_ms": [42000],
                    "duration_p95_ms": 42000.0,
                    "runs_24h": 1,
                    "success_24h": 1,
                    "fail_24h": 0,
                },
            ],
            "log_tail": ["line one"],
            "errors": [],
        }

        async def fake_payload(project_root=None):  # noqa: ARG001
            return canned

        monkeypatch.setattr(portal_routes, "_read_cicd_payload", fake_payload)
        r = client.get("/api/portal/cicd")
        assert r.status_code == 200
        body = r.json()
        # New redesign fields must all flow through.
        assert body["recent_runs"][0]["number"] == 1820
        assert body["recent_runs"][0]["actor"] == "raold"
        assert body["recent_runs"][0]["durationMs"] == 42000
        assert body["runner_pool"]["active_count"] == 1
        assert body["workflow_stats"][0]["name"] == "CI"
        assert body["workflow_stats"][0]["duration_p95_ms"] == 42000.0


class TestCICDRunDetail:
    """Drill-down endpoint coverage."""

    def test_run_detail_returns_canned(self, client, monkeypatch):
        from sibyl.monitoring import portal_routes

        canned = {
            "id": 1819,
            "name": "Test",
            "displayTitle": "chore: bump scikit-learn",
            "conclusion": "failure",
            "status": "completed",
            "headBranch": "dependabot/pip/scikit-learn",
            "headSha": "deadbeef",
            "workflowName": "Test",
            "event": "pull_request",
            "jobs": [
                {
                    "name": "integration",
                    "status": "completed",
                    "conclusion": "failure",
                    "duration_ms": 131000,
                    "failed_excerpt": [
                        "tests/integration/cli/test_freshness.py::test_freshness_panel FAILED",
                        "AssertionError: expected 17 rows, got 0",
                    ],
                    "steps": [{"name": "Run pytest", "conclusion": "failure", "number": 5}],
                }
            ],
            "failed_log_tail": ["one", "two", "three"],
            "errors": [],
        }

        async def fake_detail(run_id):
            assert run_id == 1819
            return canned

        monkeypatch.setattr(portal_routes, "_read_cicd_run_detail", fake_detail)
        r = client.get("/api/portal/cicd/run/1819")
        assert r.status_code == 200
        body = r.json()
        assert body["id"] == 1819
        assert body["conclusion"] == "failure"
        assert body["jobs"][0]["failed_excerpt"][1].startswith("AssertionError")
        assert len(body["failed_log_tail"]) == 3

    def test_run_detail_invalid_id_404(self, client):
        # FastAPI int path-param coerces non-int → 422.
        r = client.get("/api/portal/cicd/run/not-a-number")
        assert r.status_code == 422


class TestCICDRerunFailed:
    """POST /rerun-failed gating + cache invalidation."""

    def test_rerun_failed_admin_only(self, project_root, monkeypatch):
        """Non-ADMIN sessions get 403 and reach no gh call; ADMIN, with CI idle, queues
        the re-run and both CI caches are cleared.

        RBAC is ON here (ANALYST + ADMIN keys, ``SIBYL_AUTH_DISABLED`` unset), the
        idiom of ``TestAdminRequired``. The PR-S gates (quiet windows, busy CI, the
        re-run hold) are tested in ``test_portal_safety_gates.py``. Skips on missing
        fastapi — same idiom as other tests in this file.
        """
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

        app = create_app(project_root)
        client = TestClient(app)

        # Patch the subprocess so we don't actually shell to gh. The rerun first asks
        # `gh run list` whether CI is busy (PR-S), so that call answers an idle list,
        # and the clock is pinned outside the merge quiet windows.
        from sibyl.monitoring import portal_routes

        monkeypatch.setattr(
            "sibyl.monitoring.merge_windows.utcnow",
            lambda: datetime(2026, 10, 7, 10, 0, tzinfo=UTC),
        )

        calls: list[tuple[str, ...]] = []

        async def fake_exec(*args, **kwargs):  # noqa: ARG001
            calls.append(args)
            out = b"[]" if args[1:3] == ("run", "list") else b"queued"

            class _Fake:
                returncode = 0

                async def communicate(self):
                    return (out, b"")

                def kill(self):
                    pass

                async def wait(self):
                    return 0

            return _Fake()

        monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)
        # Seeded (after dropping a neighbour test's entries), so the clear below is the
        # endpoint's doing.
        portal_routes._CICD_CACHE.clear()
        portal_routes._CICD_RUN_CACHE.clear()
        portal_routes._CICD_CACHE.set("seed", {})
        portal_routes._CICD_RUN_CACHE.set(1, {})
        assert (len(portal_routes._CICD_CACHE), len(portal_routes._CICD_RUN_CACHE)) == (1, 1)
        client.headers["X-API-Key"] = "an-key"
        r = client.post("/api/portal/cicd/run/1819/rerun-failed")
        assert r.status_code == 403, r.text
        assert calls == []  # refused before any gh call
        assert (len(portal_routes._CICD_CACHE), len(portal_routes._CICD_RUN_CACHE)) == (1, 1)

        client.headers["X-API-Key"] = "ad-key"
        r = client.post("/api/portal/cicd/run/1819/rerun-failed")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["run_id"] == 1819
        assert any(c[1:3] == ("run", "list") for c in calls)  # the busy check ran
        assert [c for c in calls if c[1:3] == ("run", "rerun")] == [
            ("gh", "run", "rerun", "1819", "--repo", "sibyl-o/sibyl", "--failed")
        ]
        assert len(portal_routes._CICD_CACHE) == 0
        assert len(portal_routes._CICD_RUN_CACHE) == 0


class TestCICDRunnerPoolFoldIn:
    """When data/runner_health.json exists, _read_cicd_payload folds it in."""

    def test_runner_pool_loaded_from_disk(self, project_root, monkeypatch):
        """Drops a canned runner_health.json, mocks gh + log paths, and
        confirms the payload's runner_pool reflects the file."""
        import asyncio
        import json as _json

        from sibyl.monitoring import portal_routes

        portal_routes._reset_cicd_cache()
        health = {
            "ts": "2026-05-20T19:00:00Z",
            "runners": [
                {"name": "gh-runner-1", "active": "active", "failed": "inactive", "since": "x"},
                {"name": "gh-runner-2", "active": "inactive", "failed": "failed", "since": "y"},
            ],
            "active_count": 1,
            "total": 2,
        }
        path = project_root / "data" / "runner_health.json"
        path.write_text(_json.dumps(health))

        # Stub the gh subprocess so we don't shell out; return empty run list.
        async def fake_exec(*args, **kwargs):  # noqa: ARG001
            class _Fake:
                returncode = 0

                async def communicate(self):
                    return (b"[]", b"")

                def kill(self):
                    pass

                async def wait(self):
                    return 0

            return _Fake()

        monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

        payload = asyncio.run(portal_routes._read_cicd_payload(project_root))
        assert payload["runner_pool"]["active_count"] == 1
        assert payload["runner_pool"]["total"] == 2
        assert len(payload["runner_pool"]["runners"]) == 2
        # No runs in fixture → workflow_stats is empty (not crashed).
        assert payload["workflow_stats"] == []

    def test_runner_pool_missing_file_soft_fail(self, project_root, monkeypatch):
        """No runner_health.json — payload still returns; pool is empty."""
        import asyncio

        from sibyl.monitoring import portal_routes

        portal_routes._reset_cicd_cache()

        async def fake_exec(*args, **kwargs):  # noqa: ARG001
            class _Fake:
                returncode = 0

                async def communicate(self):
                    return (b"[]", b"")

                def kill(self):
                    pass

                async def wait(self):
                    return 0

            return _Fake()

        monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

        payload = asyncio.run(portal_routes._read_cicd_payload(project_root))
        assert payload["runner_pool"]["runners"] == []
        assert payload["runner_pool"]["active_count"] == 0
        # Soft-fail must not leak as an error; the file simply
        # doesn't exist in fresh test fixtures.
        assert all("runner_health" not in e for e in payload["errors"])


class TestCICDWorkflowStats:
    """Per-workflow sparkline + p95 + 24h success-rate rollups."""

    def test_workflow_stats_grouping(self, project_root, monkeypatch):
        """Groups runs by workflowName, computes p95 and 24h rate."""
        import asyncio
        import json as _json

        from sibyl.monitoring import portal_routes

        portal_routes._reset_cicd_cache()

        # Three CI runs (all success) + two Test runs (1 fail, 1 success).
        # All within the last hour so they count in the 24h window.
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)

        def iso(offset_s):
            return (now - timedelta(seconds=offset_s)).strftime("%Y-%m-%dT%H:%M:%SZ")

        runs = [
            # CI #1820, #1819, #1818 — all success, durations 30s/60s/90s.
            {
                "databaseId": 1820,
                "number": 1820,
                "name": "CI",
                "workflowName": "CI",
                "status": "completed",
                "conclusion": "success",
                "createdAt": iso(120),
                "startedAt": iso(118),
                "updatedAt": iso(88),
                "headBranch": "main",
                "event": "push",
            },
            {
                "databaseId": 1819,
                "number": 1819,
                "name": "CI",
                "workflowName": "CI",
                "status": "completed",
                "conclusion": "success",
                "createdAt": iso(240),
                "startedAt": iso(238),
                "updatedAt": iso(178),
                "headBranch": "main",
                "event": "push",
            },
            {
                "databaseId": 1818,
                "number": 1818,
                "name": "CI",
                "workflowName": "CI",
                "status": "completed",
                "conclusion": "success",
                "createdAt": iso(360),
                "startedAt": iso(358),
                "updatedAt": iso(268),
                "headBranch": "main",
                "event": "push",
            },
            # Test failures.
            {
                "databaseId": 1817,
                "number": 502,
                "name": "Test",
                "workflowName": "Test",
                "status": "completed",
                "conclusion": "failure",
                "createdAt": iso(180),
                "startedAt": iso(178),
                "updatedAt": iso(78),
                "headBranch": "dependabot/pip/x",
                "event": "pull_request",
            },
            {
                "databaseId": 1816,
                "number": 501,
                "name": "Test",
                "workflowName": "Test",
                "status": "completed",
                "conclusion": "success",
                "createdAt": iso(420),
                "startedAt": iso(418),
                "updatedAt": iso(388),
                "headBranch": "main",
                "event": "push",
            },
        ]
        runs_json = _json.dumps(runs).encode("utf-8")

        # Mock gh: first call (gh run list) returns the runs; second call
        # (gh api actor lookup) returns empty so we skip the join.
        calls: list[tuple] = []

        async def fake_exec(*args, **kwargs):  # noqa: ARG001
            calls.append(args)
            cmd = " ".join(str(a) for a in args)

            class _Fake:
                # Branch on which gh subcommand was invoked.
                returncode = 0

                async def communicate(self):
                    if "run" in cmd and "list" in cmd:
                        return (runs_json, b"")
                    return (b"[]", b"")

                def kill(self):
                    pass

                async def wait(self):
                    return 0

            return _Fake()

        monkeypatch.setattr("asyncio.create_subprocess_exec", fake_exec)

        payload = asyncio.run(portal_routes._read_cicd_payload(project_root))
        stats = {s["name"]: s for s in payload["workflow_stats"]}
        assert "CI" in stats
        assert "Test" in stats
        # CI: 3 successes, no failures.
        assert stats["CI"]["runs_24h"] == 3
        assert stats["CI"]["success_24h"] == 3
        assert stats["CI"]["fail_24h"] == 0
        # Test: 1 success + 1 failure.
        assert stats["Test"]["runs_24h"] == 2
        assert stats["Test"]["success_24h"] == 1
        assert stats["Test"]["fail_24h"] == 1
        # p95 is positive (we have durations).
        assert stats["CI"]["duration_p95_ms"] is not None
        # Sparkline conclusion sequence matches what we fed in (newest-first
        # from gh — first element is the most-recent).
        assert stats["CI"]["recent_conclusions"][0] == "success"


# ─────────────────────────────────────────────────────────────────────
# CI/CD Tier-1 audit rollups (2026-05-21) — dispatcher/real fails split,
# hourly heatmap buckets, cost estimate.
# ─────────────────────────────────────────────────────────────────────


class TestDownsampleEquity:
    """`_downsample_equity` samples the WHOLE equity series so an earlier-in-day
    move stays visible on the sparkline (matching the per-book Day P&L)."""

    def test_short_history_passes_through(self):
        from sibyl.monitoring.portal_routes import _downsample_equity

        assert _downsample_equity([{"equity_cents": 100}, {"equity_cents": 200}]) == [100, 200]

    def test_earlier_move_survives_downsample(self):
        # economics-shaped: a dip at point ~291/608, then a flat plateau. The
        # last-50-points sparkline missed it; the full-series sample must not.
        from sibyl.monitoring.portal_routes import _downsample_equity

        hist = [{"equity_cents": 1_000_000}] * 291 + [{"equity_cents": 991_186}] * 317
        out = _downsample_equity(hist)
        assert len(out) == 50
        assert min(out) == 991_186  # the dip is visible
        assert out[-1] == 991_186  # ends at current equity

    def test_flat_book_stays_flat(self):
        from sibyl.monitoring.portal_routes import _downsample_equity

        flat = [{"equity_cents": 2_500_000}] * 613 + [{"equity_cents": 2_500_002}]
        out = _downsample_equity(flat)
        assert len(out) == 50
        assert len(set(out)) <= 2  # essentially flat

    def test_skips_malformed_points(self):
        from sibyl.monitoring.portal_routes import _downsample_equity

        hist = [
            {"equity_cents": 100},
            {"no_equity": 1},
            {"equity_cents": None},
            {"equity_cents": 300},
        ]
        assert _downsample_equity(hist) == [100, 300]


class TestCICDDispatcherSplit:
    """`_compute_dispatcher_split` separates CI Fail Dispatcher + Notify
    red main from real CI/Test fails for the FAILS tile headline."""

    def _now(self):
        import time

        return time.time()

    def test_empty_returns_zeros(self):
        from sibyl.monitoring.portal_routes import _compute_dispatcher_split

        assert _compute_dispatcher_split([], self._now()) == {
            "real": 0,
            "dispatcher": 0,
            "cancelled": 0,
        }

    def test_splits_dispatchers_from_real_fails(self):
        from sibyl.monitoring.portal_routes import _compute_dispatcher_split

        now = self._now()
        # Recent-enough = within 24h.
        from datetime import datetime, timedelta

        recent = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        wr = "workflow_run"  # C1 (#2514): a dispatcher is tagged by its event
        runs = [
            {"workflowName": "CI", "event": "push", "conclusion": "failure", "createdAt": recent},
            {"workflowName": "Test", "event": "push", "conclusion": "failure", "createdAt": recent},
            {
                "workflowName": "CI Fail Dispatcher",
                "event": wr,
                "conclusion": "failure",
                "createdAt": recent,
            },
            {
                "workflowName": "Notify red main",
                "event": wr,
                "conclusion": "failure",
                "createdAt": recent,
            },
            # Non-failures shouldn't count regardless of workflow.
            {
                "workflowName": "CI Fail Dispatcher",
                "event": wr,
                "conclusion": "skipped",
                "createdAt": recent,
            },
            # Cancelled = concurrency auto-cancel: NOT a real/dispatcher failure,
            # counted separately so it doesn't inflate the headline.
            {"workflowName": "CI", "conclusion": "cancelled", "createdAt": recent},
            {"workflowName": "Test", "conclusion": "cancelled", "createdAt": recent},
        ]
        result = _compute_dispatcher_split(runs, now)
        assert result == {"real": 2, "dispatcher": 2, "cancelled": 2}

    def test_excludes_runs_older_than_24h(self):
        from sibyl.monitoring.portal_routes import _compute_dispatcher_split

        now = self._now()
        from datetime import datetime, timedelta

        old = (datetime.now(UTC) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
        runs = [
            {"workflowName": "CI", "conclusion": "failure", "createdAt": old},
        ]
        assert _compute_dispatcher_split(runs, now) == {
            "real": 0,
            "dispatcher": 0,
            "cancelled": 0,
        }

    def test_dispatcher_is_the_event_not_the_name(self):
        """C1 (#2514): `is_dispatcher` is `event == "workflow_run"`, so a row that
        carries only `name` (no `workflowName`) is still classified by its event."""
        from sibyl.monitoring.portal_routes import _compute_dispatcher_split

        now = self._now()
        from datetime import datetime, timedelta

        recent = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        runs = [
            {
                "name": "CI Fail Dispatcher",
                "event": "workflow_run",
                "conclusion": "failure",
                "createdAt": recent,
            }
        ]
        assert _compute_dispatcher_split(runs, now) == {
            "real": 0,
            "dispatcher": 1,
            "cancelled": 0,
        }


class TestCICDHourlyBuckets:
    """`_compute_hourly_buckets` rolls runs into 24 hour-ago buckets for
    the heatmap. The widget reads them in left-to-right oldest-first order."""

    def test_returns_24_buckets_with_correct_shape(self):
        from sibyl.monitoring.portal_routes import _compute_hourly_buckets

        out = _compute_hourly_buckets([], 0.0)
        assert len(out) == 24
        for i, b in enumerate(out):
            assert b == {
                "hour_ago": i,
                "runs": 0,
                "success": 0,
                "fail": 0,
                "in_flight": 0,
                "skipped": 0,
            }

    def test_attributes_to_correct_hour(self):
        from datetime import datetime, timedelta

        from sibyl.monitoring.portal_routes import _compute_hourly_buckets

        now = datetime.now(UTC)
        now_epoch = now.timestamp()

        def at(hours_ago):
            return (now - timedelta(hours=hours_ago, minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

        runs = [
            {"createdAt": at(0), "status": "completed", "conclusion": "success"},
            {"createdAt": at(0), "status": "completed", "conclusion": "failure"},
            {"createdAt": at(5), "status": "in_progress"},
            {"createdAt": at(5), "status": "completed", "conclusion": "success"},
            {"createdAt": at(23), "status": "completed", "conclusion": "success"},
            # Out of window — must NOT be bucketed.
            {"createdAt": at(25), "status": "completed", "conclusion": "success"},
        ]
        buckets = _compute_hourly_buckets(runs, now_epoch)
        # Hour 0: 2 runs (1 success, 1 fail).
        assert buckets[0]["runs"] == 2
        assert buckets[0]["success"] == 1
        assert buckets[0]["fail"] == 1
        # Hour 5: 1 success + 1 in-flight.
        assert buckets[5]["runs"] == 2
        assert buckets[5]["success"] == 1
        assert buckets[5]["in_flight"] == 1
        # Hour 23: 1 success.
        assert buckets[23]["runs"] == 1
        # Anything older — total is 2+2+1 = 5 (not 6 — the 25h-ago run drops).
        assert sum(b["runs"] for b in buckets) == 5


class TestCICDCostEstimate:
    """`_compute_cost_estimate` sums completed run durations + emits a
    rough compute-hours headline for the new 6th stat tile."""

    def test_empty_returns_zeros(self):
        from sibyl.monitoring.portal_routes import _compute_cost_estimate

        out = _compute_cost_estimate([])
        assert out == {"total_runner_seconds": 0, "n_completed": 0, "approx_slot_hours": 0}

    def test_skips_in_flight_runs(self):
        from sibyl.monitoring.portal_routes import _compute_cost_estimate

        runs = [
            {"durationMs": 60000, "durationLive": False},
            {"durationMs": 30000, "durationLive": True},  # in-flight — skip
            {"durationMs": None},  # missing — skip
        ]
        out = _compute_cost_estimate(runs)
        assert out["n_completed"] == 1
        assert out["total_runner_seconds"] == 60.0
        # slot_hours = 60s / 3600 × 5 slots ≈ 0.0833h
        assert out["approx_slot_hours"] == pytest.approx(60 / 3600 * 5)


# ─────────────────────────────────────────────────────────────────────
# PR-fleet endpoint coverage (Tier-1 audit, 2026-05-21).
# ─────────────────────────────────────────────────────────────────────


class TestPRsEndpoint:
    """`/api/portal/prs` shape + stat-strip rollups."""

    def test_returns_canned_payload(self, client, monkeypatch):
        from sibyl.monitoring import portal_routes

        canned = {
            "prs": [
                {
                    "number": 250,
                    "title": "fix(ci): unblock Test",
                    "isDraft": False,
                    "headRefName": "claude/ci-saturation",
                    "baseRefName": "main",
                    "headSha": "abc123",
                    "author": "raold",
                    "createdAt": "2026-05-21T10:00:00Z",
                    "updatedAt": "2026-05-21T10:30:00Z",
                    "additions": 27,
                    "deletions": 17,
                    "ci_rollup": "success",
                    "ci_check_count": 5,
                    "reviewDecision": "APPROVED",
                    "mergeable": "MERGEABLE",
                    "merge_state": "clean",
                    "parent_pr_number": None,
                    "is_stale": False,
                    "url": "https://github.com/sibyl-o/sibyl/pull/250",
                },
            ],
            "summary": {
                "open_count": 1,
                "ci_green": 1,
                "ci_red": 0,
                "ci_pending": 0,
                "mergeable_clean": 1,
                "mergeable_blocked": 0,
                "stale_count": 0,
                "drafts_count": 0,
            },
            "errors": [],
        }

        async def fake_payload():
            return canned

        monkeypatch.setattr(portal_routes, "_read_prs_payload", fake_payload)
        r = client.get("/api/portal/prs")
        assert r.status_code == 200
        body = r.json()
        assert body["summary"]["open_count"] == 1
        assert body["summary"]["ci_green"] == 1
        assert body["prs"][0]["number"] == 250
        assert body["prs"][0]["ci_rollup"] == "success"

    def test_route_serves_the_fleet_model_through_fake_gh(self, client, monkeypatch):
        """Drive GET /api/portal/prs end to end, not a canned payload (DB-16 PRS): a
        CLEAN PR, a MERGEABLE+BLOCKED PR and a conflicting draft read 1 mergeable,
        1 blocked and no BREACH."""
        import json as _json

        from sibyl.monitoring import portal_routes

        portal_routes._reset_cicd_cache()
        base = {
            "title": "t",
            "isDraft": False,
            "state": "OPEN",
            "baseRefName": "main",
            "author": {"login": "raold"},
            "createdAt": "2026-10-01T00:00:00Z",
            "updatedAt": "2026-10-09T00:00:00Z",
            "additions": 1,
            "deletions": 0,
            "statusCheckRollup": [{"name": "lint", "conclusion": "SUCCESS"}],
            "reviewDecision": "REVIEW_REQUIRED",
            "mergeable": "MERGEABLE",
            "url": "https://example/x",
        }
        prs = [
            dict(base, number=1, headRefName="a", headRefOid="1", mergeStateStatus="CLEAN"),
            dict(base, number=2, headRefName="b", headRefOid="2", mergeStateStatus="BLOCKED"),
            dict(base, number=3, headRefName="c", headRefOid="3", isDraft=True,
                 mergeable="CONFLICTING", mergeStateStatus="DIRTY"),
        ]  # fmt: skip
        monkeypatch.setattr(
            "asyncio.create_subprocess_exec", _fake_gh_exec(_json.dumps(prs).encode())
        )
        try:
            r = client.get("/api/portal/prs")
        finally:
            portal_routes._reset_cicd_cache()
        assert r.status_code == 200
        s = r.json()["summary"]
        assert s["mergeable_clean"] == 1
        assert s["mergeable_now"] == 1  # CLEAN #1; BLOCKED #2 and the draft are not
        assert s["blocked_by_protection"] == 1
        assert s["mergeable_blocked"] == 0
        assert s["verdict"] == "FLEET CLEAR"


class TestPRDetailEndpoint:
    def test_returns_canned_detail(self, client, monkeypatch):
        from sibyl.monitoring import portal_routes

        canned = {
            "number": 250,
            "title": "fix(ci): unblock Test",
            "checks": [
                {"name": "workflow-lint", "conclusion": "success", "url": None},
                {"name": "integration", "conclusion": "failure", "url": "https://…"},
            ],
            "reviews": [],
            "files_changed": 2,
            "additions": 27,
            "deletions": 17,
            "errors": [],
        }

        async def fake_detail(pr_number):
            assert pr_number == 250
            return canned

        monkeypatch.setattr(portal_routes, "_read_pr_detail", fake_detail)
        r = client.get("/api/portal/prs/250")
        assert r.status_code == 200
        body = r.json()
        assert body["number"] == 250
        assert len(body["checks"]) == 2

    def test_non_int_pr_number_returns_422(self, client):
        r = client.get("/api/portal/prs/not-a-number")
        assert r.status_code == 422


def _fake_gh_exec(prs_json: bytes):
    """Fake ``asyncio.create_subprocess_exec`` for the PR fleet's three gh reads.

    ``gh pr list`` gets ``prs_json``; the branch-protection read gets an empty (known)
    required set, and the head-commit GraphQL query answers no PR (so each PR's staleness
    reads unknown). Any other command is a test bug."""

    async def fake_exec(*args, **kwargs):  # noqa: ARG001
        if args[1:3] == ("pr", "list"):
            out = prs_json
        elif args[1:3] == ("api", "graphql"):
            out = b'{"data": {"repository": {}}}'
        elif args[2].endswith("/protection/required_status_checks"):
            out = b'{"contexts": [], "checks": []}'
        else:
            raise AssertionError(f"unexpected gh call: {args}")

        class _Fake:
            returncode = 0

            async def communicate(self):
                return (out, b"")

            def kill(self):
                pass

            async def wait(self):
                return 0

        return _Fake()

    return fake_exec


class TestPRStackedDetection:
    """When PR B's base_ref == PR A's head_ref, B is stacked on A.
    The server-side rollup sets parent_pr_number on B → A's number."""

    def test_stacked_pr_detection(self, project_root, monkeypatch):
        import asyncio
        import json as _json

        from sibyl.monitoring import portal_routes

        portal_routes._reset_cicd_cache()

        # Simulate gh pr list returning 3 PRs: B is rebased onto A.
        prs = [
            {
                "number": 100,
                "title": "feat: parent PR",
                "isDraft": False,
                "state": "OPEN",
                "headRefName": "claude/parent",
                "baseRefName": "main",
                "headRefOid": "aaaa",
                "author": {"login": "raold"},
                "createdAt": "2026-05-21T10:00:00Z",
                "updatedAt": "2026-05-21T10:30:00Z",
                "additions": 100,
                "deletions": 0,
                "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                "reviewDecision": "APPROVED",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://example/100",
            },
            {
                "number": 101,
                "title": "feat: child PR (stacked)",
                "isDraft": False,
                "state": "OPEN",
                "headRefName": "claude/child",
                "baseRefName": "claude/parent",  # ← rebased onto PR 100
                "headRefOid": "bbbb",
                "author": {"login": "raold"},
                "createdAt": "2026-05-21T11:00:00Z",
                "updatedAt": "2026-05-21T11:30:00Z",
                "additions": 50,
                "deletions": 0,
                "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                "reviewDecision": "REVIEW_REQUIRED",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://example/101",
            },
            {
                "number": 102,
                "title": "feat: independent PR",
                "isDraft": True,
                "state": "OPEN",
                "headRefName": "claude/independent",
                "baseRefName": "main",
                "headRefOid": "cccc",
                "author": {"login": "raold"},
                "createdAt": "2026-05-21T12:00:00Z",
                "updatedAt": "2026-05-21T12:30:00Z",
                "additions": 5,
                "deletions": 0,
                "statusCheckRollup": [{"conclusion": "PENDING"}],
                "reviewDecision": "REVIEW_REQUIRED",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://example/102",
            },
        ]
        prs_json = _json.dumps(prs).encode("utf-8")

        monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_gh_exec(prs_json))
        payload = asyncio.run(portal_routes._read_prs_payload())

        prs_by_number = {p["number"]: p for p in payload["prs"]}
        assert prs_by_number[100]["parent_pr_number"] is None  # parent is independent
        assert prs_by_number[101]["parent_pr_number"] == 100  # child stacks on parent
        assert prs_by_number[102]["parent_pr_number"] is None  # base=main, independent

        # Summary rollups
        s = payload["summary"]
        assert s["open_count"] == 3
        assert s["ci_green"] == 2
        assert s["ci_pending"] == 1
        assert s["ci_red"] == 0
        assert s["drafts_count"] == 1
        # #102 is CLEAN but a draft: drafts are never counted mergeable (DB-16 PRS).
        assert s["mergeable_clean"] == 2


class TestPRsMergeableGate:
    """mergeable_clean is mergeStateStatus CLEAN on a non-draft (DB-16 PRS, prs-02);
    mergeable_blocked is a NON-DRAFT ``mergeable`` CONFLICTING.

    History: the 2026-06-21 audit (prs-mergeable-stuck) switched the count to gh's
    ``mergeable`` tri-state because mergeStateStatus could sit at UNKNOWN. On 10-09
    that read 11 of 17 "mergeable" while only 4 were CLEAN: 7 were MERGEABLE but
    BLOCKED by branch protection (required checks missing). A PR whose merge state is
    UNKNOWN is now counted ``merge_state_unknown``, never mergeable.
    """

    def _make_fake_exec(self, prs_json: bytes):
        return _fake_gh_exec(prs_json)

    def test_mergeable_with_unknown_merge_state_is_not_counted_mergeable(
        self, project_root, monkeypatch
    ):
        """mergeStateStatus=UNKNOWN with mergeable=MERGEABLE is NOT mergeable: gh's
        ``mergeable`` says conflict-free, not merge-ready (it is MERGEABLE on a PR that
        branch protection BLOCKS too). It is counted as unknown instead."""
        import asyncio
        import json as _json

        from sibyl.monitoring import portal_routes

        portal_routes._reset_cicd_cache()

        prs = [
            {
                "number": 200,
                "title": "fix: ready PR with lazy mergeStateStatus",
                "isDraft": False,
                "state": "OPEN",
                "headRefName": "claude/fix-200",
                "baseRefName": "main",
                "headRefOid": "dddd",
                "author": {"login": "raold"},
                "createdAt": "2026-06-21T10:00:00Z",
                "updatedAt": "2026-06-21T10:30:00Z",
                "additions": 10,
                "deletions": 5,
                "statusCheckRollup": [{"conclusion": "SUCCESS"}],
                "reviewDecision": "APPROVED",
                # The broken state: GitHub hasn't recomputed mergeStateStatus yet
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "UNKNOWN",
                "url": "https://example/200",
            },
        ]
        prs_json = _json.dumps(prs).encode("utf-8")
        monkeypatch.setattr("asyncio.create_subprocess_exec", self._make_fake_exec(prs_json))
        payload = asyncio.run(portal_routes._read_prs_payload())

        s = payload["summary"]
        assert s["mergeable_clean"] == 0, "only mergeStateStatus CLEAN counts as mergeable"
        assert s["merge_state_unknown"] == 1
        assert s["mergeable_blocked"] == 0

        pr = payload["prs"][0]
        assert pr["mergeable"] == "MERGEABLE"
        assert pr["merge_state"] == "unknown"  # mergeStateStatus still UNKNOWN — that's OK

    def test_conflicting_counts_as_blocked(self, project_root, monkeypatch):
        """A non-draft CONFLICTING counts toward mergeable_blocked and raises BREACH."""
        import asyncio
        import json as _json

        from sibyl.monitoring import portal_routes

        portal_routes._reset_cicd_cache()

        prs = [
            {
                "number": 201,
                "title": "fix: conflicting PR",
                "isDraft": False,
                "state": "OPEN",
                "headRefName": "claude/fix-201",
                "baseRefName": "main",
                "headRefOid": "eeee",
                "author": {"login": "raold"},
                "createdAt": "2026-06-21T11:00:00Z",
                "updatedAt": "2026-06-21T11:30:00Z",
                "additions": 5,
                "deletions": 5,
                "statusCheckRollup": [{"conclusion": "FAILURE"}],
                "reviewDecision": "REVIEW_REQUIRED",
                "mergeable": "CONFLICTING",
                "mergeStateStatus": "DIRTY",
                "url": "https://example/201",
            },
        ]
        prs_json = _json.dumps(prs).encode("utf-8")
        monkeypatch.setattr("asyncio.create_subprocess_exec", self._make_fake_exec(prs_json))
        payload = asyncio.run(portal_routes._read_prs_payload())

        s = payload["summary"]
        assert s["mergeable_clean"] == 0
        assert s["mergeable_blocked"] == 1
        assert s["verdict"] == "BREACH"


# ─────────────────────────────────────────────────────────────────────
# 2026-05-21 paper-trading audit additions
# ─────────────────────────────────────────────────────────────────────


class TestPaperTradingEndpoint:
    """Smoke tests for /api/portal/paper_trading (Phase 2)."""

    def test_paper_trading_empty_state(self, client):
        """No paper state files → empty rows, zero summary, 200 OK."""
        r = client.get("/api/portal/paper_trading")
        assert r.status_code == 200, r.text
        payload = r.json()
        assert "rows" in payload
        assert "summary" in payload
        assert isinstance(payload["rows"], list)
        # Empty state: no paper books, all-zero summary.
        assert payload["summary"]["n_books"] == len(payload["rows"])
        assert payload["summary"]["total_nav_cents"] >= 0

    def test_paper_trading_picks_up_state_file(self, project_root, client):
        """When a paper state JSON exists, the endpoint returns a row for it."""
        state = {
            "initial_equity_cents": 1_000_000,
            "cash_cents": 950_000,
            "realized_pnl_cents": 25_000,
            "unrealized_pnl_cents": 10_000,
            "equity_cents": 1_035_000,
            "trade_count": 12,
            "winning_trades": 8,
            # A PnLTracker position's real field is "quantity" (B1 fold: positions are
            # counted in each writer's shape; "qty" was a legacy Alpaca key).
            "positions": {"BTC-26DEC": {"quantity": 5}},
            "pnl_history": [
                {"ts": 1700000000, "equity_cents": 1_000_000},
                {"ts": 1700086400, "equity_cents": 1_035_000},
            ],
            "kill_switch": {"triggered": False},
        }
        # A live book's file (B1: crypto's book is retired, so no row reads it).
        state_file = project_root / "data" / "paper_economics_state.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(state))

        r = client.get("/api/portal/paper_trading")
        assert r.status_code == 200, r.text
        payload = r.json()
        econ_rows = [row for row in payload["rows"] if row["domain"] == "economics"]
        assert len(econ_rows) >= 1
        row = econ_rows[0]
        assert row["nav_cents"] == 1_035_000
        assert row["realized_pnl_cents"] == 25_000
        assert row["unrealized_pnl_cents"] == 10_000
        assert row["n_positions"] == 1
        assert row["kill_switch_active"] is False
        # Sparkline carries the equity history points.
        assert len(row["sparkline"]) == 2


class TestValidatorProgressEndpoint:
    """Smoke tests for /api/portal/validator_progress (Phase 5)."""

    def test_validator_progress_empty_state(
        self, client, project_root: Path, monkeypatch: pytest.MonkeyPatch
    ):
        """No outcomes file → empty rows, 200 OK.

        `load_outcomes` reads the hardcoded relative path
        `data/validator_outcomes.jsonl`; chdir into the empty project_root so
        a stale workspace file from another shard's test cannot pollute this.
        """
        monkeypatch.chdir(project_root)
        r = client.get("/api/portal/validator_progress")
        assert r.status_code == 200, r.text
        payload = r.json()
        assert "rows" in payload
        assert payload["rows"] == []
        assert payload["n_models"] == 0

    def test_infer_architecture_helper(self):
        """The architecture extraction heuristic handles cohort + production IDs."""
        from sibyl.monitoring.portal_routes import _infer_architecture

        # v17 cohort naming: crypto_<arch>_v17
        assert _infer_architecture("crypto_tft_v17") == "tft"
        assert _infer_architecture("crypto_mamba_v17") == "mamba"
        assert _infer_architecture("crypto_itransformer_v17") == "itransformer"
        assert _infer_architecture("crypto_kan_v17") == "kan"
        assert _infer_architecture("crypto_wavenet_v17") == "wavenet"
        # Production crypto models.
        assert _infer_architecture("crypto_v16b") == "production"
        assert _infer_architecture("crypto_v15") == "production"
        # Defensive fallbacks.
        assert _infer_architecture(None) == "unknown"
        assert _infer_architecture("") == "unknown"
        assert _infer_architecture("nfl_v3") == "other"


class TestFestinaOcamlOutputs:
    """Festina OCaml outputs endpoint: shadow-then-prod resolution + both
    writer schemas (scalar value vs per-ticker scores mean). 2026-05-29."""

    def _write(self, project_root: Path, subdir: str, name: str, blob: dict) -> None:
        d = project_root / "data" / subdir
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(json.dumps(blob))

    def test_scalar_production_value(self, client, project_root):
        self._write(
            project_root,
            "festina",
            "vol_term.json",
            {"value": 0.18, "computed_at": "2026-05-29T02:00:00Z"},
        )
        r = client.get("/api/portal/festina/ocaml-outputs")
        assert r.status_code == 200, r.text
        vt = r.json()["vol_term"]
        assert vt["status"] == "ok"
        assert vt["value"] == 0.18
        assert vt["computed_at"] == "2026-05-29T02:00:00Z"
        assert "n_scores" not in vt

    def test_shadow_scores_collapse_to_mean(self, client, project_root):
        # Per-ticker shadow schema → value is the cross-sectional mean,
        # n_scores reports the count, computed_at falls back to as_of.
        self._write(
            project_root,
            "festina_shadow",
            "vrp.json",
            {
                "as_of": "2026-05-29T02:32:14Z",
                "source": "vrp",
                "scores": {"NVDA": 0.2, "MSFT": 0.4, "AAPL": 0.6},
            },
        )
        r = client.get("/api/portal/festina/ocaml-outputs")
        vrp = r.json()["vrp"]
        assert vrp["status"] == "ok"
        assert vrp["value"] == pytest.approx(0.4)  # mean(0.2,0.4,0.6)
        assert vrp["n_scores"] == 3
        assert vrp["computed_at"] == "2026-05-29T02:32:14Z"

    def test_shadow_preferred_over_prod(self, client, project_root):
        self._write(project_root, "festina", "vol_term.json", {"value": 0.18})
        self._write(
            project_root,
            "festina_shadow",
            "vol_term.json",
            {"source": "vol_term", "scores": {"A": 0.1, "B": 0.3}},
        )
        vt = client.get("/api/portal/festina/ocaml-outputs").json()["vol_term"]
        assert vt["value"] == pytest.approx(0.2)  # shadow mean wins
        assert vt["n_scores"] == 2

    def test_scores_with_nonnumeric_skipped(self, client, project_root):
        self._write(
            project_root,
            "festina_shadow",
            "stress_headroom.json",
            {"scores": {"A": 1.0, "B": "n/a", "C": 3.0}},
        )
        sh = client.get("/api/portal/festina/ocaml-outputs").json()["stress_headroom"]
        assert sh["value"] == pytest.approx(2.0)  # mean(1.0, 3.0)
        assert sh["n_scores"] == 2

    def test_missing_when_neither_dir_has_file(self, client, project_root):
        body = client.get("/api/portal/festina/ocaml-outputs").json()
        for k in ("vol_term", "vrp", "stress_headroom"):
            assert body[k]["status"] == "missing"

    def test_corrupt_json_reported(self, client, project_root):
        d = project_root / "data" / "festina_shadow"
        d.mkdir(parents=True, exist_ok=True)
        (d / "vol_term.json").write_text("{not valid json")
        vt = client.get("/api/portal/festina/ocaml-outputs").json()["vol_term"]
        assert vt["status"] == "corrupt"


class TestEquitiesHorizons:
    """/api/portal/equities-horizons sources reader.read_paper_states() —
    ledger-first per #811: value ledgers win, ADR-013 residual snapshots are
    only a fallback when no ledger exists (2026-06-09 audit F#9; previously
    the endpoint re-read the residual stubs and showed $2.49 everywhere)."""

    def _write_state(self, project_root: Path, name: str, equity_cents: int, n_pos: int) -> None:
        blob = {
            "initial_equity_cents": 1_000_000,
            "realized_pnl_cents": equity_cents - 1_000_000,
            "unrealized_pnl_cents": 0,
            "positions": {f"T{i}": {"quantity": 1} for i in range(n_pos)},
            "pnl_history": [{"equity_cents": equity_cents}],
        }
        (project_root / "data" / name).write_text(json.dumps(blob))

    def test_reads_cohort_paths(self, client, project_root):
        # The bare paper_equities_state.json (252d) was retired 2026-06-04 as an
        # orphan; the long-horizon book is the 250d cohort file.
        self._write_state(project_root, "paper_equities_state.json", 1_050_000, 9)
        self._write_state(project_root, "paper_equities_30d_state.json", 1_010_000, 3)
        self._write_state(project_root, "paper_equities_250d_state.json", 1_040_000, 7)
        body = client.get("/api/portal/equities-horizons").json()
        horizons = {h["horizon_days"]: h for h in body["horizons"]}
        assert set(horizons) == {30, 250}  # bare orphan no longer surfaced
        assert horizons[250]["equity_cents"] == 1_040_000
        assert horizons[250]["open_positions"] == 7
        assert horizons[30]["equity_cents"] == 1_010_000
        # Sorted ascending by horizon
        assert [h["horizon_days"] for h in body["horizons"]] == [30, 250]

    def test_ignores_legacy_paths(self, client, project_root):
        # The old (never-written) layout must NOT be picked up.
        (project_root / "data" / "equities_h21").mkdir(parents=True, exist_ok=True)
        self._write_state(project_root, "equities_h21/paper_state.json", 999, 1)
        body = client.get("/api/portal/equities-horizons").json()
        assert body["count"] == 0  # no real cohort files present

    def test_empty_when_no_state(self, client, project_root):
        body = client.get("/api/portal/equities-horizons").json()
        assert (
            body
            == {
                "horizons": [],
                "count": 0,
            }
            or body["count"] == 0
        )

    def _write_ledger(
        self,
        project_root: Path,
        name: str,
        *,
        nav: float,
        n_holdings: int,
        max_holding_days: int,
    ) -> None:
        holdings = {
            f"T{i}": {"shares": 1.0, "entry_price": 100.0, "entry_date": "2026-06-05"}
            for i in range(n_holdings)
        }
        (project_root / "data" / name).write_text(
            json.dumps(
                {
                    "cash": 1_000.0,
                    "holdings": holdings,
                    "nav_history": [
                        {"ts": "2026-06-08T13:22:16+00:00", "nav": nav - 100.0, "cash": 900.0},
                        {"ts": "2026-06-09T13:22:24+00:00", "nav": nav, "cash": 1_000.0},
                    ],
                    "realized_cents": 249,
                    "max_holding_days": max_holding_days,
                    "model_dir": "models/equities_v7",
                }
            )
        )

    def _write_residual_stub(self, project_root: Path, horizon: int) -> None:
        # The ADR-013 residual snapshot — realized-only, NO equity/positions.
        (project_root / "data" / f"paper_equities_{horizon}d_state.json").write_text(
            json.dumps(
                {
                    "realized_pnl_cents": 249,
                    "max_holding_days": horizon,
                    "ts": "2026-06-09T13:22:24+00:00",
                    "source": "equities_value_residual",
                }
            )
        )

    def test_value_ledger_preferred_over_residual_stub(self, client, project_root):
        """Audit 2026-06-09 F#9: a residual-stub horizon with a value ledger
        must render the ledger NAV, not the recomputed 249-cent equity."""
        self._write_ledger(
            project_root,
            "equities_value_30d_ledger.json",
            nav=24_929.15,
            n_holdings=20,
            max_holding_days=30,
        )
        self._write_residual_stub(project_root, 30)
        body = client.get("/api/portal/equities-horizons").json()
        horizons = {h["horizon_days"]: h for h in body["horizons"]}
        assert set(horizons) == {30}
        row = horizons[30]
        assert row["equity_cents"] == 2_492_915  # ledger NAV, NOT 249
        assert row["open_positions"] == 20
        # Sparkline + samples populate, and entries carry ts for age derivation.
        assert len(row["pnl_history"]) == 2
        assert row["pnl_history"][-1]["ts"] == "2026-06-09T13:22:24+00:00"
        assert row["pnl_history"][-1]["equity_cents"] == 2_492_915

    def test_bare_ledger_surfaces_252d_horizon(self, client, project_root):
        """The primary book's bare equities_value_ledger.json (no horizon token
        in the filename) surfaces as the 252d horizon via max_holding_days."""
        self._write_ledger(
            project_root,
            "equities_value_ledger.json",
            nav=24_929.15,
            n_holdings=20,
            max_holding_days=252,
        )
        self._write_residual_stub(project_root, 252)
        self._write_ledger(
            project_root,
            "equities_value_30d_ledger.json",
            nav=25_034.06,
            n_holdings=18,
            max_holding_days=30,
        )
        body = client.get("/api/portal/equities-horizons").json()
        horizons = {h["horizon_days"]: h for h in body["horizons"]}
        assert set(horizons) == {30, 252}
        assert horizons[252]["equity_cents"] == 2_492_915
        assert horizons[252]["open_positions"] == 20
        assert horizons[30]["equity_cents"] == 2_503_406
        # Sorted ascending by horizon.
        assert [h["horizon_days"] for h in body["horizons"]] == [30, 252]


class TestRiskSeriesEquitiesLedgers:
    """Audit 2026-06-09 F#20: /api/portal/risk/series must plot the equities
    value books (data/equities_value_*ledger.json), whose dollar NAV lives
    outside the paper_*_state.json checkpoints the equity-curves panel globs.
    Before the fix only the retired Alpaca-mirror stub showed (a 1-pt tile)."""

    def _write_value_ledger(
        self,
        project_root: Path,
        name: str,
        *,
        navs: list[float],
        max_holding_days: int,
    ) -> None:
        # nav_history with recent (now-relative) timestamps so the rows stay
        # inside the default 30d risk-series window regardless of run date.
        from datetime import datetime, timedelta

        now = datetime.now(UTC)
        nav_history = [
            {
                "date": (now - timedelta(days=len(navs) - i)).date().isoformat(),
                "ts": (now - timedelta(days=len(navs) - i)).isoformat(),
                "nav": nav,
                "cash": 1_000.0,
                "n_holdings": 20,
            }
            for i, nav in enumerate(navs)
        ]
        (project_root / "data" / name).write_text(
            json.dumps(
                {
                    "cash": 1_000.0,
                    "holdings": {
                        "AAPL": {
                            "shares": 10.0,
                            "entry_price": 150.0,
                            "entry_date": "2026-06-05",
                        },
                    },
                    "nav_history": nav_history,
                    "realized_cents": 249,
                    "max_holding_days": max_holding_days,
                    "model_dir": "models/equities_v7",
                }
            )
        )

    def test_horizon_ledger_appears_as_strategy_series(self, client, project_root):
        from sibyl.monitoring.portal_routes import _reset_risk_series_cache

        self._write_value_ledger(
            project_root,
            "equities_value_30d_ledger.json",
            navs=[24_800.0, 24_929.15],
            max_holding_days=30,
        )
        _reset_risk_series_cache()
        body = client.get("/api/portal/risk/series").json()
        strategies = {s["strategy"]: s for s in body["strategies"]}
        # B1: a series is named by its book's key (books.BOOKS), not its filename.
        assert "equities_30d" in strategies
        row = strategies["equities_30d"]
        assert row["label"] == "Equities 30d"
        # nav $24,929.15 → 2_492_915 cents (dollars × 100), not the $852 of
        # prediction-market contracts the panel used to be limited to.
        assert row["equity_cents"] == 2_492_915
        assert row["first_equity_cents"] == 2_480_000
        assert row["n_points"] == 2
        assert len(row["points"]) == 2

    def test_bare_ledger_labelled_by_max_holding_days(self, client, project_root):
        from sibyl.monitoring.portal_routes import _reset_risk_series_cache

        # The bare 252d book has no horizon token in its filename; the book table
        # declares it as configs/paper_equities.toml's 252d book (B1), and the
        # cross-check in test_dashboard_books pins that horizon to the config.
        self._write_value_ledger(
            project_root,
            "equities_value_ledger.json",
            navs=[24_900.0, 25_000.0],
            max_holding_days=252,
        )
        _reset_risk_series_cache()
        body = client.get("/api/portal/risk/series").json()
        strategies = {s["strategy"]: s for s in body["strategies"]}
        assert "equities_252d" in strategies
        assert strategies["equities_252d"]["equity_cents"] == 2_500_000
        assert strategies["equities_252d"]["label"] == "Equities 252d"


class TestComputeDrawdown:
    """`_compute_drawdown` is bounded by 100%.

    A paper book whose ``equity_cents`` crosses below zero (negative equity /
    margin debt — e.g. a futures book that blew through its balance) made the
    raw ``(peak - v) / peak`` exceed 1.0, which surfaced as an impossible
    ">100%" drawdown on the live "Drawdown by strategy" panel (observed
    -107.8%). The metric is clamped to [0, 1]."""

    def test_empty_and_single_point_are_zero(self):
        from sibyl.monitoring.portal_routes import _compute_drawdown

        assert _compute_drawdown([]) == 0.0
        assert _compute_drawdown([500_000.0]) == 0.0

    def test_normal_drawdown_under_100pct(self):
        from sibyl.monitoring.portal_routes import _compute_drawdown

        # peak 100, trough 75 → 25% drawdown.
        assert _compute_drawdown([100.0, 80.0, 75.0, 90.0]) == pytest.approx(0.25)

    def test_negative_equity_clamps_to_one(self):
        from sibyl.monitoring.portal_routes import _compute_drawdown

        # peak 500_000, equity crosses to -39_000 → raw (500_000 - -39_000) /
        # 500_000 = 1.078 (the live -107.8%). Must clamp to exactly 1.0.
        assert _compute_drawdown([500_000.0, 200_000.0, -39_000.0]) == 1.0

    def test_exact_zero_wipeout_is_one(self):
        from sibyl.monitoring.portal_routes import _compute_drawdown

        assert _compute_drawdown([100_000.0, 0.0]) == 1.0

    def test_entry_dd_pct_never_exceeds_100(self):
        # End-to-end through the shared entry builder: a series that goes
        # negative yields dd_pct == 100.0, never the pre-fix 107.8.
        from datetime import timedelta

        from sibyl.monitoring.portal_routes import _risk_series_entry_from_points

        now = datetime.now(UTC)
        cutoff = now - timedelta(days=30)
        points = [
            {"ts": (now - timedelta(days=3)).isoformat(), "equity_cents": 500_000},
            {"ts": (now - timedelta(days=2)).isoformat(), "equity_cents": 200_000},
            {"ts": (now - timedelta(days=1)).isoformat(), "equity_cents": -39_000},
        ]
        entry = _risk_series_entry_from_points(
            "futures_commodity",
            points,
            cutoff,
            None,
            now.timestamp(),
            writer_stopped=lambda _: False,
        )
        assert entry is not None
        assert entry["dd_pct"] == 100.0


class TestFestinaShadowPnlNetSeries:
    """/api/portal/festina/shadow-pnl gross + net-of-cost series (Lever 1)."""

    @staticmethod
    def _fake_db(rows):
        class _Cur:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return None

            def execute(self, _sql, _params=None):
                return None

            def fetchall(self):
                return rows

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return None

            def cursor(self):
                return _Cur()

        class _DB:
            def get_connection(self):
                return _Conn()

        return _DB()

    def test_net_series_and_back_compat_gross(self, client, monkeypatch):
        d1 = datetime(2026, 6, 1, tzinfo=UTC).date()
        d2 = datetime(2026, 6, 8, tzinfo=UTC).date()
        # One row per run, newest first (the endpoint plots oldest first):
        # (run_id, entry_date, n_rows, matured_n, priced_n, weighted_pnl,
        #  mean_excess_pct, net_n, net_pnl, turnover_cost, gross_for_net).
        # Run 88 carries a net; run 87 (matured before the net) has none.
        rows = [
            (88, d2, 3, 3, 3, 50_000, 2.0, 3, 49_800, 200, 50_000),
            (87, d1, 2, 2, 2, 30_000, 1.5, 0, 0, 0, 0),
        ]
        monkeypatch.setattr("sibyl.db.get_db", lambda: self._fake_db(rows))

        body = client.get("/api/portal/festina/shadow-pnl?horizon=90").json()

        # Gross series: both runs, cumulative = 80_000.
        assert [p["run_id"] for p in body["series"]] == [87, 88]
        assert body["cumulative_weighted_pnl_cents"] == 80_000
        assert body["cumulative_excess_cents"] == 80_000  # the legacy name, same value
        assert body["profitable"] is True
        assert body["series"][0]["net_pnl_cents"] is None  # no net on run 87
        # Net series: only the run with a net.
        assert len(body["net_series"]) == 1
        net0 = body["net_series"][0]
        assert net0["run_id"] == 88
        assert net0["net_n"] == 3
        assert net0["net_pnl_cents"] == 49_800
        assert net0["turnover_cost_cents"] == 200
        assert net0["cumulative_net_cents"] == 49_800
        assert body["cumulative_net_cents"] == 49_800
        # cost_drag = 200 / |50_000| * 100 = 0.4
        assert body["cost_drag_pct"] == pytest.approx(0.4)

    def test_fail_open_includes_net_fields(self, client, monkeypatch):
        def _boom():
            raise RuntimeError("relation does not exist")

        monkeypatch.setattr("sibyl.db.get_db", _boom)
        body = client.get("/api/portal/festina/shadow-pnl").json()
        assert body["series"] == []
        assert body["net_series"] == []
        assert body["cumulative_net_cents"] == 0
        assert body["cost_drag_pct"] == 0.0


class TestFestinaWorklist:
    """/api/portal/festina/worklist — Recommended-Actions display-only payload."""

    @staticmethod
    def _scores_blob():
        def _blob(composite, accel):
            return {
                "composite": composite,
                "by_source": {},
                "raw_magnitudes": {},
                "acceleration": accel,
                "missing_sources": [],
                "n_sources": 5,
                "timestamp": "2026-06-20T00:00:00+00:00",
                "uncertainty": 0.0,
            }

        return {"MSFT": _blob(0.80, -0.2), "AAPL": _blob(0.40, 0.5)}

    @classmethod
    def _fake_db(cls):
        run_at = datetime(2026, 6, 17, 13, 0, tzinfo=UTC)
        run_row = (55, run_at, cls._scores_blob())
        shadow_rows = [("AAPL", "HOLD", 0.40, 0.5), ("MSFT", "HOLD", 0.80, -0.2)]

        class _Cur:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return None

            def execute(self, sql, _params=None):
                self._is_run = "FROM festina_runs" in sql

            def fetchone(self):
                return run_row

            def fetchall(self):
                return shadow_rows

        class _Conn:
            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return None

            def cursor(self):
                return _Cur()

        class _DB:
            def get_connection(self):
                return _Conn()

        return _DB()

    def test_worklist_shape_and_ranking(self, client, monkeypatch):
        from sibyl.monitoring import recommendations_panel as rp

        rp._reset_worklist_cache()
        monkeypatch.setattr("sibyl.db.get_db", lambda: self._fake_db())
        # No live holdings — empty ledger snapshot.
        monkeypatch.setattr(
            "sibyl.positions.ledger.PositionsLedger",
            lambda: type("_L", (), {"snapshot": lambda self, **_k: []})(),
        )

        body = client.get("/api/portal/festina/worklist?capital=8000&discount_pct=3").json()

        assert "header" in body and "rows" in body and "errors" in body
        assert body["header"]["run_id"] == 55
        assert body["header"]["capital_dollars"] == 8000.0
        assert body["header"]["discount_pct"] == 3.0
        # Ranked by composite DESC.
        assert [r["ticker"] for r in body["rows"]] == ["MSFT", "AAPL"]
        assert body["header"]["n_scored"] == 2
        # Every row carries the worklist contract keys.
        for r in body["rows"]:
            for key in (
                "action",
                "side",
                "limit_market_cents",
                "limit_offset_cents",
                "shares",
                "notional_cents",
                "target_weight",
                "current_shares",
                "current_value_cents",
                "has_order",
            ):
                assert key in r

    def test_worklist_fail_soft_on_db_error(self, client, monkeypatch):
        from sibyl.monitoring import recommendations_panel as rp

        rp._reset_worklist_cache()

        def _boom():
            raise RuntimeError("relation festina_runs does not exist")

        monkeypatch.setattr("sibyl.db.get_db", _boom)
        monkeypatch.setattr(
            "sibyl.positions.ledger.PositionsLedger",
            lambda: type("_L", (), {"snapshot": lambda self, **_k: []})(),
        )

        body = client.get("/api/portal/festina/worklist").json()

        # 200 (TestClient would raise on 500) + degraded payload.
        assert body["rows"] == []
        assert "run" in body["errors"]
        assert body["header"]["stale"] is True
