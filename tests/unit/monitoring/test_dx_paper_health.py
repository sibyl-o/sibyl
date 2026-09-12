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


# The verbatim kill_switch_state from gmk's dx_paper_alpaca_checkpoint.json,
# read 2026-09-12. The book had carried this latch since 2026-08-01 while the
# Alpaca account reported 0 positions from 2026-08-03 onward (#1848).
GMK_LATCHED_CHECKPOINT = {
    "cycle_count": 562,
    "total_orders": 0,
    "total_equity_cents": 9781474,
    "positions": [],
    "kill_switch_state": {
        "killed": True,
        "reason": "pre-flight: 2 unaccounted startup positions",
        "peak_equity_cents": 9776484,
        "current_equity_cents": 9776484,
        "day_start_equity_cents": 9776484,
        "current_day": "2026-08-01@NYSE_SESSION",
        "consecutive_errors": 0,
    },
}


def _latched_snap(cycle, orders, reason="pre-flight: 2 unaccounted startup positions"):
    return DxPaperSnapshot(
        cycle_count=cycle,
        total_orders=orders,
        equity_cents=None,
        killed=True,
        kill_reason=reason,
    )


class TestLatchIsNamedNotMisdiagnosed:
    """A kill-latched engine CANNOT place an order, so "cycles but no orders" is
    the latch's definition, not a diagnosis of it.

    Measured on gmk 2026-09-12: 587 consecutive hourly checks printed
    "DEGENERATE ... dx-paper is selling nothing" for a book latched since
    2026-08-01 on a broker account that had held 0 positions since 2026-08-03.
    """

    def test_the_live_gmk_checkpoint_reports_latched(self):
        # End-to-end over the real artefact: parse the checkpoint, assess it,
        # and the verdict must lead with the latch and its recorded cause.
        snap = snapshot_from_checkpoint(GMK_LATCHED_CHECKPOINT)
        h = assess_dx_paper(snap, prior_cycle=501, prior_orders=0, prior_idle=586, window=2)
        assert h.latched is True
        assert h.reason.startswith("LATCHED")
        assert "pre-flight: 2 unaccounted startup positions" in h.reason

    def test_latched_reason_keeps_the_delta_narrative_too(self):
        # The latch says it cannot trade; the deltas say whether it is otherwise
        # alive. An operator needs both, so the latch is PREPENDED not swapped in.
        h = assess_dx_paper(
            _latched_snap(26, 0), prior_cycle=20, prior_orders=0, prior_idle=1, window=2
        )
        assert h.reason.startswith("LATCHED")
        assert "DEGENERATE" in h.reason
        assert h.degenerate is True

    def test_latched_is_reported_across_a_restart(self):
        # A restart makes the DELTAS unmeasurable, but the latch is a state read
        # off the checkpoint and stays knowable. gmk 2026-09-12 05:07 printed
        # "UNMEASURABLE: engine restarted" and said nothing about the latch.
        h = assess_dx_paper(
            _latched_snap(21, 0), prior_cycle=562, prior_orders=0, prior_idle=584, window=2
        )
        assert h.restarted is True
        assert h.latched is True
        assert h.reason.startswith("LATCHED")
        assert "UNMEASURABLE" in h.reason

    def test_latched_is_reported_on_bootstrap(self):
        # No prior baseline means no delta claim, but the latch is still certain.
        h = assess_dx_paper(_latched_snap(14, 0), prior_cycle=None, prior_orders=None, prior_idle=0)
        assert h.bootstrap is True
        assert h.latched is True
        assert h.reason.startswith("LATCHED")

    def test_latched_bootstrap_does_not_claim_no_alert(self):
        # "no alert" describes the DELTA verdict. A latched bootstrap now does
        # alert (latched is a disjunct of `unhealthy`), so the line must not
        # arrive alongside a page while asserting no page was sent.
        h = assess_dx_paper(_latched_snap(14, 0), prior_cycle=None, prior_orders=None, prior_idle=0)
        assert "no alert" not in h.reason
        assert "baseline written" in h.reason

    def test_unlatched_bootstrap_keeps_its_wording(self):
        h = assess_dx_paper(_snap(14, 0), prior_cycle=None, prior_orders=None, prior_idle=0)
        assert h.reason == "bootstrap (baseline written, no alert)"

    def test_latch_with_no_recorded_reason_still_says_latched(self):
        snap = DxPaperSnapshot(
            cycle_count=26, total_orders=0, equity_cents=None, killed=True, kill_reason=None
        )
        h = assess_dx_paper(snap, prior_cycle=20, prior_orders=0, prior_idle=1, window=2)
        assert h.latched is True
        assert "cause not recorded" in h.reason

    def test_unlatched_engine_is_untouched(self):
        # The whole existing vocabulary must survive for an unlatched book:
        # no LATCHED prefix anywhere, and the degenerate verdict is unchanged.
        h = assess_dx_paper(_snap(26, 0), prior_cycle=20, prior_orders=0, prior_idle=1, window=2)
        assert h.latched is False
        assert "LATCHED" not in h.reason
        assert h.reason.startswith("DEGENERATE")

    def test_unlatched_healthy_engine_is_untouched(self):
        h = assess_dx_paper(_snap(20, 3), prior_cycle=14, prior_orders=0, prior_idle=0)
        assert h.latched is False
        assert h.reason.startswith("ok")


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


class TestCounterReset:
    """A restart resets cycle_count/total_orders, so the cross-check delta spans
    two engine lifetimes and measures nothing. Measured on gmk 2026-08-16: cycles
    242 -> 29 (a deploy's stale-daemon sweep) reported `ok: +-213 cycles, +0
    orders` while the checkpoint held 29 cycles / 0 orders / 0 positions — the
    exact degenerate state this monitor exists to catch (#1864)."""

    def test_counter_reset_is_not_reported_healthy(self):
        h = assess_dx_paper(_snap(29, 0), prior_cycle=242, prior_orders=0, prior_idle=1, window=2)
        assert not h.reason.startswith("ok")
        assert h.restarted is True

    def test_restart_does_not_alarm_on_its_own(self):
        # A restart is normal (deploys happen); the verdict is "cannot measure",
        # not "faulty" — a restart-triggered page would be pure noise.
        h = assess_dx_paper(_snap(29, 0), prior_cycle=242, prior_orders=2, prior_idle=1, window=2)
        assert (h.restarted, h.degenerate) == (True, False)

    def test_restart_holds_the_idle_streak(self):
        # Neither reset (a bounce is not evidence the engine started producing)
        # nor incremented (an unmeasurable interval is not evidence of idleness).
        h = assess_dx_paper(_snap(29, 0), prior_cycle=242, prior_orders=0, prior_idle=1, window=2)
        assert h.consecutive_idle == 1

    def test_orders_going_backwards_is_also_a_restart(self):
        # cycle_count can overshoot its prior value between hourly checks; a
        # backwards total_orders is the same proof of a fresh lifetime.
        h = assess_dx_paper(_snap(300, 1), prior_cycle=242, prior_orders=9, prior_idle=0, window=2)
        assert h.restarted is True
        assert h.degenerate is False

    def test_degenerate_survives_a_bounce(self):
        # prior_idle=1 held through the restart above, so the first measurable
        # idle check after it trips the window=2 alarm.
        h = assess_dx_paper(_snap(35, 0), prior_cycle=29, prior_orders=0, prior_idle=1, window=2)
        assert h.degenerate is True
        assert h.restarted is False

    def test_a_backwards_delta_produces_the_RESTART_reason_not_an_ok_reason(self):
        """What actually fixed the "+-213" symptom: the restart branch.

        Renamed from test_negative_delta_never_renders_as_plus_minus, which
        claimed to pin the `:+d` formatting but could not: the restart branch
        returns before those f-strings, so a negative delta never reaches them
        and reverting `:+d` to a hardcoded "+" leaves the whole suite green
        (verified by mutation — 31/31 passed, plus a 172,800-point grid over
        the inputs showing zero observable difference).

        So this asserts the REACHABLE property instead: the observable symptom
        is gone because the verdict changed, not because the format string did.
        """
        h = assess_dx_paper(_snap(29, 0), prior_cycle=242, prior_orders=0, prior_idle=0, window=2)
        assert h.restarted is True
        assert not h.reason.startswith("ok")
        assert "counters reset" in h.reason
        assert "+-" not in h.reason

    def test_normal_idle_sequence_still_alarms_at_the_window(self):
        # The restart branch must not disable the original alarm: two ordinary
        # cycles-but-no-orders checks in a row still reach degenerate.
        streak, cycles, h = 0, 14, None
        for _ in range(2):
            h = assess_dx_paper(
                _snap(cycles + 6, 0),
                prior_cycle=cycles,
                prior_orders=0,
                prior_idle=streak,
                window=2,
            )
            cycles, streak = cycles + 6, h.consecutive_idle
        assert h.degenerate is True
        assert h.consecutive_idle == 2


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

    def test_a_restart_does_not_clear_the_page_cooldown(self, tmp_path, monkeypatch):
        """UNMEASURABLE is not RECOVERY.

        `assess_dx_paper` sets restarted=True when the counters go backwards, so
        the interval measures nothing — no evidence the engine recovered, none
        that it faulted. The CLI's `elif not unhealthy` arm read that as
        recovery and cleared the 6h stamp, so a still-degenerate engine paged
        AGAIN inside its own cooldown window. The flag was computed and nothing
        consumed it.

        Control (no restart) pages once; with a restart interposed it paged twice.
        """
        sent = self._record_webhooks(monkeypatch)
        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 240, "total_orders": 0, "consecutive_idle": 2},
        )
        self._run(tmp_path, {"cycle_count": 246, "total_orders": 0})  # degenerate -> pages
        assert [s["severity"] for s in sent] == ["critical"]

        self._run(tmp_path, {"cycle_count": 29, "total_orders": 0})  # RESTART: unmeasurable
        self._run(tmp_path, {"cycle_count": 35, "total_orders": 0})  # degenerate again

        assert len(sent) == 1, (
            f"restart cleared the cooldown — {len(sent)} pages inside the 6h window"
        )

    def test_restart_does_not_erase_progress_toward_the_alarm(self, tmp_path, monkeypatch):
        """#1864's worse half: the restart run wrote consecutive_idle=0 to the
        sidecar, so every deploy rewound the streak — on a multi-deploy day a
        genuinely degenerate engine could never accumulate `window` checks."""
        sent = self._record_webhooks(monkeypatch)
        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 240, "total_orders": 0, "consecutive_idle": 1},
        )
        self._run(tmp_path, {"cycle_count": 29, "total_orders": 0})  # restarted: no claim, no page
        assert sent == []
        self._run(tmp_path, {"cycle_count": 35, "total_orders": 0})  # first measurable idle after
        assert [s["severity"] for s in sent] == ["critical"]

    def test_latched_engine_pages_even_when_the_interval_is_unmeasurable(
        self, tmp_path, monkeypatch
    ):
        """A latch must reach `unhealthy` on its own, not only via `degenerate`.

        The failing interval is a RESTART: counters go backwards, so
        `assess_dx_paper` returns degenerate=False/restarted=True and makes no
        delta claim. Before the `health.latched` disjunct the command therefore
        went silent about a book that provably could not trade — which is how a
        restart-heavy deploy day hides a latch. gmk printed exactly this on
        2026-09-12 05:07 (cycles 562 -> 21) (#1848).
        """
        import sibyl.cli as cli_mod

        pages = []
        monkeypatch.setattr(cli_mod, "_post_dx_paper_alert", lambda *a, **k: pages.append((a, k)))
        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 562, "total_orders": 0, "consecutive_idle": 584},
        )
        self._run(tmp_path, GMK_LATCHED_CHECKPOINT | {"cycle_count": 21})
        assert len(pages) == 1, "a latched book must page even on an unmeasurable interval"
        assert pages[0][1]["severity"] == "warning"

    def test_unlatched_restart_still_does_not_page(self, tmp_path, monkeypatch):
        """The mirror. Adding the latch disjunct must not turn every ordinary
        deploy bounce into a page — a restart on an UNLATCHED book is still
        unmeasurable and still silent."""
        import sibyl.cli as cli_mod

        pages = []
        monkeypatch.setattr(cli_mod, "_post_dx_paper_alert", lambda *a, **k: pages.append((a, k)))
        self._write_json(
            tmp_path / "seen.json",
            {"cycle_count": 562, "total_orders": 0, "consecutive_idle": 584},
        )
        self._run(tmp_path, {"cycle_count": 21, "total_orders": 0})
        assert pages == []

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
