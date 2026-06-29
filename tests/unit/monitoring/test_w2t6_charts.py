"""W2-T6 chart additions — unit tests.

Covers:
  - GET /api/portal/festina/details now returns ``conviction_distribution``,
    ``min_conviction``, and ``min_conviction_source`` keys.
  - min_conviction is sourced from the live config (weights subprocess) rather
    than the bare AllocatorConfig dataclass default.  When the subprocess is
    monkeypatched to return a non-0.3 value the response reflects it with
    source="allocator_config_from_weights_cmd".
  - PG-failure graceful degradation: conviction_distribution stays [] and
    min_conviction falls back to the AllocatorConfig default (0.3) with
    source="allocator_default".

Test fixture pattern mirrors test_portal_audit_2026-05-02.py.
"""

from __future__ import annotations

from pathlib import Path

import pytest

# ─────────────────────────────────────────────────────────────────────
# Fixtures — minimal copy of the audit fixture set (same pattern)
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
    """Auth-disabled TestClient — PG patched to None (unit isolation)."""
    try:
        from fastapi.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi not installed")

    monkeypatch.setenv("SIBYL_DASHBOARD_AUTH", "off")
    monkeypatch.setenv("SIBYL_AUTH_DISABLED", "1")
    monkeypatch.setenv("SIBYL_DATA_DIR", str(project_root / "data"))

    monkeypatch.setattr(
        "sibyl.monitoring.decision_support._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    monkeypatch.setattr(
        "sibyl.monitoring.strategy_kill_switch._halt_dir",
        lambda: project_root / "data" / "kill_switches",
    )
    monkeypatch.setattr("sibyl.monitoring.portal_routes._try_pg", lambda: None)

    # Unit isolation: the festina/details path reaches PG through a get_db()
    # handle that BYPASSES the _try_pg patch above — FestinaRunRepository.get_latest
    # (module-top `from sibyl.db import get_db`) and _festina_details_pg_queries
    # (function-local import). Left open, a populated PG in the shared CI shard
    # leaks a latest run_id + conviction `composite` rows into the "empty when no
    # run" assertions, the #53 pytest-randomly flake. Disable the SibylDatabase
    # connection seam itself so EVERY PG path deterministically fail-softs to
    # empty, independent of how get_db was imported or of test ordering.
    from sibyl.db import SibylDatabase

    def _no_pg(*_a, **_k):
        raise RuntimeError("unit isolation: PG disabled in dashboard unit tests")

    monkeypatch.setattr(SibylDatabase, "get_connection", _no_pg)
    monkeypatch.setattr(SibylDatabase, "transaction", _no_pg)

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
# Tests: conviction_distribution + min_conviction keys
# ─────────────────────────────────────────────────────────────────────


class TestW2T6ConvictionDistribution:
    def test_conviction_distribution_key_present(self, client):
        """conviction_distribution key must be present in the response shape."""
        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "conviction_distribution" in body, "conviction_distribution key missing"
        assert isinstance(body["conviction_distribution"], list)

    def test_min_conviction_key_present(self, client, monkeypatch):
        """min_conviction key must be present; falls back to AllocatorConfig default (0.3)
        when the weights subprocess is unavailable.

        Since ``src/sibyl/__main__.py`` was added, ``python -m sibyl festina
        weights`` now resolves inside the unit-test env, so the weights
        subprocess succeeds and supplies a min_conviction footer
        (source="allocator_config_from_weights_cmd"). To exercise the
        *unavailable-subprocess* fallback path this test targets, we
        monkeypatch ``_read_festina_weights_cached`` to return None (the same
        value it yields when the subprocess can't be run)."""
        import sibyl.monitoring.portal_routes as _pr

        async def _no_weights(_project_root):
            return None

        monkeypatch.setattr(_pr, "_read_festina_weights_cached", _no_weights)
        _pr._FESTINA_WEIGHTS_CACHE.clear()

        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200, r.text
        body = r.json()
        assert "min_conviction" in body, "min_conviction key missing"
        # Weights subprocess unavailable → fallback to AllocatorConfig
        # default (0.3) with source="allocator_default".
        assert body["min_conviction"] == pytest.approx(0.3)
        assert "min_conviction_source" in body, "min_conviction_source key missing"
        assert body["min_conviction_source"] == "allocator_default"

    def test_min_conviction_from_runtime_config(self, client, monkeypatch):
        """When the weights subprocess returns a non-default min_conviction the
        response reflects it with source='allocator_config_from_weights_cmd',
        not the hardcoded 0.3 class default."""
        import sibyl.monitoring.portal_routes as _pr

        # Monkeypatch _read_festina_weights_cached to simulate a live config
        # where the operator has set min_conviction=0.42.
        _weights_with_gate = {
            "weights": [{"source": "accumulation", "prior": 0.5}],
            "min_sources": 3,
            "halflife_days": 13.0,
            "missing_source_policy": "zero",
            "min_conviction": 0.42,
        }

        async def _mock_weights(_project_root):
            return _weights_with_gate

        monkeypatch.setattr(_pr, "_read_festina_weights_cached", _mock_weights)
        # Also flush the TTL cache so the mock is used.
        _pr._FESTINA_WEIGHTS_CACHE.clear()

        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200, r.text
        body = r.json()

        # min_conviction must reflect the runtime value, not the 0.3 class default.
        assert body["min_conviction"] == pytest.approx(0.42), (
            f"Expected 0.42 from mocked weights payload, got {body['min_conviction']!r}"
        )
        assert body["min_conviction_source"] == "allocator_config_from_weights_cmd", (
            f"Expected source=allocator_config_from_weights_cmd, "
            f"got {body.get('min_conviction_source')!r}"
        )

    def test_pg_failure_conviction_dist_degrades_gracefully(self, client, monkeypatch):
        """When PG raises, conviction_distribution stays [] and min_conviction is 0.3."""
        from sibyl import db as sibyl_db

        def _boom(*args, **kwargs):
            raise RuntimeError("PG simulated down for W2-T6 test")

        monkeypatch.setattr(sibyl_db, "get_db", _boom)
        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200, r.text
        body = r.json()
        # PG failure must not 500; conviction_distribution stays empty list.
        assert body["conviction_distribution"] == []
        # min_conviction fallback must always be the documented default.
        assert body["min_conviction"] == pytest.approx(0.3)
        # Source must be tagged so the operator isn't misled.
        assert "min_conviction_source" in body

    def test_conviction_distribution_empty_when_no_run(self, client, monkeypatch):
        """Without a latest run the distribution is empty (no rows to bucket).

        Force the "no latest run" path explicitly (``get_latest`` → ``None``) so
        this asserts the no-run→empty LOGIC deterministically — independent of
        both real PG state AND the fixture's PG isolation. (Without the mock the
        fixture's connection-seam disable would make this pass via the fail-soft
        path instead, which is a different contract — see the dedicated
        ``test_pg_failure_conviction_dist_degrades_gracefully`` for that.)
        """
        from sibyl.trading.festina.repo import FestinaRunRepository

        monkeypatch.setattr(FestinaRunRepository, "get_latest", lambda self: None)
        r = client.get("/api/portal/festina/details")
        assert r.status_code == 200, r.text
        body = r.json()
        # latest run is None → read_festina returns early → run_id is None →
        # distribution query never runs → stays [].
        assert body["latest"] is None
        assert body["conviction_distribution"] == []

    def test_pg_isolation_active_in_dashboard_unit_tests(self, client):
        """Discriminating regression guard for the #53 pytest-randomly flake.

        The conviction histogram leaked because the festina/details endpoint
        reaches PG via a ``get_db()`` handle that BYPASSES the ``_try_pg`` patch
        (``FestinaRunRepository.get_latest`` + ``_festina_details_pg_queries``).
        With a populated PG in the shared CI shard, ``read_festina`` resolves a
        real ``latest_run_id`` and the ``SELECT composite ...`` query returns its
        ~hundreds of ``festina_shadow_positions`` rows — so the "empty when no
        run" assertion failed under unlucky orderings.

        The fixture closes that backdoor by disabling the ``SibylDatabase``
        connection seam. This test fails if that isolation is ever removed: an
        unpatched ``get_connection`` returns a context manager rather than
        raising on call, so ``pytest.raises`` would see no exception.
        """
        from sibyl.db import get_db

        with pytest.raises(RuntimeError, match="unit isolation"):
            get_db().get_connection()
