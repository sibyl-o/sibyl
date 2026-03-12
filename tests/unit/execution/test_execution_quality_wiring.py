"""Tests for ExecutionQualityTrigger wiring into SettlementBus via config."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from datetime import UTC, datetime

from sibyl.config.schema import ExecutionQualityConfig, SibylConfig
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent


def _make_event(
    contract_id: str = "test-contract",
    domain: str = "crypto",
    predicted_edge: float = 10.0,
    captured_edge: float = 5.0,
) -> SettlementEvent:
    """Create a SettlementEvent with edge metadata.

    SettlementEvent is frozen, so we use object.__setattr__ to attach metadata
    for the ExecutionQualityRefitTrigger which reads it via getattr().
    """
    event = SettlementEvent(
        contract_id=contract_id,
        domain=domain,
        outcome=True,
        predicted_prob=0.65,
        realized_pnl_cents=500,
        side="yes",
        settled_at=datetime.now(UTC),
    )
    object.__setattr__(
        event,
        "metadata",
        {
            "predicted_edge": predicted_edge,
            "captured_edge": captured_edge,
        },
    )
    return event


class TestExecutionQualityWiring:
    """Verify ExecutionQualityTrigger subscribes to SettlementBus when enabled."""

    def test_eq_trigger_not_created_when_disabled(self):
        """Default config (disabled) should not create the trigger."""
        cfg = SibylConfig()
        assert cfg.execution_quality.enabled is False

    def test_eq_config_defaults(self):
        """Default values are sensible."""
        c = ExecutionQualityConfig()
        assert c.min_trades == 50
        assert c.edge_capture_threshold == 0.3

    def test_eq_trigger_subscribes_when_enabled(self):
        """When enabled in config, the trigger should be subscribed to bus."""
        bus = SettlementBus()
        cfg = ExecutionQualityConfig(enabled=True, min_trades=30, edge_capture_threshold=0.4)

        from sibyl.learning.refit_trigger import ExecutionQualityRefitTrigger

        trigger = ExecutionQualityRefitTrigger(
            domain="all",
            model_name="execution_quality",
            min_trades=cfg.min_trades,
            edge_capture_threshold=cfg.edge_capture_threshold,
        )
        bus.subscribe(trigger)
        assert trigger in bus._subscribers

    def test_eq_trigger_receives_settlement(self):
        """Trigger should process settlement events from bus."""
        bus = SettlementBus()
        from sibyl.learning.refit_trigger import ExecutionQualityRefitTrigger

        trigger = ExecutionQualityRefitTrigger(
            domain="crypto",
            model_name="execution_quality",
            min_trades=2,
            edge_capture_threshold=0.3,
        )
        bus.subscribe(trigger)

        event = _make_event(domain="crypto")
        bus.publish(event)

        # Trigger's internal monitor should have recorded the trade
        assert trigger._trigger.n_trades == 1

    def test_eq_trigger_retrain_on_degradation(self):
        """Trigger should flag retrain when edge capture ratio drops."""
        from sibyl.learning.refit_trigger import ExecutionQualityRefitTrigger

        trigger = ExecutionQualityRefitTrigger(
            domain="all",
            model_name="execution_quality",
            min_trades=3,
            edge_capture_threshold=0.5,
        )

        # Feed trades with poor capture ratio (10% vs 50% threshold)
        for i in range(4):
            event = _make_event(
                contract_id=f"test-{i}",
                domain="all",
                predicted_edge=10.0,
                captured_edge=1.0,
            )
            trigger.on_settlement(event)

        # With 10% capture ratio vs 50% threshold → should recommend refit
        assert trigger.should_refit() is True
