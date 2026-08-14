"""Tests for the dx-paper degenerate-output detector."""

from __future__ import annotations

from sibyl.monitoring.dx_paper_health import (
    DxPaperSnapshot,
    assess_dx_paper,
    snapshot_from_checkpoint,
)


class TestSnapshot:
    def test_extracts_counters(self):
        snap = snapshot_from_checkpoint(
            {"cycle_count": 14, "total_orders": 0, "total_equity_cents": 9858443, "positions": []}
        )
        assert snap == DxPaperSnapshot(cycle_count=14, total_orders=0, equity_cents=9858443)

    def test_missing_keys_default_to_zero(self):
        snap = snapshot_from_checkpoint({})
        assert snap == DxPaperSnapshot(0, 0, None)

    def test_reads_kill_latch(self):
        """An administratively kill-latched engine is machine-readable in the
        checkpoint's kill_switch_state — the health check must see it so a
        latched engine isn't misdiagnosed as degenerate output (#1724)."""
        snap = snapshot_from_checkpoint(
            {
                "cycle_count": 1192,
                "total_orders": 0,
                "kill_switch_state": {
                    "killed": True,
                    "reason": "pre-flight: 2 unaccounted startup positions",
                },
            }
        )
        assert snap.killed is True
        assert snap.kill_reason == "pre-flight: 2 unaccounted startup positions"

    def test_kill_latch_absent_or_malformed_defaults_false(self):
        assert snapshot_from_checkpoint({}).killed is False
        assert snapshot_from_checkpoint({}).kill_reason is None
        assert snapshot_from_checkpoint({"kill_switch_state": "nope"}).killed is False
        assert snapshot_from_checkpoint({"kill_switch_state": {"killed": 0}}).killed is False


def _snap(cycle, orders):
    return DxPaperSnapshot(cycle_count=cycle, total_orders=orders, equity_cents=None)


class TestAssess:
    def test_bootstrap_never_alarms(self):
        h = assess_dx_paper(_snap(14, 0), prior_cycle=None, prior_orders=None, prior_idle=0)
        assert h.bootstrap is True
        assert h.degenerate is False

    def test_cycles_and_orders_advancing_is_ok(self):
        h = assess_dx_paper(_snap(20, 3), prior_cycle=14, prior_orders=0, prior_idle=0)
        assert h.degenerate is False
        assert h.consecutive_idle == 0
        assert h.orders_advanced == 3

    def test_one_idle_check_not_yet_degenerate(self):
        # +6 cycles, 0 new orders, first idle check → below window=2.
        h = assess_dx_paper(_snap(20, 0), prior_cycle=14, prior_orders=0, prior_idle=0, window=2)
        assert h.degenerate is False
        assert h.consecutive_idle == 1

    def test_idle_for_window_is_degenerate(self):
        # Second consecutive cycles-but-no-orders check → degenerate.
        h = assess_dx_paper(_snap(26, 0), prior_cycle=20, prior_orders=0, prior_idle=1, window=2)
        assert h.degenerate is True
        assert h.consecutive_idle == 2
        assert "DEGENERATE" in h.reason

    def test_new_order_resets_the_idle_streak(self):
        h = assess_dx_paper(_snap(26, 1), prior_cycle=20, prior_orders=0, prior_idle=1, window=2)
        assert h.degenerate is False
        assert h.consecutive_idle == 0

    def test_no_cycle_advance_is_not_idle_degenerate(self):
        # Engine stuck (cycles flat) is the CLI's freshness concern, not "idle output".
        h = assess_dx_paper(_snap(14, 0), prior_cycle=14, prior_orders=0, prior_idle=1, window=2)
        assert h.degenerate is False
        assert h.consecutive_idle == 0


class TestDxPaperPageCooldown:
    """dx-paper health runs HOURLY and a dead engine is a STICKY fault, so a
    critical (dedup-bypassing) alert every tick would page ~24x/day for one
    condition (panel review, 2026-07-30). Page on the transition, then at most
    once per re-alert window; clear on recovery so the next fault is loud."""

    @staticmethod
    def _state(tmp_path, **fields):
        import json

        p = tmp_path / "dx_health.json"
        p.write_text(json.dumps(fields))
        return p

    def test_first_detection_pages(self, tmp_path):
        from sibyl.cli import _dx_paper_should_page

        # No stamp (fresh, or cleared by a healthy tick) -> transition -> page.
        assert _dx_paper_should_page(self._state(tmp_path)) is True

    def test_missing_state_file_pages(self, tmp_path):
        from sibyl.cli import _dx_paper_should_page

        assert _dx_paper_should_page(tmp_path / "nope.json") is True

    def test_repeat_inside_window_is_suppressed(self, tmp_path):
        from datetime import UTC, datetime

        from sibyl.cli import _dx_paper_should_page

        recent = datetime.now(UTC).isoformat()
        assert _dx_paper_should_page(self._state(tmp_path, last_paged_at=recent)) is False

    def test_repeat_after_window_pages_again(self, tmp_path):
        from datetime import UTC, datetime, timedelta

        from sibyl.cli import _DX_PAPER_REALERT_SECONDS, _dx_paper_should_page

        old = (datetime.now(UTC) - timedelta(seconds=_DX_PAPER_REALERT_SECONDS + 60)).isoformat()
        assert _dx_paper_should_page(self._state(tmp_path, last_paged_at=old)) is True

    def test_corrupt_state_fails_open_and_pages(self, tmp_path):
        """A cooldown that suppresses because its OWN bookkeeping broke is
        worse than a duplicate page."""
        from sibyl.cli import _dx_paper_should_page

        p = tmp_path / "corrupt.json"
        p.write_text("{not json")
        assert _dx_paper_should_page(p) is True

    def test_stamp_roundtrip_and_recovery_clear(self, tmp_path):
        import json

        from sibyl.cli import _dx_paper_should_page, _dx_paper_stamp

        p = self._state(tmp_path, cycle_count=7)
        _dx_paper_stamp(p, paged=True)
        assert "last_paged_at" in json.loads(p.read_text())
        assert json.loads(p.read_text())["cycle_count"] == 7  # merges, not clobbers
        assert _dx_paper_should_page(p) is False

        _dx_paper_stamp(p, paged=False)  # recovered
        assert "last_paged_at" not in json.loads(p.read_text())
        assert _dx_paper_should_page(p) is True  # next fault is a fresh transition


class TestDxPaperHealthCommand:
    """End-to-end runs of the `sibyl monitor dx-paper-health` command body.

    The helper-level cooldown tests above passed for 3 weeks while prod paged
    hourly (#1724): the COMMAND's baseline rewrite dropped last_paged_at before
    _dx_paper_should_page read it, so only an end-to-end run catches the class.
    """

    @staticmethod
    def _write_json(path, payload):
        import json

        path.write_text(json.dumps(payload))

    def _run(self, tmp_path, checkpoint_payload, window=2):
        from sibyl.cli import dx_paper_health

        cp = tmp_path / "checkpoint.json"
        self._write_json(cp, checkpoint_payload)
        dx_paper_health(
            checkpoint=str(cp),
            seen_path=str(tmp_path / "seen.json"),
            window=window,
            max_age_min=15.0,
            alert=True,
        )

    def test_second_unhealthy_run_within_cooldown_does_not_page(self, tmp_path, monkeypatch):
        """The 6h re-page cooldown must survive the baseline sidecar rewrite —
        the #1724 bug was 164 pages in 181h against a designed max of ~31."""
        import sibyl.cli as cli_mod

        pages = []
        monkeypatch.setattr(cli_mod, "_post_dx_paper_alert", lambda *a, **k: pages.append((a, k)))
        # Seed a prior baseline one idle check deep, so the next run trips the
        # window=2 degenerate alarm.
        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 10, "total_orders": 0, "consecutive_idle": 1},
        )

        self._run(tmp_path, {"cycle_count": 20, "total_orders": 0})
        assert len(pages) == 1  # transition to unhealthy pages

        self._run(tmp_path, {"cycle_count": 30, "total_orders": 0})
        assert len(pages) == 1  # still latched-unhealthy inside 6h -> suppressed

    def test_kill_latched_engine_emits_warning_not_critical_degenerate(self, tmp_path, monkeypatch):
        """A kill-latched engine (checkpoint kill_switch_state.killed=true) is an
        operator-chosen posture, not degenerate output — page it as a distinct
        warning signature so the incident pipeline stops crying critical (#1724).
        Clearing the latch must restore the critical degenerate alert unchanged."""
        from sibyl.monitoring import webhooks as wh_mod

        sent = []

        class _Recorder:
            def notify_sync(self, event_type, msg, details=None, severity=None, **kw):
                sent.append({"msg": msg, "severity": severity})

        monkeypatch.setattr(
            wh_mod.WebhookNotifier, "from_env", classmethod(lambda cls: _Recorder())
        )

        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 10, "total_orders": 0, "consecutive_idle": 1},
        )
        self._run(
            tmp_path,
            {
                "cycle_count": 20,
                "total_orders": 0,
                "kill_switch_state": {"killed": True, "reason": "pre-flight: 2 unaccounted"},
            },
        )
        assert len(sent) == 1
        assert sent[0]["severity"] == "warning"
        assert "kill-latched" in sent[0]["msg"]
        assert "degenerate" not in sent[0]["msg"]

    def test_unlatched_degenerate_still_pages_critical(self, tmp_path, monkeypatch):
        sent = self._record_webhooks(monkeypatch)
        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 10, "total_orders": 0, "consecutive_idle": 1},
        )
        self._run(tmp_path, {"cycle_count": 20, "total_orders": 0})
        assert len(sent) == 1
        assert sent[0]["severity"] == "critical"
        assert "degenerate" in sent[0]["msg"]

    @staticmethod
    def _record_webhooks(monkeypatch):
        from sibyl.monitoring import webhooks as wh_mod

        sent = []

        class _Recorder:
            def notify_sync(self, event_type, msg, details=None, severity=None, **kw):
                sent.append({"msg": msg, "severity": severity, "details": details})

        monkeypatch.setattr(
            wh_mod.WebhookNotifier, "from_env", classmethod(lambda cls: _Recorder())
        )
        return sent

    def test_latch_clear_escalation_bypasses_the_warning_cooldown(self, tmp_path, monkeypatch):
        """Panel of #1802 (confirmed): the cooldown was severity-blind, so the
        warning paged while latched would suppress the first CRITICAL degenerate
        page for up to 6h after arms-up — exactly the transition that must page
        immediately. Escalation (critical after non-critical) bypasses the
        cooldown; de-escalation still waits."""
        sent = self._record_webhooks(monkeypatch)
        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 10, "total_orders": 0, "consecutive_idle": 1},
        )
        latched = {
            "cycle_count": 20,
            "total_orders": 0,
            "kill_switch_state": {"killed": True, "reason": "pre-flight"},
        }
        self._run(tmp_path, latched)
        assert [s["severity"] for s in sent] == ["warning"]

        # Latch cleared, engine still selling nothing: critical must page NOW,
        # not after the warning's 6h stamp expires.
        self._run(tmp_path, {"cycle_count": 30, "total_orders": 0})
        assert [s["severity"] for s in sent] == ["warning", "critical"]
        assert "degenerate" in sent[1]["msg"]

    def test_stale_checkpoint_wins_over_kill_latch(self, tmp_path, monkeypatch):
        """A latched engine that stops cycling is a REAL fault — the latch must
        not downgrade the STALE alert (branch-order invariant, 4 panel legs)."""
        import os
        import time

        sent = self._record_webhooks(monkeypatch)
        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 10, "total_orders": 0, "consecutive_idle": 1},
        )
        cp = tmp_path / "checkpoint.json"
        self._write_json(
            cp,
            {
                "cycle_count": 10,
                "total_orders": 0,
                "kill_switch_state": {"killed": True, "reason": "pre-flight"},
            },
        )
        old = time.time() - 30 * 60  # 30min > the 15min max_age
        os.utime(cp, (old, old))

        from sibyl.cli import dx_paper_health

        dx_paper_health(
            checkpoint=str(cp),
            seen_path=str(tmp_path / "seen.json"),
            window=2,
            max_age_min=15.0,
            alert=True,
        )
        assert len(sent) == 1
        assert sent[0]["severity"] == "critical"
        assert "STALE" in sent[0]["msg"]

    def test_recovery_resets_cooldown_end_to_end(self, tmp_path, monkeypatch):
        """Page → healthy run clears the stamp → the NEXT fault's page is a
        fresh transition, not cooldown-suppressed (the carry and the recovery
        clear must compose)."""
        sent = self._record_webhooks(monkeypatch)
        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 10, "total_orders": 0, "consecutive_idle": 1},
        )
        self._run(tmp_path, {"cycle_count": 20, "total_orders": 0})  # page 1
        self._run(tmp_path, {"cycle_count": 30, "total_orders": 5})  # healthy: clears
        self._run(tmp_path, {"cycle_count": 40, "total_orders": 5})  # idle 1/2
        self._run(tmp_path, {"cycle_count": 50, "total_orders": 5})  # idle 2/2 -> page 2
        assert [s["severity"] for s in sent] == ["critical", "critical"]

    def test_kill_reason_lands_in_structured_details(self, tmp_path, monkeypatch):
        sent = self._record_webhooks(monkeypatch)
        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 10, "total_orders": 0, "consecutive_idle": 1},
        )
        self._run(
            tmp_path,
            {
                "cycle_count": 20,
                "total_orders": 0,
                "kill_switch_state": {"killed": True, "reason": "pre-flight: 2 unaccounted"},
            },
        )
        assert sent[0]["details"]["kill_reason"] == "pre-flight: 2 unaccounted"
