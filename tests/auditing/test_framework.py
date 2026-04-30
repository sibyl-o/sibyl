"""Tests for the audit framework primitives."""

from __future__ import annotations

import pytest

from sibyl.auditing.framework import (
    _REGISTRY,
    SEVERITY_RANK,
    AuditRunner,
    Check,
    Finding,
    register_check,
    registered_checks,
)


@pytest.fixture(autouse=True)
def _isolate_registry():
    """Snapshot + restore the module-level registry around each test."""
    saved = list(_REGISTRY)
    yield
    _REGISTRY.clear()
    _REGISTRY.extend(saved)


class TestFinding:
    def test_to_dict_round_trips_all_fields(self):
        f = Finding(
            surface="config/openclaw.json",
            check_id="x",
            severity="block_deploy",
            ok=False,
            summary="oops",
            expected="claude-cli/*",
            actual="anthropic/foo",
            detail={"k": "v"},
            remediation="fix it",
        )
        d = f.to_dict()
        assert d["surface"] == "config/openclaw.json"
        assert d["severity"] == "block_deploy"
        assert d["detail"] == {"k": "v"}
        assert d["ok"] is False

    def test_severity_rank_ordering(self):
        # Used by frontend sort + report ordering.
        assert SEVERITY_RANK["block_deploy"] > SEVERITY_RANK["warn"]
        assert SEVERITY_RANK["warn"] > SEVERITY_RANK["info"]


class TestCheckValidation:
    def test_surface_must_have_slash(self):
        with pytest.raises(ValueError, match="surface should be"):
            Check(surface="badformat", check_id="x", fn=lambda: None)


class TestRegisterCheck:
    def test_decorator_registers(self):
        @register_check("config/foo", "test_check_1", description="desc")
        def fn() -> Finding:
            return Finding(
                surface="config/foo",
                check_id="test_check_1",
                severity="info",
                ok=True,
                summary="ok",
            )

        names = [c.check_id for c in registered_checks()]
        assert "test_check_1" in names

    def test_surface_filter(self):
        @register_check("alpha/x", "alpha_check", description="")
        def a() -> Finding:
            return Finding(
                surface="alpha/x",
                check_id="alpha_check",
                severity="info",
                ok=True,
                summary="ok",
            )

        @register_check("beta/x", "beta_check", description="")
        def b() -> Finding:
            return Finding(
                surface="beta/x",
                check_id="beta_check",
                severity="info",
                ok=True,
                summary="ok",
            )

        alphas = registered_checks("alpha/")
        assert len(alphas) == 1
        assert alphas[0].check_id == "alpha_check"


class TestAuditRunner:
    def test_run_collects_findings(self):
        @register_check("test/run", "ok_check")
        def ok() -> Finding:
            return Finding(
                surface="test/run",
                check_id="ok_check",
                severity="info",
                ok=True,
                summary="all good",
            )

        @register_check("test/run", "bad_check")
        def bad() -> Finding:
            return Finding(
                surface="test/run",
                check_id="bad_check",
                severity="warn",
                ok=False,
                summary="something off",
            )

        runner = AuditRunner(surface_filter="test/")
        findings = runner.run()
        assert len(findings) == 2
        ids = {f.check_id for f in findings}
        assert ids == {"ok_check", "bad_check"}

    def test_exception_in_check_yields_warn_finding(self):
        @register_check("test/raises", "boom")
        def boom() -> Finding:
            raise RuntimeError("synthetic failure")

        runner = AuditRunner(surface_filter="test/")
        findings = runner.run()
        assert len(findings) == 1
        f = findings[0]
        assert f.check_id == "boom"
        assert f.severity == "warn"
        assert f.ok is False
        assert "RuntimeError" in f.summary
        assert f.detail.get("check_error") is True

    def test_check_returning_list_of_findings(self):
        @register_check("test/multi", "multi")
        def multi() -> list[Finding]:
            return [
                Finding(
                    surface="test/multi",
                    check_id="multi.a",
                    severity="info",
                    ok=True,
                    summary="a",
                ),
                Finding(
                    surface="test/multi",
                    check_id="multi.b",
                    severity="block_deploy",
                    ok=False,
                    summary="b",
                ),
            ]

        runner = AuditRunner(surface_filter="test/multi")
        findings = runner.run()
        assert len(findings) == 2

    def test_totals_counts_by_severity(self):
        @register_check("test/totals", "ok")
        def ok() -> Finding:
            return Finding(
                surface="test/totals", check_id="ok", severity="info", ok=True, summary=""
            )

        @register_check("test/totals", "bad")
        def bad() -> Finding:
            return Finding(
                surface="test/totals", check_id="bad", severity="block_deploy", ok=False, summary=""
            )

        runner = AuditRunner(surface_filter="test/totals")
        runner.run()
        totals = runner.totals()
        assert totals["ok"] == 1
        assert totals["block_deploy"] == 1

    def test_block_deploy_count(self):
        @register_check("test/bd", "x")
        def x() -> Finding:
            return Finding(
                surface="test/bd", check_id="x", severity="block_deploy", ok=False, summary=""
            )

        runner = AuditRunner(surface_filter="test/bd")
        runner.run()
        assert runner.block_deploy_count() == 1

    def test_to_report_shape(self):
        @register_check("test/report", "x")
        def x() -> Finding:
            return Finding(
                surface="test/report", check_id="x", severity="info", ok=True, summary=""
            )

        runner = AuditRunner(surface_filter="test/report")
        runner.run()
        report = runner.to_report(git_sha="abc123")
        assert report["audit_run_id"] == runner.run_id
        assert report["git_sha"] == "abc123"
        assert "findings" in report
        assert len(report["findings"]) == 1
        assert "totals" in report
