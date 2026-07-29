"""record() escalation-flag integration tests (P1c.1).

Real-PG: the single-statement upsert computes pending_escalation/last_escalated_at
in SQL (old row vs EXCLUDED); Python never re-derives the transition.
"""

from __future__ import annotations

import pytest

pytest.importorskip("psycopg2")

from sibyl.monitoring.incident_store import IncidentStore

_SIG_LIKE = "p1c1-esc-%"


@pytest.fixture
def store(monkeypatch):
    """Real-PG ``IncidentStore``, skipping cleanly if devdb01 is unreachable.

    Every test method below reuses the same fixed ``signature_hash`` (the
    escalation-transition semantics require re-hitting one row across calls
    within a test), so cleanup runs both BEFORE and AFTER each test — a prior
    test's leftover row would otherwise make ``inserted``/``pending_escalation``
    assertions here depend on test execution order. Mirrors the real-PG
    integration idiom used by ``tests/unit/learning/test_alpha_event_ledger.py``
    (``pytest.skip`` on connection failure rather than fail).

    ``tests/unit/monitoring/conftest.py``'s autouse ``_isolate_monitoring_env``
    unconditionally repoints ``DB_HOST``/``DB_PORT`` at an unreachable local
    port for EVERY test collected under this directory — including
    ``@pytest.mark.integration`` ones, unlike the root conftest's analogous
    credential scrub which exempts them. Autouse fixtures instantiate before
    explicitly-requested ones at the same scope, so re-pointing the env back
    at the real dev DB here (plus discarding any singleton a prior test may
    already have cached against the poisoned port) wins for this fixture.
    """
    import sibyl.db as _sibyl_db

    dotenv = _sibyl_db._load_dotenv()
    _sibyl_db.reset_db()
    monkeypatch.setenv("DB_HOST", dotenv.get("DB_HOST", "localhost"))
    monkeypatch.setenv("DB_PORT", dotenv.get("DB_PORT", "5432"))

    db = _sibyl_db.get_db()
    try:
        db.execute(f"DELETE FROM incidents WHERE signature_hash LIKE '{_SIG_LIKE}'")
    except Exception as exc:  # pragma: no cover - env dependent
        pytest.skip(f"devdb unavailable: {exc}")
    yield IncidentStore()
    db.execute(f"DELETE FROM incidents WHERE signature_hash LIKE '{_SIG_LIKE}'")
    _sibyl_db.reset_db()


def _record(store, sev, sig="p1c1-esc-sig"):
    return store.record(
        signature_hash=sig,
        signature_debug=f"test|{sig}",
        event_type="risk_breach",
        domain="crypto",
        entity=None,
        severity=sev,
        payload={"message": "m", "details": {}},
    )


@pytest.mark.integration
class TestEscalationFlags:
    def test_first_insert_no_flag(self, store):
        res = _record(store, "warning")
        assert res.inserted is True
        assert res.pending_escalation is False
        assert res.last_escalated_at is None

    def test_plain_recurrence_no_flag(self, store):
        _record(store, "warning")
        res = _record(store, "warning")
        assert res.inserted is False
        assert res.pending_escalation is False

    def test_warning_to_critical_sets_flag_and_timestamp(self, store):
        _record(store, "warning")
        res = _record(store, "critical")
        assert res.inserted is False
        assert res.pending_escalation is True
        assert res.last_escalated_at is not None
        assert res.severity == "critical"

    def test_critical_to_critical_no_flag(self, store):
        _record(store, "critical")
        res = _record(store, "critical")
        assert res.pending_escalation is False

    def test_info_arrival_on_warning_no_flag_no_deescalation(self, store):
        _record(store, "warning")
        res = _record(store, "warning")  # severity CASE keeps warning
        assert res.pending_escalation is False

    def test_flag_sticky_until_cleared(self, store):
        _record(store, "warning")
        r1 = _record(store, "critical")  # escalates, marker set
        r2 = _record(store, "critical")  # plain recurrence — marker STAYS set
        assert r2.pending_escalation is True
        assert r2.last_escalated_at == r1.last_escalated_at

    def test_clear_cas_matches(self, store):
        _record(store, "warning")
        res = _record(store, "critical")
        assert store.clear_pending_escalation(res.id, res.last_escalated_at) is True
        r3 = _record(store, "critical")
        assert r3.pending_escalation is False

    def test_clear_cas_stale_anchor_refuses(self, store):
        """A NEW escalation between project-success and clear must survive the clear."""
        _record(store, "warning")
        res = _record(store, "critical")
        # simulate a stale anchor (older timestamp) — clear must refuse
        import datetime as dt

        stale = res.last_escalated_at - dt.timedelta(seconds=5)
        assert store.clear_pending_escalation(res.id, stale) is False
        r = _record(store, "critical")
        assert r.pending_escalation is True
