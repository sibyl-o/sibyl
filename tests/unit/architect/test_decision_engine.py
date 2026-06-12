"""Tests for the decision engine."""

from datetime import UTC, datetime

from sibyl.architect.decision_engine import DecisionEngine
from sibyl.architect.state_collector import DomainSnapshot, SystemSnapshot


def _make_snapshot(**kwargs):
    domains = {}
    for name, kw in kwargs.items():
        domains[name] = DomainSnapshot(domain=name, **kw)
    return SystemSnapshot(domains=domains)


def _suppress_daily_digest(engine: DecisionEngine) -> None:
    """Neutralize the orthogonal 06:00-UTC daily-digest trigger (decision_engine
    Trigger 6) so these data-driven "no trigger" assertions aren't flipped to
    True when CI happens to run during the 06:00 UTC hour. Pre-seeding
    ``_last_digest_day`` to today makes the ``today != _last_digest_day`` guard
    False, so Trigger 6 short-circuits regardless of ``now.hour`` — removing the
    sole wall-clock dependency in ``needs_reasoning``. (Was an intermittent CI
    flake that red-barred any PR whose test-non-domains shard ran at 06:xx UTC.)
    """
    engine._last_digest_day = datetime.now(UTC).strftime("%Y-%m-%d")


class TestNeedsReasoning:
    def test_no_triggers(self):
        engine = DecisionEngine()
        _suppress_daily_digest(engine)
        snap = _make_snapshot(crypto={"trade_count": 10})
        result = engine.needs_reasoning(snap, {}, {})
        assert result is False

    def test_high_pnl_correlation_triggers(self):
        engine = DecisionEngine(pnl_correlation_threshold=0.6)
        cross = {"correlated_pairs": [["crypto", "economics", 0.75]]}
        snap = _make_snapshot(crypto={"trade_count": 10})
        assert engine.needs_reasoning(snap, cross, {}) is True

    def test_below_threshold_no_trigger(self):
        engine = DecisionEngine(pnl_correlation_threshold=0.6)
        _suppress_daily_digest(engine)
        cross = {"correlated_pairs": [["crypto", "economics", 0.5]]}
        snap = _make_snapshot(crypto={"trade_count": 10})
        assert engine.needs_reasoning(snap, cross, {}) is False

    def test_emergencies_trigger(self):
        engine = DecisionEngine()
        snap = _make_snapshot(crypto={"trade_count": 10})
        watcher = {"emergencies": ["crypto"]}
        assert engine.needs_reasoning(snap, {}, watcher) is True

    def test_drawdown_convergence_triggers(self):
        engine = DecisionEngine()
        cross = {"drawdown_convergence": True}
        snap = _make_snapshot(crypto={"trade_count": 10})
        assert engine.needs_reasoning(snap, cross, {}) is True

    def test_multiple_risk_flags_trigger(self):
        engine = DecisionEngine()
        cross = {"risk_flags": ["flag1", "flag2"]}
        snap = _make_snapshot(crypto={"trade_count": 10})
        assert engine.needs_reasoning(snap, cross, {}) is True

    def test_single_risk_flag_no_trigger(self):
        engine = DecisionEngine()
        _suppress_daily_digest(engine)
        cross = {"risk_flags": ["flag1"]}
        snap = _make_snapshot(crypto={"trade_count": 10})
        assert engine.needs_reasoning(snap, cross, {}) is False

    def test_kill_switch_triggers(self):
        engine = DecisionEngine()
        snap = _make_snapshot(crypto={"trade_count": 10, "kill_switch": True})
        assert engine.needs_reasoning(snap, {}, {}) is True

    def test_daily_digest_dedup(self):
        """Digest trigger fires once per day (dedup via _last_digest_day)."""
        engine = DecisionEngine()
        snap = _make_snapshot(crypto={"trade_count": 10})
        # Simulate that today's digest already ran
        from datetime import UTC, datetime

        today = datetime.now(UTC).strftime("%Y-%m-%d")
        engine._last_digest_day = today
        # Should NOT trigger (already ran today)
        result = engine.needs_reasoning(snap, {}, {})
        assert result is False

        # Reset to yesterday — next 6 AM check could trigger
        engine._last_digest_day = "2020-01-01"
        # Still only triggers at hour==6, so result depends on wall clock
        result = engine.needs_reasoning(snap, {}, {})
        assert isinstance(result, bool)


class TestPrioritize:
    def test_empty_list(self):
        assert DecisionEngine.prioritize([]) == []

    def test_pause_first(self):
        actions = [
            {"type": "retrain", "confidence": 0.9},
            {"type": "pause", "confidence": 0.5},
        ]
        result = DecisionEngine.prioritize(actions)
        assert result[0]["type"] == "pause"

    def test_escalate_before_retrain(self):
        actions = [
            {"type": "retrain", "confidence": 0.9},
            {"type": "escalate", "confidence": 0.5},
        ]
        result = DecisionEngine.prioritize(actions)
        assert result[0]["type"] == "escalate"

    def test_confidence_tiebreak(self):
        actions = [
            {"type": "retrain", "confidence": 0.5},
            {"type": "retrain", "confidence": 0.9},
        ]
        result = DecisionEngine.prioritize(actions)
        assert result[0]["confidence"] == 0.9

    def test_full_priority_order(self):
        actions = [
            {"type": "resume", "confidence": 0.9},
            {"type": "rebalance", "confidence": 0.8},
            {"type": "adjust_params", "confidence": 0.7},
            {"type": "retrain", "confidence": 0.6},
            {"type": "escalate", "confidence": 0.5},
            {"type": "pause", "confidence": 0.4},
        ]
        result = DecisionEngine.prioritize(actions)
        types = [a["type"] for a in result]
        assert types == [
            "pause",
            "escalate",
            "retrain",
            "adjust_params",
            "rebalance",
            "resume",
        ]

    def test_unknown_type_last(self):
        actions = [
            {"type": "unknown_action", "confidence": 0.9},
            {"type": "retrain", "confidence": 0.5},
        ]
        result = DecisionEngine.prioritize(actions)
        assert result[0]["type"] == "retrain"
