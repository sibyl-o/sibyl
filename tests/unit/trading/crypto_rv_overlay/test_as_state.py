from __future__ import annotations

from sibyl.trading.crypto_rv_overlay.as_state import AsStateTracker, CooldownTracker, JumpZTracker


class TestJumpZTracker:
    def test_z_zero_during_warmup(self):
        t = JumpZTracker(window=60)
        for r in (0.001, 0.002, 0.0015, 0.0018):
            assert t.update(r) == 0.0

    def test_large_jump_after_warmup_gives_high_z(self):
        t = JumpZTracker(window=60)
        for _ in range(10):
            t.update(0.001)  # quiet history
        z = t.update(0.05)  # a big jump relative to quiet history
        assert z > 3.0

    def test_typical_return_gives_low_z(self):
        t = JumpZTracker(window=60)
        for _ in range(10):
            t.update(0.001)
        z = t.update(0.0011)
        assert abs(z) < 1.0


class TestAsStateTracker:
    def test_halts_on_big_jump(self):
        t = AsStateTracker()
        for _ in range(10):
            t.observe(0.001, now_monotonic=0.0)
        halted = t.observe(0.10, now_monotonic=1.0)
        assert halted is True
        assert t.halted is True

    def test_stays_halted_until_60s_below_resume_threshold(self):
        t = AsStateTracker()
        for _ in range(10):
            t.observe(0.001, now_monotonic=0.0)
        t.observe(0.10, now_monotonic=1.0)
        assert t.halted is True
        # quiet again, but only 30s elapsed -- still halted
        t.observe(0.0005, now_monotonic=31.0)
        assert t.halted is True
        # 60+s of quiet since it first went quiet at t=31 -> resumes at t>=91
        t.observe(0.0005, now_monotonic=92.0)
        assert t.halted is False

    def test_resume_timer_resets_if_z_spikes_again(self):
        t = AsStateTracker()
        for _ in range(10):
            t.observe(0.001, now_monotonic=0.0)
        t.observe(0.10, now_monotonic=1.0)
        t.observe(0.0005, now_monotonic=31.0)  # starts the resume clock
        t.observe(0.08, now_monotonic=50.0)  # another jump resets it
        assert t.halted is True
        t.observe(0.0005, now_monotonic=60.0)
        assert t.halted is True  # only 10s since the reset


class TestCooldownTracker:
    def test_no_cooldown_below_threshold(self):
        c = CooldownTracker()
        c.record_settlement(edge_agreed=False, now_monotonic=0.0)
        c.record_settlement(edge_agreed=False, now_monotonic=1.0)
        assert c.in_cooldown(now_monotonic=2.0) is False

    def test_cooldown_triggers_at_3_consecutive_adverse(self):
        c = CooldownTracker()
        for i in range(3):
            c.record_settlement(edge_agreed=False, now_monotonic=float(i))
        assert c.in_cooldown(now_monotonic=3.0) is True

    def test_agreed_settlement_resets_the_streak(self):
        c = CooldownTracker()
        c.record_settlement(edge_agreed=False, now_monotonic=0.0)
        c.record_settlement(edge_agreed=False, now_monotonic=1.0)
        c.record_settlement(edge_agreed=True, now_monotonic=2.0)  # resets
        c.record_settlement(edge_agreed=False, now_monotonic=3.0)
        assert c.in_cooldown(now_monotonic=4.0) is False

    def test_cooldown_expires_after_1_hour(self):
        c = CooldownTracker()
        for i in range(3):
            c.record_settlement(edge_agreed=False, now_monotonic=float(i))
        assert c.in_cooldown(now_monotonic=3.0 + 3600.0) is False
        assert c.in_cooldown(now_monotonic=3.0 + 3599.0) is True
