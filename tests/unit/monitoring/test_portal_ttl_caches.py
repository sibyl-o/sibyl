"""Tests for the hot-endpoint TTL caches added in perf Wave 1.

Covers:
  - _NAV_CACHE: same (curve, window_h) key → single compute, second call served
    from cache.
  - _NAV_CACHE: distinct keys do NOT collide (each key computes independently).
  - _WORKLIST_CACHE: second call within TTL served from cache.
  - Festina cohort field still present in worklist response (field is NOT dropped
    by the cache decoupling).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

# ─────────────────────────────────────────────────────────────
# Shared fixtures (mirror test_portal_worklist.py)
# ─────────────────────────────────────────────────────────────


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

    app = create_app(project_root)
    return TestClient(app)


# ─────────────────────────────────────────────────────────────
# NAV cache tests
# ─────────────────────────────────────────────────────────────


class TestNavCache:
    """_NAV_CACHE keyed on (curve, window_h) — two polls with the same params
    must invoke the underlying nav helpers once; distinct params must not
    collide."""

    def _stub_navmod(self, monkeypatch: pytest.MonkeyPatch, call_counter: list[int]) -> None:
        """Patch the navmod helpers called inside api_portal_portfolio_nav."""
        import sibyl.positions.nav as navmod_real

        class _FakeSnap:
            total_nav_cents = 1_000_000
            paper_day_pnl_cents = 0
            live_cash_cents = 0
            live_value_cents = 0
            # Task 6 (three-tier realness split): the curve=true fallback's
            # ledger pedestal now also reads the broker-paper fields.
            broker_paper_cash_cents = 0
            broker_paper_value_cents = 0

            def to_dict(self) -> dict[str, Any]:
                call_counter.append(1)
                return {"total_nav_cents": self.total_nav_cents, "paper_day_pnl_cents": 0}

        monkeypatch.setattr(navmod_real, "compute_snapshot", lambda _states: _FakeSnap())
        monkeypatch.setattr(navmod_real, "day_open_nav_cents", lambda **kw: None)
        monkeypatch.setattr(navmod_real, "history", lambda **kw: [])
        monkeypatch.setattr(navmod_real, "reconstruct_curve", lambda *a, **kw: [])

    def test_same_key_served_from_cache(self, client, monkeypatch: pytest.MonkeyPatch) -> None:
        """Two nav calls with the same (curve=false, window_h=168) → one compute."""
        from sibyl.monitoring import portal_routes

        portal_routes._reset_nav_cache()

        call_count: list[int] = []
        self._stub_navmod(monkeypatch, call_count)

        r1 = client.get("/api/portal/portfolio/nav?curve=false&window_h=168")
        assert r1.status_code == 200
        r2 = client.get("/api/portal/portfolio/nav?curve=false&window_h=168")
        assert r2.status_code == 200

        # compute_snapshot (via to_dict) was called exactly once — second call cached.
        assert len(call_count) == 1, (
            f"expected 1 compute (cache hit on 2nd call), got {len(call_count)}"
        )
        # Cached response is byte-equivalent to the original.
        assert r1.json() == r2.json()

    def test_distinct_keys_do_not_collide(self, client, monkeypatch: pytest.MonkeyPatch) -> None:
        """curve=false/window_h=168 and curve=true/window_h=48 must each compute
        independently and be cached under separate keys."""
        from sibyl.monitoring import portal_routes

        portal_routes._reset_nav_cache()

        call_count: list[int] = []
        self._stub_navmod(monkeypatch, call_count)

        # First combination: topbar call (curve=false, default window_h=168).
        r1 = client.get("/api/portal/portfolio/nav?curve=false&window_h=168")
        assert r1.status_code == 200

        # Second combination: Live page call (curve=true, window_h=48).
        # Must NOT be served from the previous cache entry.
        r2 = client.get("/api/portal/portfolio/nav?curve=true&window_h=48")
        assert r2.status_code == 200

        # Both calls hit the compute path — two distinct cache slots.
        assert len(call_count) == 2, f"expected 2 computes (distinct keys), got {len(call_count)}"

        # A third call with the first key is now cached → still 2 total computes.
        r3 = client.get("/api/portal/portfolio/nav?curve=false&window_h=168")
        assert r3.status_code == 200
        assert len(call_count) == 2, (
            f"expected no extra compute on cache-hit, got {len(call_count)}"
        )


# ─────────────────────────────────────────────────────────────
# Worklist cache tests
# ─────────────────────────────────────────────────────────────


class TestWorklist:
    """_WORKLIST_CACHE: second call within TTL must be served from cache.
    Festina cohort item must still appear in the response after decoupling."""

    def test_second_call_served_from_cache(self, client, monkeypatch: pytest.MonkeyPatch) -> None:
        """Two worklist calls within TTL → one aggregation; results are identical."""
        from sibyl.monitoring import portal_routes

        portal_routes._reset_worklist_cache()

        # Spy on LessonsStore.list_recent — it is called once per full aggregation
        # (step 3 of the worklist build).  If the second call is cache-served, this
        # is never called a second time.
        lesson_call_count: list[int] = []

        class _FakeLessons:
            def list_recent(self, *a: Any, **kw: Any) -> list[Any]:
                lesson_call_count.append(1)
                return []

        monkeypatch.setattr(
            "sibyl.learning.lessons.LessonsStore",
            lambda: _FakeLessons(),
        )
        # Stub the cohort helper so no real DB access happens.
        monkeypatch.setattr(portal_routes, "_get_festina_cohort_item", lambda: None)

        r1 = client.get("/api/portal/worklist")
        assert r1.status_code == 200
        r2 = client.get("/api/portal/worklist")
        assert r2.status_code == 200

        # LessonsStore.list_recent called exactly once (cache hit on 2nd call).
        assert len(lesson_call_count) == 1, (
            f"expected 1 aggregation (cache hit on 2nd), got {len(lesson_call_count)}"
        )
        assert r1.json() == r2.json()

    def test_festina_cohort_item_present_when_matured(
        self, client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When a cohort has matured, the `kind=cohort` item still appears in the
        worklist response — the cache decoupling must NOT drop the field."""
        from sibyl.monitoring import portal_routes

        portal_routes._reset_worklist_cache()

        cohort_item: dict[str, Any] = {
            "severity": "low",
            "kind": "cohort",
            "summary": "festina cohort matured (run #42 from 2025-09-20); backfill due",
            "action": "backfill",
            "link": "festina",
            "ts": "2025-09-20T00:00:00+00:00",
        }
        monkeypatch.setattr(portal_routes, "_get_festina_cohort_item", lambda: cohort_item)

        r = client.get("/api/portal/worklist")
        assert r.status_code == 200
        body = r.json()
        cohort_items = [i for i in body.get("items", []) if i.get("kind") == "cohort"]
        assert len(cohort_items) == 1, (
            f"expected 1 cohort item in worklist, got {len(cohort_items)}: {body['items']}"
        )
        assert cohort_items[0]["action"] == "backfill"

    def test_festina_cohort_absent_when_no_matured_cohort(
        self, client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When _get_festina_cohort_item returns None, no cohort item appears."""
        from sibyl.monitoring import portal_routes

        portal_routes._reset_worklist_cache()

        monkeypatch.setattr(portal_routes, "_get_festina_cohort_item", lambda: None)

        r = client.get("/api/portal/worklist")
        assert r.status_code == 200
        body = r.json()
        cohort_items = [i for i in body.get("items", []) if i.get("kind") == "cohort"]
        assert cohort_items == [], f"expected no cohort items, got {cohort_items}"


# ─────────────────────────────────────────────────────────────
# Audit summary route-level TTL cache tests (audit-strip-blank-loading P2)
# ─────────────────────────────────────────────────────────────


class TestAuditSummaryCache:
    """_AUDIT_SUMMARY_CACHE keyed on window string — second call within TTL must
    be served from cache without re-scanning the audit trail files."""

    def _stub_summarize(self, monkeypatch: pytest.MonkeyPatch, call_counter: list[int]) -> None:
        """Patch summarize_audit_trail so we can count how many times it runs."""
        import sibyl.monitoring.portal_routes as pr

        _orig = pr.summarize_audit_trail

        def _fake(project_root: Any, *, window_seconds: int, **kw: Any) -> dict[str, Any]:
            call_counter.append(1)
            return {
                "window_seconds": window_seconds,
                "since": "2026-06-01T00:00:00+00:00",
                "until": "2026-06-02T00:00:00+00:00",
                "total": 42,
                "by_event_type": {"SIGNAL": 40, "RISK_CHECK": 2},
                "overrides": 0,
                "kill_switches": 0,
                "rejected_orders": 0,
                "blocked_risk_checks": 1,
                "blocked_risk_checks_by_reason": {"Liquidity block": 1},
                "window_covered": [
                    "2026-06-01T00:00:00+00:00",
                    "2026-06-02T00:00:00+00:00",
                ],
                "archives_scanned": 0,
                "live_scanned": True,
            }

        monkeypatch.setattr(pr, "summarize_audit_trail", _fake)

    def test_second_call_served_from_cache(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two summary calls with the same window → summarize runs once."""
        from sibyl.monitoring import portal_routes

        portal_routes._reset_audit_summary_cache()

        call_count: list[int] = []
        self._stub_summarize(monkeypatch, call_count)

        r1 = client.get("/api/audit-trail/summary?window=24h")
        assert r1.status_code == 200
        r2 = client.get("/api/audit-trail/summary?window=24h")
        assert r2.status_code == 200

        assert len(call_count) == 1, (
            f"expected 1 scan (cache hit on 2nd call), got {len(call_count)}"
        )
        assert r1.json() == r2.json()

    def test_distinct_windows_do_not_collide(
        self, client: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """24h and 7d window keys must be cached independently."""
        from sibyl.monitoring import portal_routes

        portal_routes._reset_audit_summary_cache()

        call_count: list[int] = []
        self._stub_summarize(monkeypatch, call_count)

        r1 = client.get("/api/audit-trail/summary?window=24h")
        assert r1.status_code == 200

        r2 = client.get("/api/audit-trail/summary?window=7d")
        assert r2.status_code == 200

        # Both windows computed independently — no key collision.
        assert len(call_count) == 2, (
            f"expected 2 scans (distinct window keys), got {len(call_count)}"
        )

        # A third call with the first window is now cached — still 2 total.
        r3 = client.get("/api/audit-trail/summary?window=24h")
        assert r3.status_code == 200
        assert len(call_count) == 2, f"expected no extra scan on cache-hit, got {len(call_count)}"
