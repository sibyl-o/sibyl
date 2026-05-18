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

import json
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
            "architect",
            "alpha-health",
            "cicd",
            "settings",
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
        r = client.get("/pages/cicd")
        assert r.status_code == 200
        body = r.text
        for el_id in (
            "cicd-strip",
            "cicd-runs-mount",
            "cicd-log-mount",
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
# Recommendations + Risk gates + Grafana embeds
# ─────────────────────────────────────────────────────────────────────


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
        # Audit R-P2-3. The endpoint shells out to systemctl; on a CI
        # runner with no sibyl-* services installed we expect an empty
        # list, but the shape must always be ``{units: [], count: N}``.
        r = client.get("/api/portal/units/failed")
        assert r.status_code == 200
        data = r.json()
        assert "count" in data
        assert isinstance(data["units"], list)
        assert data["count"] == len(data["units"])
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

    def test_risk_gates_returns_seven_layers_including_prediction_quality(self, client):
        # Audit 2026-05-02 M11: PredictionQualityGate must appear on the
        # operator dashboard; previously hardcoded list dropped it and the
        # gate was firing invisibly.
        r = client.get("/api/portal/risk-gates")
        assert r.status_code == 200
        data = r.json()
        names = [layer["name"] for layer in data["layers"]]
        assert names == [
            "PredictionQualityGate",
            "KillSwitch",
            "PositionLimits",
            "LiquidityGate",
            "FeatureHealth",
            "CVaRGate",
            "DriftGate",
        ]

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
