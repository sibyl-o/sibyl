"""Real-PG integration tests for IncidentStore (spec P1a §5.5).

Run: uv run pytest tests/integration/monitoring/test_incident_store_pg.py -m integration -o "addopts=" -q
(dev DB up + alembic at 057.)
"""

from __future__ import annotations

import threading

import pytest

pytestmark = [pytest.mark.integration]
_SIG = "p1a_integ_"  # synthetic prefix for cleanup


@pytest.fixture
def db():
    try:
        from sibyl.db import SibylDatabase
    except ImportError as e:  # pragma: no cover
        pytest.skip(f"sibyl.db import failed: {e}")
    try:
        inst = SibylDatabase.from_env()
        inst.fetch_one("SELECT 1")
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"devdb unavailable: {e}")
    if inst.fetch_one("SELECT to_regclass('public.incidents')") == (None,):
        pytest.skip("incidents table missing — run `sibyl db migrate` to 057")
    if (
        inst.fetch_one(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name='incidents' AND column_name='last_projected_at'"
        )
        is None
    ):
        pytest.skip("incidents.last_projected_at missing — migrate to 057")
    yield inst
    inst.execute("DELETE FROM incidents WHERE signature_hash LIKE %s", (_SIG + "%",))


def _store():
    from sibyl.monitoring.incident_store import IncidentStore

    return IncidentStore()


def test_concurrent_record_yields_one_row_and_bumps(db):
    sig = _SIG + "concurrent"
    db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
    store = _store()
    n = 12
    results = []
    barrier = threading.Barrier(n)

    def worker():
        barrier.wait()
        results.append(
            store.record(
                signature_hash=sig,
                signature_debug="d",
                event_type="ledger_drift",
                domain="crypto",
                entity="k",
                severity="critical",
                payload={},
            )
        )

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Exactly one active row; exactly one insert; occurrence_count == N.
    row = db.fetch_one(
        "SELECT count(*), max(occurrence_count) FROM incidents "
        "WHERE signature_hash = %s AND state IN ('open','investigating','draft_pending_review')",
        (sig,),
    )
    assert row[0] == 1 and row[1] == n
    assert sum(1 for r in results if r.inserted) == 1
    assert len({r.id for r in results}) == 1


def test_claim_projection_slot_is_atomic(db):
    sig = _SIG + "claim"
    db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
    store = _store()
    r = store.record(
        signature_hash=sig,
        signature_debug="d",
        event_type="ledger_drift",
        domain="crypto",
        entity="k",
        severity="critical",
        payload={},
    )
    # record() stamps last_projected_at=now() on insert, so an immediate
    # concurrent claim would coalesce (both False — the open projection
    # already happened, which is correct behavior, just not what this test
    # wants to exercise). Age the row past the window first so the two
    # concurrent claims are genuinely racing for the SAME open slot.
    db.execute(
        "UPDATE incidents SET last_projected_at = now() - interval '2 hours' WHERE id=%s",
        (r.id,),
    )
    wins = []
    barrier = threading.Barrier(2)

    def claim():
        barrier.wait()
        wins.append(store.claim_projection_slot(r.id, 3600.0))

    ts = [threading.Thread(target=claim) for _ in range(2)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sum(1 for w in wins if w) == 1


def test_recovery_close_reopen_by_close_reason(db):
    sig = _SIG + "reopen"
    db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
    store = _store()
    r1 = store.record(
        signature_hash=sig,
        signature_debug="d",
        event_type="paper_daemon_down",
        domain="crypto",
        entity="k",
        severity="critical",
        payload={},
    )
    assert store.schedule_close(r1.id) is True
    assert store.close(r1.id, close_reason="auto_resolved") is True
    # Same signature after auto-close: a fresh active row (partial index no longer covers closed).
    r2 = store.record(
        signature_hash=sig,
        signature_debug="d",
        event_type="paper_daemon_down",
        domain="crypto",
        entity="k",
        severity="critical",
        payload={},
    )
    assert r2.inserted is True and r2.id != r1.id


def test_record_cancels_pending_close_on_new_fault(db):
    """A recurrence bump (new fault) after schedule_close() must cancel the
    pending close, so due_closes() no longer auto-closes it (I3)."""
    sig = _SIG + "cancel_close"
    db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
    store = _store()
    try:
        r = store.record(
            signature_hash=sig,
            signature_debug="d",
            event_type="ledger_drift",
            domain="crypto",
            entity="k",
            severity="critical",
            payload={},
        )
        assert store.schedule_close(r.id) is True
        # Age the pending close so it would otherwise be past the stability window.
        db.execute(
            "UPDATE incidents SET recovery_pending_since = now() - interval '2 hours' WHERE id=%s",
            (r.id,),
        )
        assert r.id in store.due_closes(0)  # would auto-close without a new fault

        # New fault recurs on the same signature.
        r2 = store.record(
            signature_hash=sig,
            signature_debug="d",
            event_type="ledger_drift",
            domain="crypto",
            entity="k",
            severity="critical",
            payload={},
        )
        assert r2.id == r.id and r2.inserted is False

        assert r.id not in store.due_closes(0)  # pending close was cancelled
    finally:
        db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))


def test_end_to_end_inhibition_real_pg(db):
    from sibyl.monitoring.incident_ingress import IncidentIngress
    from sibyl.monitoring.incident_projector_dryrun import DryRunProjector
    from sibyl.monitoring.incident_signature import compute_signature
    from sibyl.monitoring.incident_store import IncidentStore

    # The ingress computes signature_hash by SHA1-hashing (event_type, domain,
    # entity, templated-message) — compute the SAME two hashes up front so
    # cleanup/assertions target exact rows instead of a LIKE guess. This
    # matters because incident_signature.template_reason() strips bare digits
    # via `_NUM_RE` (no word-boundary anchor), so the literal `_SIG` prefix
    # ("p1a_integ_", which contains a digit) does NOT survive verbatim into
    # signature_debug — empirically it becomes "p<n>a_integ_". A LIKE '%p1a_integ_%'
    # cleanup would therefore silently match zero rows and leak them forever.
    ks_hash, _ = compute_signature("kill_switch", "crypto", None, "ks-" + _SIG)
    rb_hash, _ = compute_signature("risk_breach", "crypto", None, "rb-" + _SIG)
    db.execute("DELETE FROM incidents WHERE signature_hash IN (%s, %s)", (ks_hash, rb_hash))
    try:
        ing = IncidentIngress(IncidentStore(), DryRunProjector())
        # kill_switch opens an incident; risk_breach in the same domain is inhibited (no row).
        ing.webhook_hook("kill_switch", "ks-" + _SIG, "critical", {"domain": "crypto"})
        ing.webhook_hook("risk_breach", "rb-" + _SIG, "critical", {"domain": "crypto"})

        ks_rows = db.fetch_one(
            "SELECT count(*) FROM incidents WHERE signature_hash = %s", (ks_hash,)
        )
        assert ks_rows[0] == 1  # the kill_switch incident WAS recorded
        rb_rows = db.fetch_one(
            "SELECT count(*) FROM incidents WHERE signature_hash = %s", (rb_hash,)
        )
        assert rb_rows[0] == 0  # inhibited by the active kill_switch — never recorded
    finally:
        db.execute("DELETE FROM incidents WHERE signature_hash IN (%s, %s)", (ks_hash, rb_hash))


def _record_esc(store, sev: str, sig: str):
    return store.record(
        signature_hash=sig,
        signature_debug=f"test|{sig}",
        event_type="risk_breach",
        domain="crypto",
        entity=None,
        severity=sev,
        payload={"message": "m", "details": {}},
    )


class TestEscalationFlags:
    """pending_escalation / last_escalated_at transitions (P1c.1, migration 058).

    Each test re-hits one fixed row across several ``record()`` calls (the
    escalation-transition semantics require it), so — like the module's other
    tests — cleanup runs before the test via an explicit DELETE keyed on the
    test's own ``signature_hash``; the ``db`` fixture's teardown (``LIKE
    _SIG + '%'``) sweeps it afterward.
    """

    def test_first_insert_no_flag(self, db):
        sig = _SIG + "esc_first_insert"
        db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
        store = _store()
        res = _record_esc(store, "warning", sig)
        assert res.inserted is True
        assert res.pending_escalation is False
        assert res.last_escalated_at is None

    def test_plain_recurrence_no_flag(self, db):
        sig = _SIG + "esc_plain_recurrence"
        db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
        store = _store()
        _record_esc(store, "warning", sig)
        res = _record_esc(store, "warning", sig)
        assert res.inserted is False
        assert res.pending_escalation is False

    def test_warning_to_critical_sets_flag_and_timestamp(self, db):
        sig = _SIG + "esc_warn_to_crit"
        db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
        store = _store()
        _record_esc(store, "warning", sig)
        res = _record_esc(store, "critical", sig)
        assert res.inserted is False
        assert res.pending_escalation is True
        assert res.last_escalated_at is not None
        assert res.severity == "critical"

    def test_critical_to_critical_no_flag(self, db):
        sig = _SIG + "esc_crit_to_crit"
        db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
        store = _store()
        _record_esc(store, "critical", sig)
        res = _record_esc(store, "critical", sig)
        assert res.pending_escalation is False

    def test_info_arrival_on_warning_no_flag_no_deescalation(self, db):
        """A lower-severity ``info`` arrival on a ``warning`` incident must
        neither raise the escalation flag NOR de-escalate the stored
        severity — the monotonic CASE keeps the higher prior severity."""
        sig = _SIG + "esc_info_no_deescalate"
        db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
        store = _store()
        _record_esc(store, "warning", sig)
        res = _record_esc(store, "info", sig)
        assert res.pending_escalation is False
        assert res.severity == "warning"

    def test_flag_sticky_until_cleared(self, db):
        sig = _SIG + "esc_sticky"
        db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
        store = _store()
        _record_esc(store, "warning", sig)
        r1 = _record_esc(store, "critical", sig)  # escalates, marker set
        r2 = _record_esc(store, "critical", sig)  # plain recurrence — marker STAYS set
        assert r2.pending_escalation is True
        assert r2.last_escalated_at == r1.last_escalated_at

    def test_clear_cas_matches(self, db):
        sig = _SIG + "esc_clear_cas"
        db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
        store = _store()
        _record_esc(store, "warning", sig)
        res = _record_esc(store, "critical", sig)
        assert store.clear_pending_escalation(res.id, res.last_escalated_at) is True
        r3 = _record_esc(store, "critical", sig)
        assert r3.pending_escalation is False

    def test_clear_cas_stale_anchor_refuses(self, db):
        """A NEW escalation between project-success and clear must survive the clear."""
        sig = _SIG + "esc_stale_anchor"
        db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
        store = _store()
        _record_esc(store, "warning", sig)
        res = _record_esc(store, "critical", sig)
        import datetime as dt

        stale = res.last_escalated_at - dt.timedelta(seconds=5)
        assert store.clear_pending_escalation(res.id, stale) is False
        r = _record_esc(store, "critical", sig)
        assert r.pending_escalation is True


class TestLoadSnapshotPg:
    """Real-PG smoke test for ``incident_digest.load_snapshot`` (P1c.1 review
    finding: it had zero test coverage anywhere — Task 7's script tests inject
    a fake loader, and the unit tests in test_incident_digest.py deliberately
    construct ``DigestSnapshot`` directly rather than touching the DB). This
    is not a full behavioral suite, just a smoke test that the loader's SQL
    actually runs against the live schema and reflects a seeded row.
    """

    def test_seeded_incident_appears_in_snapshot_then_escalation_bumps_it(self, db):
        from datetime import UTC, datetime

        from sibyl.monitoring.incident_digest import load_snapshot

        sig = _SIG + "digest_smoke"
        db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
        store = _store()
        try:
            for _ in range(3):
                _record_esc(store, "warning", sig)

            snap = load_snapshot(datetime.now(UTC))
            matches = [r for r in snap.top_open if sig in r["signature_debug"]]
            assert matches, f"seeded signature {sig!r} not found in top_open: {snap.top_open}"
            assert snap.open_by_severity.get("warning", 0) >= 1
            assert snap.opened_24h >= 1
            assert isinstance(snap.escalated_24h, int) and snap.escalated_24h >= 0

            _record_esc(store, "critical", sig)  # escalate warning -> critical

            snap2 = load_snapshot(datetime.now(UTC))
            assert snap2.escalated_24h >= 1
        finally:
            db.execute("DELETE FROM incidents WHERE signature_hash = %s", (sig,))
