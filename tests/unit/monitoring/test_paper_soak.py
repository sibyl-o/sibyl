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
    """Minimal SibylDatabase stub: maps (sql_substr, params) → rows."""

    def __init__(self) -> None:
        self.settlement_counts: dict[str, int] = {}
        self.approvals: dict[str, str] = {}  # domain → 'resolved' | 'pending'

    def query(self, sql: str, params: tuple) -> list[tuple]:
        if "FROM sibyl_events" in sql and "channel = 'settlement'" in sql:
            domain = params[0]
            return [(self.settlement_counts.get(domain, 0),)]
        if "FROM chat_actions" in sql and "PROMOTION_APPROVAL" in sql:
            domain = params[0]
            val = self.approvals.get(domain)
            return [{"status": val}] if val is not None else []
        return []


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

    def test_ready_when_all_gates_pass(self):
        soak_start = (NOW - timedelta(days=SOAK_DAYS_TARGET + 1)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="nhl", status="shadow_production", registered_at=soak_start)]
        )
        db = _FakeDb()
        db.settlement_counts["nhl"] = SOAK_EVENTS_TARGET + 5
        db.approvals["nhl"] = "resolved"
        soak = PaperSoakProgress(reg, db, domains=("nhl",), now=NOW)
        report = soak.report_one("nhl")
        # reconciliation is still "unknown" in the v1 schema — that's
        # explicitly NOT a blocker since the field defaults to unknown
        # until a reconciler publishes a verdict event.
        assert report.gate_verdict == "READY"
        assert report.status == "ready"
        assert report.blockers == []

    def test_live_short_circuits_other_blockers(self):
        # If a model is already at status=production, gate_verdict is LIVE
        # regardless of clock/events — the gate's already been passed.
        soak_start = (NOW - timedelta(days=2)).isoformat()
        reg = _FakeRegistry(
            [_FakeEntry(domain="equities", status="production", registered_at=soak_start)]
        )
        db = _FakeDb()
        soak = PaperSoakProgress(reg, db, domains=("equities",), now=NOW)
        report = soak.report_one("equities")
        assert report.gate_verdict == "LIVE"
        assert report.status == "live"
        assert report.blockers == []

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

    def test_report_all_returns_one_per_domain(self):
        reg = _FakeRegistry([])
        db = _FakeDb()
        domains = ("crypto", "nfl", "weather")
        soak = PaperSoakProgress(reg, db, domains=domains, now=NOW)
        reports = soak.report_all()
        assert len(reports) == 3
        assert [r.domain for r in reports] == list(domains)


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
