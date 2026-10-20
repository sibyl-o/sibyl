"""Tests for the W1 ``/api/portal/tomorrow`` composer.

The composer aggregates seven sub-endpoints into one operator decision
surface. Each sub-section is best-effort — failure in one degrades that
section's value to an ``error`` key while the rest of the response
still renders. The tests below pin:

1. Happy path — all monkeypatched producers return real data; the
   composed response has every section populated.
2. Each sub-section soft-fails to an error string without taking the
   whole endpoint down.
3. Promotion queue sorts ``PROMOTE`` candidates ahead of ``WAIT``.

The tests opt out of bearer-middleware auth + PG via the same
fixture pattern as ``test_portal_routes.py``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from ._book_registry import required_rows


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


# ─────────────────────────────────────────────────────────────────────
# Test fakes for each sub-producer
# ─────────────────────────────────────────────────────────────────────


class _FakeSnapshot:
    """Stand-in for sibyl.monitoring.opportunities_endpoint.SportsSnapshot."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def to_dict(self) -> dict[str, Any]:
        return self._payload


class _FakeOppCache:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    async def get_or_load(self) -> _FakeSnapshot:
        return _FakeSnapshot(self._payload)


def _fake_get_cache(payload: dict[str, Any]):
    cache = _FakeOppCache(payload)
    return lambda: cache


class _FakeScorecard:
    def score_all(self) -> list[dict[str, Any]]:
        return [{"domain": "equities", "severity": "green", "score": 0.1}]

    def to_dict(self, r: Any) -> dict[str, Any]:
        # Pass through — score_all already yields dicts in the fake.
        return r if isinstance(r, dict) else {}


class _FakeFunnel:
    def report(self) -> dict[str, Any]:
        return {"_marker": "fake-report"}

    def to_dict(self, r: dict[str, Any]) -> dict[str, Any]:
        return {
            "window_days": 7,
            "stages": [{"name": "scout", "label": "Scout", "count": 12}],
            "drop_offs": {"scout_to_hypothesis": 0.4},
            "overall_conversion": 0.05,
            "total_promotions": 1,
            "_from": r.get("_marker"),
        }


# ─────────────────────────────────────────────────────────────────────
# Happy path
# ─────────────────────────────────────────────────────────────────────


class TestTomorrowComposerHappy:
    def test_returns_all_sections_populated(self, client, monkeypatch):
        """All seven sections present with non-error payloads."""
        # 1. Opportunities
        monkeypatch.setattr(
            "sibyl.monitoring.opportunities_endpoint.get_cache",
            _fake_get_cache(
                {
                    "domains": {
                        "nfl": {"opportunities": [{"ticker": "NFL-X", "edge_cents": 7}]},
                    },
                    "last_updated": "2026-05-18T12:00:00+00:00",
                }
            ),
        )

        # 2. Festina — patch DashboardDataReader.read_festina on the live reader.
        from sibyl.monitoring.ops_dashboard import DashboardDataReader

        monkeypatch.setattr(
            DashboardDataReader,
            "read_festina",
            lambda self: {
                "latest": {
                    "run_id": "r1",
                    "n_positions": 8,
                    "created_at": "2026-05-18T00:00:00+00:00",
                },
                "staleness": {"age_seconds": 3600, "is_stale": False},
                "override_rate_30d": 0.12,
            },
        )

        # 3. Domain health
        monkeypatch.setattr(
            "sibyl.monitoring.stagnation_scorecard.StagnationScorecard",
            lambda: _FakeScorecard(),
        )

        # 4. Alpha funnel — make AlphaFunnel() return our fake.
        monkeypatch.setattr("sibyl.monitoring.alpha_funnel.AlphaFunnel", lambda: _FakeFunnel())

        # 5. Halts — make list_active_halts return one halt with to_dict().
        class _FakeHalt:
            def to_dict(self) -> dict[str, Any]:
                return {
                    "strategy": "crypto_bs",
                    "layer": "CVaRGate",
                    "reason": "es_breach",
                    "age_s": 1800,
                    "recovery_checklist": ["check Festina"],
                }

        monkeypatch.setattr(
            "sibyl.monitoring.decision_support.list_active_halts",
            lambda **kwargs: [_FakeHalt()],
        )
        # read_paper_states returns a clean row for every book that requires a
        # checkpoint (#2583: a required book with no row is unread, never zero books).
        # It takes ``venues`` and ``missing`` as the reader does (#2582, #2583).
        rows = required_rows()
        monkeypatch.setattr(DashboardDataReader, "read_paper_states", lambda self, **_kw: rows)

        # 6. Promotion queue — stub ModelRegistry + AutopilotConfig.
        from sibyl.models.registry import ModelEntry

        cand = ModelEntry(
            model_id="equities_v8c",
            domain="equities",
            version=8,
            path="/tmp/fake-v8c",
            status="candidate",
            trained_at="2026-04-23T00:00:00+00:00",
            registered_at="2026-04-23T00:00:00+00:00",
            n_features=102,
            metrics={"ic": 0.12, "sharpe": 1.0, "hit_rate": 0.55},
        )
        prod = ModelEntry(
            model_id="equities_v7",
            domain="equities",
            version=7,
            path="/tmp/fake-v7",
            status="production",
            trained_at="2026-03-01T00:00:00+00:00",
            registered_at="2026-03-01T00:00:00+00:00",
            n_features=97,
            metrics={"ic": 0.10, "sharpe": 0.9, "hit_rate": 0.52},
        )

        class _FakeRegistry:
            def list_all(self, status: str | None = None) -> list[ModelEntry]:
                if status == "candidate":
                    return [cand]
                return []

            def get_production(self, domain: str) -> ModelEntry | None:
                return prod if domain == "equities" else None

        monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda: _FakeRegistry())

        # 7. Lessons store
        from sibyl.learning.lessons import Lesson

        sample_lesson = Lesson(
            id=1,
            created_at=datetime(2026, 5, 17, tzinfo=UTC),
            source="auto:tournament",
            kind="auto_promotion",
            summary="promoted equities_v8c to shadow",
            detail={},
            domain="equities",
        )

        class _FakeLessonsStore:
            def list_recent(self, **kwargs: Any) -> list[Lesson]:
                return [sample_lesson]

        monkeypatch.setattr("sibyl.learning.lessons.LessonsStore", lambda: _FakeLessonsStore())

        # Hit the endpoint.
        r = client.get("/api/portal/tomorrow")
        assert r.status_code == 200
        data = r.json()

        # Sections present
        for k in (
            "generated_at",
            "opportunities",
            "festina",
            "domain_health",
            "alpha_funnel",
            "halts",
            "promotion_queue",
            "autonomous_activity",
        ):
            assert k in data, f"missing section: {k}"

        # Spot-check each section
        assert data["opportunities"]["domains"]["nfl"]["opportunities"][0]["edge_cents"] == 7
        assert data["festina"]["latest"]["run_id"] == "r1"
        assert data["domain_health"]["count"] == 1
        assert data["alpha_funnel"]["stages"][0]["name"] == "scout"
        assert data["halts"]["count"] == 1
        assert data["halts"]["halts"][0]["layer"] == "CVaRGate"

        pq = data["promotion_queue"]
        assert pq["count"] == 1
        assert pq["candidates"][0]["model_id"] == "equities_v8c"
        # Candidate beats production on ic + sharpe + hit_rate by >5%, so PROMOTE.
        assert pq["candidates"][0]["decision"] == "PROMOTE"

        aa = data["autonomous_activity"]
        assert aa["count"] == 1
        assert aa["lessons"][0]["kind"] == "auto_promotion"


# ─────────────────────────────────────────────────────────────────────
# Soft-fail per section
# ─────────────────────────────────────────────────────────────────────


class TestTomorrowComposerSoftFail:
    """Each section's failure must NOT take down the endpoint."""

    def test_opportunities_failure_isolated(self, client, monkeypatch):
        def _boom() -> Any:
            raise RuntimeError("opportunities exploded")

        monkeypatch.setattr("sibyl.monitoring.opportunities_endpoint.get_cache", _boom)

        r = client.get("/api/portal/tomorrow")
        assert r.status_code == 200
        data = r.json()
        assert data["opportunities"]["error"]  # surfaced
        # Other sections are still present (None or populated, not missing).
        for k in ("festina", "halts", "promotion_queue", "autonomous_activity"):
            assert k in data

    def test_lessons_store_failure_isolated(self, client, monkeypatch):
        class _BoomStore:
            def list_recent(self, **kwargs: Any) -> list[Any]:
                raise RuntimeError("PG down")

        monkeypatch.setattr("sibyl.learning.lessons.LessonsStore", lambda: _BoomStore())

        r = client.get("/api/portal/tomorrow")
        assert r.status_code == 200
        data = r.json()
        assert data["autonomous_activity"]["error"]
        assert data["autonomous_activity"]["lessons"] == []
        # Spot-check siblings still rendered.
        assert "halts" in data

    def test_promotion_queue_per_candidate_isolation(self, client, monkeypatch):
        """One candidate that explodes during decide() does not block the rest."""
        from sibyl.models.registry import ModelEntry

        good_cand = ModelEntry(
            model_id="ok_v2",
            domain="equities",
            version=2,
            path="/tmp/ok2",
            status="candidate",
            trained_at="2026-04-23T00:00:00+00:00",
            registered_at="2026-04-23T00:00:00+00:00",
            n_features=10,
            metrics={"ic": 0.12, "sharpe": 1.0, "hit_rate": 0.55},
        )
        bad_cand = ModelEntry(
            model_id="bad_v3",
            domain="crypto",
            version=3,
            path="/tmp/bad3",
            status="candidate",
            trained_at="2026-04-24T00:00:00+00:00",
            registered_at="2026-04-24T00:00:00+00:00",
            n_features=8,
            metrics={"ic": "not-a-number"},  # gate _coerce_float handles cleanly
        )
        prod = ModelEntry(
            model_id="ok_v1",
            domain="equities",
            version=1,
            path="/tmp/ok1",
            status="production",
            trained_at="2026-03-01T00:00:00+00:00",
            registered_at="2026-03-01T00:00:00+00:00",
            n_features=10,
            metrics={"ic": 0.10, "sharpe": 0.9, "hit_rate": 0.52},
        )

        class _FakeRegistry:
            def list_all(self, status: str | None = None) -> list[ModelEntry]:
                return [bad_cand, good_cand] if status == "candidate" else []

            def get_production(self, domain: str) -> ModelEntry | None:
                return prod if domain == "equities" else None

        monkeypatch.setattr("sibyl.models.registry.ModelRegistry", lambda: _FakeRegistry())

        r = client.get("/api/portal/tomorrow")
        assert r.status_code == 200
        data = r.json()
        pq = data["promotion_queue"]
        # Both candidates present, good_cand sorted ahead (PROMOTE before WAIT/ERROR).
        ids = [c["model_id"] for c in pq["candidates"]]
        assert "ok_v2" in ids and "bad_v3" in ids
        assert ids[0] == "ok_v2"
