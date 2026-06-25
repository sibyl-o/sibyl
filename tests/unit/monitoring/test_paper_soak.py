"""Unit tests for PaperSoakProgress.

Uses in-memory fakes for ModelRegistry + SibylDatabase so the suite never
touches PG. Time is injected via the ``now`` constructor arg so the 28-day
clock can be exercised deterministically.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sibyl.monitoring.paper_soak import (
    SOAK_DAYS_TARGET,
    SOAK_EVENTS_TARGET,
    PaperSoakProgress,
    PaperSoakReport,
)

NOW = datetime(2026, 5, 16, 12, 0, tzinfo=UTC)


@dataclass
class _FakeEntry:
    domain: str
    status: str
    registered_at: str
    trained_at: str = ""
    # Empty-string default keeps the legacy tests' current_model_ids empty (the
    # §7 model_id provenance check skips when no current model_id is known);
    # provenance tests opt in by passing a real model_id.
    model_id: str = ""


class _FakeRegistry:
    def __init__(self, entries: list[_FakeEntry] | None = None) -> None:
        self._entries = entries or []

    # Mirror ModelRegistry's real public method name (list_all). The mock
    # previously exposed list(), which matched the buggy caller and let the
    # AttributeError regression pass CI undetected (2026-05-29 audit).
    def list_all(self, domain: str | None = None, status: str | None = None) -> list[_FakeEntry]:
        out = self._entries
        if domain is not None:
            out = [e for e in out if e.domain == domain]
        if status is not None:
            out = [e for e in out if e.status == status]
        return out


class _FakeDb:
    """Minimal SibylDatabase stub — mirrors the real ``fetch_one`` interface.

    The prior stub exposed ``.query()``, a method ``SibylDatabase`` does not have
    (it has fetch_one/fetch_all/transaction). That masked the production
    AttributeError that zeroed every soak gate — the test agreed with the bug.
    fetch_one returns a tuple-or-None, exactly like the real handle. 2026-06-03.
    """

    def __init__(self) -> None:
        self.settlement_counts: dict[str, int] = {}
        # domain → chat_actions.status of the latest PROMOTION_APPROVAL row.
        # Valid statuses are pending/confirmed/denied/expired/consumed — an
        # operator approval lands as 'confirmed' (NOT the phantom 'resolved'
        # the consumer + this stub both used before 2026-06-10).
        self.approvals: dict[str, str] = {}
        # Optional per-domain §7 provenance fields. Default payload {} + ts None
        # make the model_id/recency checks skip, so a bare approvals[domain]=
        # 'confirmed' still reads as 'approved' (legacy behaviour). Provenance
        # tests populate these to exercise forced/stale_model/stale_age rejection.
        self.approval_payloads: dict[str, dict] = {}
        self.approval_ts: dict[str, datetime | None] = {}
        self.reconcile_ts: dict[str, datetime] = {}  # domain → newest broker_reconciled_ts

    def fetch_one(self, sql: str, params: tuple) -> tuple | None:
        if "FROM sibyl_events" in sql and "channel = 'settlement'" in sql:
            return (self.settlement_counts.get(params[0], 0),)
        if "FROM chat_actions" in sql and "PROMOTION_APPROVAL" in sql:
            val = self.approvals.get(params[0])
            if val is None:
                return None
            # Mirror the real 3-column SELECT (status, payload, requested_at).
            return (val, self.approval_payloads.get(params[0], {}), self.approval_ts.get(params[0]))
        if "FROM positions_ledger" in sql and "broker_reconciled_ts" in sql:
            return (self.reconcile_ts.get(params[0]),)
        return None


class TestPaperSoakReport:
    def test_not_in_soak_when_no_entries(self):
        reg = _FakeRegistry([])
        db = _FakeDb()
        soak = PaperSoakProgress(reg, db, domains=("crypto",), now=NOW)
        report = soak.report_one("crypto")
        assert report.status == "not_in_soak"
        assert report.gate_verdict == "NOT_IN_SOAK"
        assert report.soak_start is None
        assert report.days_elapsed is None
        assert report.settlement_events == 0
        assert report.blockers == ["no shadow_production/production model registered"]

    def test_in_progress_with_clock_blocker(self):
        # Soak started 10 days ago — under the 28d target.
        soak_start = (NOW - timedelta(days=10)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="crypto", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["crypto"] = 200  # comfortably above events target
        soak = PaperSoakProgress(reg, db, domains=("crypto",), now=NOW)
        report = soak.report_one("crypto")
        assert report.status == "in_progress"
        assert report.gate_verdict == "WAITING"
        assert report.days_elapsed == 10
        assert any("clock" in b for b in report.blockers)
        assert not any("events" in b for b in report.blockers)
        assert any("approval" in b for b in report.blockers)  # nothing resolved yet

    def test_live_when_all_gates_pass_approved_and_reconciled(self):
        # ADR-020 Phase-1 A: all measurable §7 gates green AND operator sign-off
        # recorded AND the broker ledger freshly reconciled → LIVE (the verdict the
        # live-routing interlock reads). Previously LIVE was hardcoded-unreachable.
        soak_start = (NOW - timedelta(days=SOAK_DAYS_TARGET + 1)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="nhl", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["nhl"] = SOAK_EVENTS_TARGET + 5
        db.approvals["nhl"] = "confirmed"  # operator signed off (real status)
        db.reconcile_ts["nhl"] = NOW - timedelta(minutes=5)  # fresh reconciliation
        soak = PaperSoakProgress(reg, db, domains=("nhl",), now=NOW)
        report = soak.report_one("nhl")
        assert report.gate_verdict == "LIVE"
        assert report.status == "live"
        assert report.approval_status == "approved"
        assert report.blockers == []

    def test_not_live_when_approved_but_unreconciled(self):
        # ADR-020 safety-review fix: a never-reconciled ('unknown') ledger must NOT
        # admit LIVE even with gates green + operator approval — it renders READY,
        # not LIVE, so the live-routing interlock refuses. (Closes the finding that
        # 'unknown' left the §7 reconciliation gate decorative.)
        soak_start = (NOW - timedelta(days=SOAK_DAYS_TARGET + 1)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="nhl", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["nhl"] = SOAK_EVENTS_TARGET + 5
        db.approvals["nhl"] = "confirmed"
        # No reconcile_ts → reconciliation == "unknown".
        soak = PaperSoakProgress(reg, db, domains=("nhl",), now=NOW)
        report = soak.report_one("nhl")
        assert report.gate_verdict == "READY"  # approved + gates green, but NOT live
        assert report.gate_verdict != "LIVE"

    def test_ready_for_approval_when_only_approval_pending(self):
        # All measurable gates pass; the operator sign-off is the only
        # blocker → READY_FOR_APPROVAL (distinct from WAITING). This is
        # exactly crypto's situation in the 2026-06-09 flywheel audit.
        soak_start = (NOW - timedelta(days=SOAK_DAYS_TARGET + 1)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="crypto", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["crypto"] = SOAK_EVENTS_TARGET + 100
        db.reconcile_ts["crypto"] = NOW - timedelta(minutes=5)  # fresh → reconciled
        # No approval row → approval='pending'
        soak = PaperSoakProgress(reg, db, domains=("crypto",), now=NOW)
        report = soak.report_one("crypto")
        assert report.gate_verdict == "READY_FOR_APPROVAL"
        assert report.status == "ready"  # counts toward "promotion-ready"
        assert report.approval_status == "pending"
        assert report.blockers == ["approval: pending operator /promote_from_shadow"]

    def test_waiting_not_ready_for_approval_when_measurable_gate_fails(self):
        # Approval pending AND a measurable gate short → plain WAITING, NOT
        # READY_FOR_APPROVAL (don't advertise a domain as approvable when it
        # hasn't earned it).
        soak_start = (NOW - timedelta(days=5)).isoformat()  # under 28d
        reg = _FakeRegistry(
            [_FakeEntry(domain="crypto", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["crypto"] = SOAK_EVENTS_TARGET + 100
        soak = PaperSoakProgress(reg, db, domains=("crypto",), now=NOW)
        report = soak.report_one("crypto")
        assert report.gate_verdict == "WAITING"
        assert any("clock" in b for b in report.blockers)

    def test_confirmed_approval_clears_the_gate(self):
        # A 'confirmed' PROMOTION_APPROVAL row makes approval='approved'. With all
        # measurable gates also green (events + fresh reconciliation), the verdict
        # is LIVE per ADR-020 Phase-1 A — the terminal live-eligible state, not
        # stuck WAITING on the phantom 'resolved' status the old code compared.
        soak_start = (NOW - timedelta(days=SOAK_DAYS_TARGET + 1)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="crypto", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["crypto"] = SOAK_EVENTS_TARGET + 100
        db.reconcile_ts["crypto"] = NOW - timedelta(minutes=5)
        db.approvals["crypto"] = "confirmed"
        soak = PaperSoakProgress(reg, db, domains=("crypto",), now=NOW)
        report = soak.report_one("crypto")
        assert report.approval_status == "approved"
        assert report.gate_verdict == "LIVE"

    # ── ADR-020 §7 provenance-binding (2026-06-23) ────────────────────────────
    # A confirmed PROMOTION_APPROVAL row is no longer sufficient on its own to
    # admit a live order: the sign-off must be unforced, for the model that is
    # still current, and recent. These guard the asymmetry "an approval may
    # authorise a *promotion* but not necessarily a *live order*".

    def _live_ready_db(self, model_id: str) -> tuple[_FakeRegistry, _FakeDb]:
        """Registry + DB with every *measurable* §7 gate green for nhl/model_id.

        Caller sets the approval provenance fields to exercise one rejection.
        """
        soak_start = (NOW - timedelta(days=SOAK_DAYS_TARGET + 1)).isoformat()
        reg = _FakeRegistry(
            [
                _FakeEntry(
                    domain="nhl",
                    status="shadow_production",
                    registered_at=soak_start,
                    model_id=model_id,
                )
            ]
        )
        db = _FakeDb()
        db.settlement_counts["nhl"] = SOAK_EVENTS_TARGET + 5
        db.reconcile_ts["nhl"] = NOW - timedelta(minutes=5)
        db.approvals["nhl"] = "confirmed"
        return reg, db

    def test_forced_approval_never_admits_live(self):
        # A --force'd sign-off bypassed the canary gates → it may promote, but a
        # live order must still be refused (forced → not 'approved').
        reg, db = self._live_ready_db("nhl_v1")
        db.approval_payloads["nhl"] = {"model_id": "nhl_v1", "forced": True}
        db.approval_ts["nhl"] = NOW - timedelta(days=1)
        report = PaperSoakProgress(reg, db, domains=("nhl",), now=NOW).report_one("nhl")
        assert report.approval_status == "forced"
        assert report.gate_verdict != "LIVE"
        assert any("approval: forced" in b for b in report.blockers)

    def test_stale_model_approval_never_admits_live(self):
        # The approval named a model that has since been replaced (current model
        # is nhl_v2, approval was for nhl_v1) → provenance mismatch, not LIVE.
        reg, db = self._live_ready_db("nhl_v2")
        db.approval_payloads["nhl"] = {"model_id": "nhl_v1"}
        db.approval_ts["nhl"] = NOW - timedelta(days=1)
        report = PaperSoakProgress(reg, db, domains=("nhl",), now=NOW).report_one("nhl")
        assert report.approval_status == "stale_model"
        assert report.gate_verdict != "LIVE"

    def test_stale_age_approval_never_admits_live(self):
        # An approval older than the 14-day freshness window must be re-confirmed
        # before it can admit a real order.
        reg, db = self._live_ready_db("nhl_v1")
        db.approval_payloads["nhl"] = {"model_id": "nhl_v1"}
        db.approval_ts["nhl"] = NOW - timedelta(days=20)
        report = PaperSoakProgress(reg, db, domains=("nhl",), now=NOW).report_one("nhl")
        assert report.approval_status == "stale_age"
        assert report.gate_verdict != "LIVE"

    def test_valid_provenance_admits_live(self):
        # Positive control: unforced + current-model + recent + gates green +
        # reconciled → LIVE. (Proves the provenance checks don't over-reject.)
        reg, db = self._live_ready_db("nhl_v1")
        db.approval_payloads["nhl"] = {"model_id": "nhl_v1", "forced": False}
        db.approval_ts["nhl"] = NOW - timedelta(days=3)
        report = PaperSoakProgress(reg, db, domains=("nhl",), now=NOW).report_one("nhl")
        assert report.approval_status == "approved"
        assert report.gate_verdict == "LIVE"

    def test_denied_approval_reads_as_pending(self):
        soak_start = (NOW - timedelta(days=SOAK_DAYS_TARGET + 1)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="crypto", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["crypto"] = SOAK_EVENTS_TARGET + 100
        db.reconcile_ts["crypto"] = NOW - timedelta(minutes=5)
        db.approvals["crypto"] = "denied"
        soak = PaperSoakProgress(reg, db, domains=("crypto",), now=NOW)
        report = soak.report_one("crypto")
        assert report.approval_status == "pending"
        assert report.gate_verdict == "READY_FOR_APPROVAL"

    def test_production_status_is_not_live(self):
        # Registry status=production means the production MODEL, NOT live routing.
        # Per ADR-004 a domain only goes live on an operator /promote_from_shadow.
        # A production model at a 2-day clock must therefore be WAITING (mid-soak),
        # NOT LIVE — the previous code short-circuited to LIVE and made every
        # in-soak domain render "LIVE" at a 25/28 clock.
        soak_start = (NOW - timedelta(days=2)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="equities", status="production", registered_at=soak_start)]
        )
        db = _FakeDb()
        soak = PaperSoakProgress(reg, db, domains=("equities",), now=NOW)
        report = soak.report_one("equities")
        assert report.gate_verdict == "WAITING"
        assert report.status == "in_progress"
        assert any("clock" in b for b in report.blockers)

    def test_event_blocker_only(self):
        soak_start = (NOW - timedelta(days=SOAK_DAYS_TARGET + 1)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="weather", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["weather"] = 25  # well short of 100
        db.approvals["weather"] = "resolved"
        soak = PaperSoakProgress(reg, db, domains=("weather",), now=NOW)
        report = soak.report_one("weather")
        assert report.gate_verdict == "WAITING"
        assert any("events: 25 / 100" in b for b in report.blockers)
        assert not any("clock" in b for b in report.blockers)

    def test_earliest_registration_wins_when_multiple(self):
        # Two shadow models — soak_start should be the older one.
        older = (NOW - timedelta(days=40)).isoformat()
        newer = (NOW - timedelta(days=5)).isoformat()
        reg = _FakeRegistry(
            [
                _FakeEntry(domain="mlb", status="shadow_production", registered_at=newer),
                _FakeEntry(domain="mlb", status="shadow_production", registered_at=older),
            ]
        )
        db = _FakeDb()
        soak = PaperSoakProgress(reg, db, domains=("mlb",), now=NOW)
        report = soak.report_one("mlb")
        assert report.days_elapsed == 40

    def test_settlement_count_uses_fetch_one(self):
        # Regression: the gate must read REAL settlement counts via fetch_one,
        # not silently zero them (the .query() AttributeError bug). Below-target
        # settlements must produce an events blocker — proving the count flows.
        soak_start = (NOW - timedelta(days=SOAK_DAYS_TARGET + 1)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="crypto", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["crypto"] = 42
        soak = PaperSoakProgress(reg, db, domains=("crypto",), now=NOW)
        report = soak.report_one("crypto")
        assert report.settlement_events == 42
        assert any("events: 42 / 100" in b for b in report.blockers)

    def test_reconciliation_status_reflects_ledger_age(self):
        soak_start = (NOW - timedelta(days=SOAK_DAYS_TARGET + 1)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="nhl", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["nhl"] = SOAK_EVENTS_TARGET + 5
        db.approvals["nhl"] = "resolved"
        soak = PaperSoakProgress(reg, db, domains=("nhl",), now=NOW)
        # No ledger row → unknown (not a blocker).
        assert soak.report_one("nhl").reconciliation_status == "unknown"
        # Fresh reconcile (5 min ago) → reconciled.
        db.reconcile_ts["nhl"] = NOW - timedelta(minutes=5)
        assert soak.report_one("nhl").reconciliation_status == "reconciled"
        # Stale reconcile (3h ago, past the 1h freshness window) → stale + blocker.
        db.reconcile_ts["nhl"] = NOW - timedelta(hours=3)
        report = soak.report_one("nhl")
        assert report.reconciliation_status == "stale"
        assert any("reconciliation" in b for b in report.blockers)

    def test_report_all_returns_one_per_domain(self):
        reg = _FakeRegistry([])
        db = _FakeDb()
        domains = ("crypto", "nfl", "weather")
        soak = PaperSoakProgress(reg, db, domains=domains, now=NOW)
        reports = soak.report_all()
        assert len(reports) == 3
        assert [r.domain for r in reports] == list(domains)


class TestExplainerCountConsistency:
    """The dashboard explainer is generated from the same payload as the table.

    These tests assert that the NOT_IN_SOAK count derived from report_all()
    matches a fresh filter over the same rows — i.e. the invariant that the JS
    explainer is supposed to enforce (paper-soak-1 fix).  A static hardcoded
    text block cannot drift because the count is never computed separately.
    """

    def test_not_in_soak_count_matches_table_membership(self):
        # 2 domains in soak, 1 not — the explainer derived from the payload must
        # agree with the table rows for the same payload.
        soak_start = (NOW - timedelta(days=10)).isoformat()
        reg = _FakeRegistry(
            [
                _FakeEntry(domain="equities", status="production", registered_at=soak_start),
                _FakeEntry(domain="crypto", status="shadow_production", registered_at=soak_start),
            ]
        )
        db = _FakeDb()
        domains = ("equities", "crypto", "nfl")
        soak = PaperSoakProgress(reg, db, domains=domains, now=NOW)
        reports = soak.report_all()

        # Build the same counts the JS would compute.
        not_in_soak = [r for r in reports if r.gate_verdict == "NOT_IN_SOAK"]
        in_soak = [r for r in reports if r.gate_verdict != "NOT_IN_SOAK"]

        # The explainer list == the NOT_IN_SOAK rows, never more, never less.
        assert len(not_in_soak) == 1
        assert not_in_soak[0].domain == "nfl"
        assert len(in_soak) == 2

        # Cross-check: the explainer domain list (what JS renders) is exactly
        # the NOT_IN_SOAK rows — no hardcoded names.
        explainer_domains = [r.domain for r in reports if r.gate_verdict == "NOT_IN_SOAK"]
        table_not_in_soak_domains = [r.domain for r in reports if r.status == "not_in_soak"]
        assert explainer_domains == table_not_in_soak_domains

    def test_explainer_count_all_in_soak(self):
        # When every domain has a shadow/production model, the explainer should
        # describe 0 NOT_IN_SOAK domains — not silently show stale static text.
        soak_start = (NOW - timedelta(days=10)).isoformat()
        reg = _FakeRegistry(
            [
                _FakeEntry(domain="equities", status="production", registered_at=soak_start),
                _FakeEntry(domain="crypto", status="shadow_production", registered_at=soak_start),
            ]
        )
        db = _FakeDb()
        soak = PaperSoakProgress(reg, db, domains=("equities", "crypto"), now=NOW)
        reports = soak.report_all()

        not_in_soak = [r for r in reports if r.gate_verdict == "NOT_IN_SOAK"]
        assert len(not_in_soak) == 0  # all-in-soak → empty explainer list

    def test_explainer_count_none_in_soak(self):
        # When no domain has a registered model, all should be NOT_IN_SOAK.
        reg = _FakeRegistry([])
        db = _FakeDb()
        domains = ("equities", "crypto", "nfl")
        soak = PaperSoakProgress(reg, db, domains=domains, now=NOW)
        reports = soak.report_all()

        not_in_soak = [r for r in reports if r.gate_verdict == "NOT_IN_SOAK"]
        assert len(not_in_soak) == len(domains)

        # Explainer list == table list (both derived from same source).
        explainer_domains = sorted(r.domain for r in reports if r.gate_verdict == "NOT_IN_SOAK")
        table_not_in_soak_domains = sorted(r.domain for r in reports if r.status == "not_in_soak")
        assert explainer_domains == table_not_in_soak_domains


class TestEventsEmptyState:
    """paper-soak-2: not_in_soak domains have no settlement ledger by design.

    The Python layer must expose ``settlement_events=0`` and ``status='not_in_soak'``
    for these domains so the JS ``eventsCell()`` helper can render the
    "no ledger data" muted pattern instead of a misleading bare 0/100.
    """

    def test_not_in_soak_has_zero_events_and_no_soak_status(self):
        reg = _FakeRegistry([])
        db = _FakeDb()
        # Give the db a settlement row for this domain — it should NOT be read
        # because settlement is only queried when the domain is in soak.
        db.settlement_counts["nfl"] = 42
        soak = PaperSoakProgress(reg, db, domains=("nfl",), now=NOW)
        report = soak.report_one("nfl")

        assert report.status == "not_in_soak"
        assert report.gate_verdict == "NOT_IN_SOAK"
        # settlement_events is 0 (not queried) — the JS reads status to decide
        # whether to show the empty-state cell or the progress bar.
        assert report.settlement_events == 0

    def test_in_soak_domain_shows_real_event_count(self):
        # Contrast: a domain in soak with real events should expose the count
        # so the JS renders a progress bar (not the empty-state cell).
        soak_start = (NOW - timedelta(days=10)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="equities", status="production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["equities"] = 53
        soak = PaperSoakProgress(reg, db, domains=("equities",), now=NOW)
        report = soak.report_one("equities")

        assert report.status == "in_progress"
        assert report.settlement_events == 53


class TestToDict:
    def test_to_dict_includes_all_public_fields(self):
        report = PaperSoakReport(
            domain="x",
            status="not_in_soak",
            soak_start=None,
            days_elapsed=None,
            days_target=SOAK_DAYS_TARGET,
            settlement_events=0,
            events_target=SOAK_EVENTS_TARGET,
            reconciliation_status="unknown",
            approval_status="not_required",
            gate_verdict="NOT_IN_SOAK",
            blockers=["x"],
        )
        d = PaperSoakProgress.to_dict(report)
        assert d["domain"] == "x"
        assert d["gate_verdict"] == "NOT_IN_SOAK"
        assert d["blockers"] == ["x"]
        # Locks the schema — the dashboard pane reads these keys verbatim.
        for key in (
            "domain",
            "status",
            "soak_start",
            "days_elapsed",
            "days_target",
            "settlement_events",
            "events_target",
            "reconciliation_status",
            "approval_status",
            "gate_verdict",
            "blockers",
        ):
            assert key in d
