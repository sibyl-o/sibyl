"""Tests for decision_support helpers.

Halt-context computation is the foundation of the dashboard rebuild —
every other decision-support endpoint hangs off the same pattern of
reading existing state and synthesizing actionable shapes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from sibyl.monitoring import decision_support
from sibyl.monitoring.decision_support import (
    FailedUnit,
    HaltContext,
    _build_halt_context,
    _parse_systemd_ts,
    list_active_halts,
    list_failed_units,
)


@pytest.fixture
def halt_dir(tmp_path, monkeypatch):
    """Return a tmp halt dir + monkeypatch the resolver to point at it.

    Also stubs the PG trip lookup to return ``{}`` so unit tests don't
    depend on whether devdb01 is running locally (or what's in it).
    Tests that exercise the PG-join path override this with their own
    monkeypatch.
    """
    d = tmp_path / "data" / "kill_switches"
    d.mkdir(parents=True)
    monkeypatch.setattr(decision_support, "_halt_dir", lambda: d)
    monkeypatch.setattr(decision_support, "_fetch_latest_trips_from_pg", lambda _domains: {})
    return d


def _write_halt(halt_dir: Path, strategy: str, reason: str, *, age_seconds: int = 0):
    halted_at = (datetime.now(UTC) - timedelta(seconds=age_seconds)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    payload = {
        "strategy": strategy,
        "halted_at": halted_at,
        "reason": reason,
        "cleared_at": None,
    }
    (halt_dir / f"{strategy}.halted").write_text(json.dumps(payload))


# ─── _build_halt_context ────────────────────────────────────────────────


class TestBuildHaltContext:
    def test_auto_reason_classifies_layer(self):
        ctx = _build_halt_context(
            strategy="paper_crypto",
            reason="daily_loss",
            halted_at="2026-04-30T10:00:00Z",
            age_s=120,
        )
        assert ctx.halt_type == "auto"
        assert ctx.layer == "KillSwitch"
        assert any("daily PnL" in step or "midnight" in step for step in ctx.recovery_checklist)

    def test_manual_reason_with_actor(self):
        ctx = _build_halt_context(
            strategy="paper_nhl",
            reason="manual: alice via cli",
            halted_at=None,
            age_s=None,
        )
        assert ctx.halt_type == "manual"
        assert ctx.halted_by == "alice"
        assert ctx.layer == "Operator"

    def test_manual_via_portal(self):
        ctx = _build_halt_context(
            strategy="paper_economics",
            reason="manual_halt_via_portal",
            halted_at=None,
            age_s=None,
        )
        assert ctx.halt_type == "manual"
        assert ctx.layer == "Operator"

    def test_unknown_reason_falls_through(self):
        ctx = _build_halt_context(
            strategy="paper_x",
            reason="weird-third-party-reason",
            halted_at=None,
            age_s=None,
        )
        assert ctx.halt_type == "unknown"
        assert ctx.layer is None
        # Default recovery hint should still be helpful
        assert any("audit trail" in step.lower() for step in ctx.recovery_checklist)

    def test_drawdown_reason_recovery_mentions_equity(self):
        ctx = _build_halt_context(
            strategy="paper_crypto",
            reason="drawdown",
            halted_at=None,
            age_s=None,
        )
        assert any("equity" in step.lower() for step in ctx.recovery_checklist)

    def test_consecutive_errors_recovery_mentions_connectivity(self):
        ctx = _build_halt_context(
            strategy="paper_kalshi",
            reason="consecutive_errors",
            halted_at=None,
            age_s=None,
        )
        assert any(
            "connectivity" in step.lower() or "auth" in step.lower()
            for step in ctx.recovery_checklist
        )

    def test_reconciliation_escalation_classifies_as_auto_killswitch(self):
        """LiveTrader emits this when N consecutive recon rounds report
        critical discrepancies (live_trader.py:1433). It's a KillSwitch
        auto-trip — without the layer mapping it shows up as 'unknown'
        on the halts panel."""
        ctx = _build_halt_context(
            strategy="paper_equities",
            reason="reconciliation_escalation",
            halted_at="2026-05-15T03:24:00Z",
            age_s=120,
            threshold=3.0,
            current_value=3.0,
        )
        assert ctx.halt_type == "auto"
        assert ctx.layer == "KillSwitch"
        # Recovery checklist mentions reconciling against the broker, not
        # the generic "audit trail" fallback
        assert any(
            "reconcil" in step.lower() or "broker" in step.lower()
            for step in ctx.recovery_checklist
        )


# ─── list_active_halts ──────────────────────────────────────────────────


class TestListActiveHalts:
    def test_empty_dir_returns_empty(self, halt_dir):
        assert list_active_halts() == []

    def test_single_halt(self, halt_dir):
        _write_halt(halt_dir, "paper_crypto", "daily_loss", age_seconds=300)
        out = list_active_halts()
        assert len(out) == 1
        assert out[0].strategy == "paper_crypto"
        assert out[0].halted is True
        assert out[0].halt_type == "auto"
        assert out[0].layer == "KillSwitch"
        # Age within tolerance
        assert out[0].age_s is not None
        assert 290 <= out[0].age_s <= 310

    def test_multiple_halts_sorted(self, halt_dir):
        _write_halt(halt_dir, "paper_economics", "manual: ops")
        _write_halt(halt_dir, "paper_crypto", "drawdown")
        _write_halt(halt_dir, "paper_nhl", "manual_halt_via_portal")
        out = list_active_halts()
        names = [c.strategy for c in out]
        # Sorted by file glob (alphabetical)
        assert names == sorted(names)
        assert len(out) == 3

    def test_cleared_halts_excluded(self, halt_dir):
        # A .halted file with cleared_at populated — defensive case
        payload = {
            "strategy": "paper_x",
            "halted_at": "2026-04-30T10:00:00Z",
            "reason": "drawdown",
            "cleared_at": "2026-04-30T11:00:00Z",
        }
        (halt_dir / "paper_x.halted").write_text(json.dumps(payload))
        assert list_active_halts() == []

    def test_corrupt_halt_file_skipped(self, halt_dir):
        (halt_dir / "paper_corrupt.halted").write_text("not json")
        _write_halt(halt_dir, "paper_ok", "drawdown")
        out = list_active_halts()
        assert len(out) == 1
        assert out[0].strategy == "paper_ok"

    def test_cleared_archive_files_ignored(self, halt_dir):
        # `.cleared.<ts>` files (the rename pattern from clear_halt) must
        # be ignored — only `.halted` files count as active.
        _write_halt(halt_dir, "paper_active", "drawdown")
        (halt_dir / "paper_old.cleared.1234567890").write_text(
            json.dumps({"strategy": "paper_old", "reason": "drawdown"})
        )
        out = list_active_halts()
        assert [c.strategy for c in out] == ["paper_active"]

    def test_paper_states_auto_halt_picked_up(self, halt_dir):
        """Auto-halts trip kill_switch.triggered but write no halt file.

        Mirrors the gmk 2026-04-30 production state where Economics /
        Crypto / NHL all showed kill_switch_active=True via /api/risk
        but data/kill_switches/ was empty.
        """
        paper_states = [
            {"label": "Economics", "kill_switch_active": True, "state_age_s": 600},
            {"label": "Crypto", "kill_switch_active": True, "state_age_s": 300},
            {"label": "Weather", "kill_switch_active": False},
        ]
        out = list_active_halts(paper_states=paper_states)
        labels = sorted(c.strategy for c in out)
        assert labels == ["Crypto", "Economics"]
        for c in out:
            assert c.halt_type == "auto"
            assert c.layer == "KillSwitch"
            assert c.reason == "auto_halt"
            assert any("audit trail" in step.lower() for step in c.recovery_checklist)

    def test_halt_file_takes_precedence_over_paper_state(self, halt_dir):
        """If a strategy has both a halt file (with reason) and an
        active paper state, the halt-file reason wins so the operator
        sees the real cause rather than the generic 'auto_halt'."""
        _write_halt(halt_dir, "Crypto", "drawdown", age_seconds=120)
        paper_states = [
            {"label": "Crypto", "kill_switch_active": True, "state_age_s": 300},
            {"label": "NHL", "kill_switch_active": True, "state_age_s": 600},
        ]
        out = list_active_halts(paper_states=paper_states)
        crypto = next(c for c in out if c.strategy == "Crypto")
        nhl = next(c for c in out if c.strategy == "NHL")
        assert crypto.reason == "drawdown"
        assert crypto.layer == "KillSwitch"
        assert nhl.reason == "auto_halt"


# ─── PG trip-row join (audit 2026-05-14 W2 fix) ─────────────────────────


class TestPgTripJoin:
    """Paper-state auto-halts enriched with sibyl_events trip payload.

    Closes the audit-2026-05-14 W2 split-brain: PR #71 wrote trips to
    sibyl_events but list_active_halts never queried them, so the panel
    showed reason=auto_halt + halted_at=null. Joining the latest trip
    per domain surfaces reason / threshold / value / trace_id.
    """

    def test_pg_trip_surfaces_real_reason(self, halt_dir, monkeypatch):
        # PG stores domains lowercase (canonical from KillSwitch._domain);
        # paper-state labels are Title-Cased — fetcher returns lowercase keys.
        monkeypatch.setattr(
            decision_support,
            "_fetch_latest_trips_from_pg",
            lambda _domains: {
                "crypto": {
                    "reason": "daily_loss",
                    "threshold": 0.10,
                    "value": 0.15,
                    "trace_id": "abc123",
                    "halted_at": "2026-05-14T17:41:00+00:00",
                }
            },
        )
        ps = [{"label": "Crypto", "kill_switch_active": True, "state_age_s": 42}]
        out = list_active_halts(paper_states=ps)
        assert len(out) == 1
        h = out[0]
        assert h.reason == "daily_loss"
        assert h.halt_type == "auto"
        assert h.layer == "KillSwitch"
        assert h.threshold == 0.10
        assert h.current_value == 0.15
        assert h.exceeded_pct == pytest.approx(50.0)  # 100*(0.15/0.10 - 1)
        assert h.detail.get("trace_id") == "abc123"
        # The reason now routes through the daily_loss-specific recovery list,
        # not the generic auto_halt fallback
        assert any("daily PnL" in step for step in h.recovery_checklist)

    def test_helper_swallows_pg_errors(self, monkeypatch):
        """The PG helper itself must fail-soft — return {} on any error —
        so the halts panel keeps working when PG is unreachable. This is
        the audit's hard requirement: no 500 on a transient hiccup.
        """
        # Force SibylDatabase.from_env to raise as if PG were down
        import sibyl.db

        def _boom(*_a, **_kw):
            raise RuntimeError("PG simulated outage")

        monkeypatch.setattr(sibyl.db.SibylDatabase, "from_env", classmethod(lambda cls: _boom()))
        result = decision_support._fetch_latest_trips_from_pg(["crypto", "nhl"])
        assert result == {}

    def test_pg_no_match_falls_back_to_auto_halt(self, halt_dir, monkeypatch):
        # PG up but no trip row for this domain (e.g. retention rolled it
        # off, or the trip predates PR #71).
        monkeypatch.setattr(decision_support, "_fetch_latest_trips_from_pg", lambda _domains: {})
        ps = [{"label": "NHL", "kill_switch_active": True, "state_age_s": 300}]
        out = list_active_halts(paper_states=ps)
        assert len(out) == 1
        h = out[0]
        assert h.reason == "auto_halt"
        assert h.threshold is None
        assert h.current_value is None
        assert h.exceeded_pct is None

    def test_pg_trip_lookup_is_case_insensitive(self, halt_dir, monkeypatch):
        """Paper-state labels are Title-Cased (`Crypto`, `Economics`,
        `NHL`, `MLB`) but PG stores lowercase domain. The lookup must
        normalize via ``.lower()`` — otherwise the join misses entirely
        and the panel reverts to ``auto_halt``.

        Regression: PR #89 shipped without case normalization. The
        2026-05-14 production deploy surfaced the same 4 latched halts
        with ``reason=auto_halt`` because of this mismatch.
        """
        monkeypatch.setattr(
            decision_support,
            "_fetch_latest_trips_from_pg",
            lambda _domains: {"crypto": {"reason": "drawdown", "threshold": 0.20, "value": 0.25}},
        )
        # Title-Cased label as produced by paper_state files
        ps = [{"label": "Crypto", "kill_switch_active": True, "state_age_s": 99}]
        out = list_active_halts(paper_states=ps)
        assert len(out) == 1
        h = out[0]
        assert h.strategy == "Crypto"  # display preserves original case
        assert h.reason == "drawdown"  # lookup succeeded despite case difference
        assert h.threshold == 0.20

    def test_fetcher_lowercases_input_domains(self, monkeypatch):
        """The fetcher itself must lowercase before querying PG, since
        sibyl_events.domain is the lowercase canonical."""
        captured: dict[str, Any] = {}

        class _FakeDB:
            @classmethod
            def from_env(cls):
                return cls()

            def fetch_all(self, _query, params):
                captured["params"] = params
                return []  # no rows — we only care what we asked PG for

        import sibyl.db

        monkeypatch.setattr(sibyl.db, "SibylDatabase", _FakeDB)
        decision_support._fetch_latest_trips_from_pg(["Crypto", "NHL", "MLB"])
        # Verify lowercase was sent to PG
        assert captured["params"] == (["crypto", "nhl", "mlb"],)

    def test_halt_file_takes_precedence_over_pg_trip(self, halt_dir, monkeypatch):
        """Manual halt file wins over PG trip — operator intent is authoritative."""
        _write_halt(halt_dir, "Crypto", "manual: alice", age_seconds=60)
        monkeypatch.setattr(
            decision_support,
            "_fetch_latest_trips_from_pg",
            lambda _domains: {"crypto": {"reason": "daily_loss", "threshold": 0.10, "value": 0.15}},
        )
        ps = [{"label": "Crypto", "kill_switch_active": True, "state_age_s": 300}]
        out = list_active_halts(paper_states=ps)
        crypto = next(c for c in out if c.strategy == "Crypto")
        assert crypto.reason == "manual: alice"
        assert crypto.halt_type == "manual"
        # Manual halt → no PG-derived fields (we don't join when source 1 wins)
        assert crypto.threshold is None

    def test_only_unseen_domains_queried(self, halt_dir, monkeypatch):
        """PG fetcher should only be asked about domains not already covered
        by halt files (perf + correctness)."""
        _write_halt(halt_dir, "Crypto", "drawdown")
        observed: list[list[str]] = []

        def _capture(domains):
            observed.append(list(domains))
            return {}

        monkeypatch.setattr(decision_support, "_fetch_latest_trips_from_pg", _capture)
        ps = [
            {"label": "Crypto", "kill_switch_active": True, "state_age_s": 300},
            {"label": "NHL", "kill_switch_active": True, "state_age_s": 600},
        ]
        list_active_halts(paper_states=ps)
        # Exactly one call; Crypto already had a halt file, so only NHL queried
        assert observed == [["NHL"]]

    def test_age_uses_pg_halted_at_when_available(self, halt_dir, monkeypatch):
        """When the PG row has a created_at timestamp, age_s should derive
        from it (real trigger time), not from paper-state mtime (an upper
        bound proxy)."""
        # halted_at one hour ago — age_s should be ~3600
        from datetime import UTC as _UTC
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        one_hr_ago = (_dt.now(_UTC) - _td(hours=1)).isoformat()
        monkeypatch.setattr(
            decision_support,
            "_fetch_latest_trips_from_pg",
            lambda _domains: {
                "mlb": {
                    "reason": "drawdown",
                    "halted_at": one_hr_ago,
                }
            },
        )
        # Paper-state mtime claims only 10s old (would be misleading)
        ps = [{"label": "MLB", "kill_switch_active": True, "state_age_s": 10}]
        out = list_active_halts(paper_states=ps)
        h = out[0]
        assert h.age_s is not None
        assert 3590 <= h.age_s <= 3610

    def test_pg_join_keys_on_domain_not_display_label(self, halt_dir, monkeypatch):
        """Regression (2026-06-05): the PG-trip join must key on the canonical
        ``domain``, NOT the display ``label``.

        The weather ensemble strategy has domain ``weather`` but label
        ``Weather (Ensemble)``; ``"Weather (Ensemble)".lower()`` != PG domain
        ``weather``, so keying the lookup on the label missed the join and the
        dashboard showed a bare ``auto_halt`` with the churning paper-state
        mtime as a bogus age. The join must use ``ps["domain"]`` and display
        ``ps["label"]``.
        """
        captured: dict[str, Any] = {}

        def _fetch(domains):
            captured["domains"] = list(domains)
            return {
                "weather": {
                    "reason": "reconciliation_escalation",
                    "threshold": 3.0,
                    "value": 3.0,
                    "halted_at": "2026-06-05T18:10:24+00:00",
                }
            }

        monkeypatch.setattr(decision_support, "_fetch_latest_trips_from_pg", _fetch)
        ps = [
            {
                "domain": "weather",
                "label": "Weather (Ensemble)",
                "kill_switch_active": True,
                "state_age_s": 56,
            }
        ]
        out = list_active_halts(paper_states=ps)
        # Queried PG by canonical domain, not the display label
        assert captured["domains"] == ["weather"]
        assert len(out) == 1
        h = out[0]
        assert h.strategy == "Weather (Ensemble)"  # display preserves the label
        assert h.reason == "reconciliation_escalation"  # join succeeded
        assert h.threshold == 3.0
        # Age derives from the real PG halted_at, not the misleading mtime "56s"
        assert h.age_s is not None and h.age_s > 56


# ─── HaltContext.to_dict ────────────────────────────────────────────────


class TestHaltContextToDict:
    def test_round_trip(self):
        ctx = HaltContext(
            strategy="x",
            halted=True,
            halt_type="auto",
            reason="drawdown",
            layer="KillSwitch",
            halted_at="2026-04-30T10:00:00Z",
            age_s=300,
            halted_by=None,
            threshold=0.05,
            current_value=0.06,
            exceeded_pct=20.0,
            recovery_checklist=["a", "b"],
            detail={"foo": "bar"},
        )
        d = ctx.to_dict()
        assert d["strategy"] == "x"
        assert d["recovery_checklist"] == ["a", "b"]
        assert d["detail"] == {"foo": "bar"}
        assert d["exceeded_pct"] == 20.0


# ─── Failed-units helper (audit R-P2-3) ──────────────────────────────────


class TestFailedUnits:
    """Boot-time check failures (PR #95) and any sibyl-* unit in the failed
    state surface via list_failed_units(). Tests use mocked subprocess to
    stay portable across Mac (no systemctl) and Linux CI runners (systemctl
    present but no sibyl-* services installed)."""

    def test_failed_unit_to_dict(self):
        u = FailedUnit(
            unit="sibyl-env-readable.service",
            scope="user",
            description="Assert env files readable",
            result="exit-code",
            exit_code=1,
            failed_at="2026-05-15T06:48:17+00:00",
            age_s=120,
        )
        d = u.to_dict()
        assert d["unit"] == "sibyl-env-readable.service"
        assert d["scope"] == "user"
        assert d["result"] == "exit-code"
        assert d["exit_code"] == 1
        assert d["age_s"] == 120

    def test_parse_systemd_ts_known_format(self):
        # systemd ExecMainExitTimestamp format
        dt = _parse_systemd_ts("Fri 2026-05-15 06:48:17 UTC")
        assert dt is not None
        assert dt.year == 2026
        assert dt.month == 5
        assert dt.day == 15
        assert dt.hour == 6
        assert dt.minute == 48

    def test_parse_systemd_ts_n_a(self):
        assert _parse_systemd_ts("n/a") is None
        assert _parse_systemd_ts("") is None
        assert _parse_systemd_ts(None) is None

    def test_parse_systemd_ts_garbage(self):
        # Doesn't crash on unexpected formats — returns None.
        assert _parse_systemd_ts("totally not a date") is None

    def test_list_failed_units_systemctl_missing(self, monkeypatch):
        # On Mac (no systemctl), FileNotFoundError is raised. Helper must
        # absorb it and return an empty list — the dashboard endpoint
        # then renders the all-clear case (panel hidden).
        import subprocess

        def fake_run(*_args, **_kwargs):
            raise FileNotFoundError("no systemctl on this host")

        monkeypatch.setattr(subprocess, "run", fake_run)
        assert list_failed_units() == []

    def test_list_failed_units_filters_to_sibyl_prefix(self, monkeypatch):
        # When systemctl reports a mix of sibyl-* and non-sibyl failed
        # units, only the sibyl-* ones make it into the result. Keeps the
        # dashboard panel focused on units we own.
        import subprocess

        list_units_stdout = (
            "sibyl-env-readable.service loaded failed failed Assert env files\n"
            "etckeeper.service loaded failed failed Etckeeper daemon\n"
            "sibyl-binary-smoketest.service loaded failed failed Smoke test\n"
        )
        show_stdout = (
            "Result=exit-code\n"
            "ExecMainStatus=1\n"
            "ExecMainExitTimestamp=Fri 2026-05-15 06:48:17 UTC\n"
        )

        def fake_run(cmd, **_kwargs):
            class _R:
                returncode = 0
                stdout = ""

            r = _R()
            if "list-units" in cmd:
                r.stdout = list_units_stdout
            elif "show" in cmd:
                r.stdout = show_stdout
            return r

        monkeypatch.setattr(subprocess, "run", fake_run)
        units = list_failed_units()
        unit_names = {u.unit for u in units}
        # Each scope (user + system) returns the same mock data → 2× each
        # sibyl-* unit; etckeeper is filtered both times.
        assert "etckeeper.service" not in unit_names
        assert "sibyl-env-readable.service" in unit_names
        assert "sibyl-binary-smoketest.service" in unit_names
        for u in units:
            assert u.result == "exit-code"
            assert u.exit_code == 1
            assert u.failed_at is not None
