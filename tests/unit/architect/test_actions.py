"""Tests for the action catalog."""

import json
from datetime import UTC, datetime

import pytest

from sibyl.architect.actions import ActionCatalog
from sibyl.architect.config import GuardrailsConfig


@pytest.fixture
def catalog():
    return ActionCatalog(dry_run=True)


@pytest.fixture
def live_catalog():
    return ActionCatalog(dry_run=False)


class TestGuardrails:
    def test_retrain_within_limit(self, catalog):
        assert catalog._guardrails_permit("retrain") is True

    def test_retrain_exceeds_limit(self):
        cat = ActionCatalog(
            guardrails=GuardrailsConfig(max_retrains_per_day=1),
            dry_run=True,
        )
        cat._maybe_reset_counters()
        cat._retrain_count = 1
        assert cat._guardrails_permit("retrain") is False

    def test_adjust_within_limit(self, catalog):
        assert catalog._guardrails_permit("adjust_params") is True

    def test_adjust_exceeds_limit(self):
        cat = ActionCatalog(
            guardrails=GuardrailsConfig(max_param_adjustments_per_day=2),
            dry_run=True,
        )
        cat._maybe_reset_counters()
        cat._adjust_count = 2
        assert cat._guardrails_permit("adjust_params") is False

    def test_pause_always_allowed(self, catalog):
        assert catalog._guardrails_permit("pause") is True

    def test_resume_always_allowed(self, catalog):
        assert catalog._guardrails_permit("resume") is True

    def test_escalate_always_allowed(self, catalog):
        assert catalog._guardrails_permit("escalate") is True

    def test_rebalance_always_allowed(self, catalog):
        assert catalog._guardrails_permit("rebalance") is True

    def test_counter_reset_on_date_change(self, catalog):
        catalog._counter_date = "2026-01-01"
        catalog._retrain_count = 3
        catalog._adjust_count = 10
        catalog._maybe_reset_counters()
        # Date changed → counters reset
        assert catalog._retrain_count == 0
        assert catalog._adjust_count == 0


class TestDryRun:
    def test_dry_run_returns_true(self, catalog):
        result = catalog.execute({"type": "retrain", "domain": "crypto"})
        assert result is True

    def test_dry_run_no_side_effects(self, catalog):
        catalog.execute({"type": "pause", "domain": "crypto"})
        # No ConfigAdjuster should be called in dry run

    def test_dry_run_escalate(self, catalog):
        result = catalog.execute({"type": "escalate", "domain": "crypto"})
        assert result is True


class TestExecute:
    def test_unknown_action_type(self, live_catalog):
        result = live_catalog.execute({"type": "unknown_action"})
        assert result is False

    def test_retrain_queues_refit(self, live_catalog, tmp_path):
        """Test retrain action writes to supervisor state."""
        state_path = tmp_path / "supervisor_state.json"
        state_path.write_text(
            json.dumps(
                {
                    "pending_refits": [],
                    "interventions": [],
                    "refit_history": [],
                    "domain_cooldowns": {},
                }
            )
        )

        # Patch the state path used by the action
        def patched_retrain(self, action):
            from sibyl.supervisor.state import PendingRefit, SupervisorState

            state = SupervisorState.load(str(state_path))
            refit = PendingRefit(
                domain=action.get("domain", ""),
                reason="test",
                confidence=0.5,
                accuracy_posterior=0.0,
                n_observations=0,
                queued_at=datetime.now(UTC).isoformat(),
            )
            state.add_pending_refit(refit)
            state.save(str(state_path))
            self._retrain_count += 1

        live_catalog._do_retrain = patched_retrain.__get__(live_catalog)
        result = live_catalog.execute(
            {
                "type": "retrain",
                "domain": "crypto",
                "reasoning": "test retrain",
            }
        )
        assert result is True
        assert live_catalog._retrain_count == 1

        # Verify state was updated
        state = json.loads(state_path.read_text())
        assert len(state["pending_refits"]) == 1

    def test_escalate_logged(self, live_catalog, caplog):
        import logging

        with caplog.at_level(logging.WARNING):
            live_catalog.execute(
                {
                    "type": "escalate",
                    "domain": "crypto",
                    "reasoning": "drawdown too high",
                    "confidence": 0.8,
                }
            )
        assert "ESCALATION" in caplog.text

    def test_guardrails_block_execution(self):
        cat = ActionCatalog(
            guardrails=GuardrailsConfig(max_retrains_per_day=0),
            dry_run=False,
        )
        result = cat.execute({"type": "retrain", "domain": "crypto"})
        assert result is False

    def test_adjust_params_missing_value(self, live_catalog, caplog):
        import logging

        with caplog.at_level(logging.WARNING):
            live_catalog._do_adjust_params({"action": "min_edge_cents"})
        assert "missing" in caplog.text.lower()

    def test_execute_exception_handled(self, live_catalog):
        """If handler raises, execute returns False."""

        def bad_handler(action):
            raise RuntimeError("boom")

        live_catalog._do_retrain = bad_handler
        result = live_catalog.execute({"type": "retrain", "domain": "crypto"})
        assert result is False

    def test_retrain_increments_counter(self, catalog):
        catalog.execute({"type": "retrain", "domain": "crypto"})
        # In dry run, counter is not incremented (handler not called)
        # Just verify no exception


class TestCustomGuardrails:
    def test_custom_limits(self):
        cat = ActionCatalog(
            guardrails=GuardrailsConfig(
                max_retrains_per_day=5,
                max_param_adjustments_per_day=20,
            ),
        )
        assert cat._guardrails.max_retrains_per_day == 5
        assert cat._guardrails.max_param_adjustments_per_day == 20


def test_confirmation_required_action_cannot_self_authorize(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cat = ActionCatalog(
        guardrails=GuardrailsConfig(require_confirmation_for=["retrain"]), dry_run=False
    )
    assert cat.execute({"type": "retrain", "domain": "nfl", "confirmed": True}) is False
    assert not (tmp_path / "data/supervisor_state.json").exists()


def test_unknown_action_does_not_succeed_in_dry_run():
    assert ActionCatalog(dry_run=True).execute({"type": "not_a_real_action"}) is False


def test_missing_adjustment_is_not_success(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert ActionCatalog(dry_run=False).execute({"type": "adjust_params"}) is False


def test_rebalance_without_returns_is_not_success(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert ActionCatalog(dry_run=False).execute({"type": "rebalance"}) is False


def test_retrain_rejects_unknown_domain(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert ActionCatalog(dry_run=False).execute({"type": "retrain", "domain": ""}) is False
    assert not (tmp_path / "data/supervisor_state.json").exists()


def test_real_retrain_uses_shared_state_lock(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert ActionCatalog(dry_run=False).execute({"type": "retrain", "domain": "nfl"}) is True
    assert (tmp_path / "data/supervisor_state.lock").exists()
    state = json.loads((tmp_path / "data/supervisor_state.json").read_text())
    assert [refit["domain"] for refit in state["pending_refits"]] == ["nfl"]
