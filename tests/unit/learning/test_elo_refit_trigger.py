"""Tests for EloRefitTrigger — sport-specific Elo accuracy thresholds."""

from __future__ import annotations

from datetime import UTC, datetime

from sibyl.learning.elo_refit_trigger import EloRefitTrigger
from sibyl.learning.refit_trigger import RefitTrigger
from sibyl.learning.settlement_bus import SettlementEvent


def _event(
    domain: str = "nfl",
    predicted_prob: float = 0.65,
    outcome: bool = True,
) -> SettlementEvent:
    return SettlementEvent(
        contract_id="TEST-01",
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=100,
        side="YES",
        domain=domain,
        settled_at=datetime.now(UTC),
    )


class TestSportThresholds:
    def test_nfl_threshold_is_055(self):
        trigger = EloRefitTrigger(domain="nfl")
        assert trigger._accuracy_threshold == 0.55

    def test_nhl_threshold_is_053(self):
        trigger = EloRefitTrigger(domain="nhl")
        assert trigger._accuracy_threshold == 0.53

    def test_mlb_threshold_is_052(self):
        trigger = EloRefitTrigger(domain="mlb")
        assert trigger._accuracy_threshold == 0.52

    def test_unknown_domain_defaults_to_052(self):
        trigger = EloRefitTrigger(domain="politics")
        assert trigger._accuracy_threshold == 0.52

    def test_custom_threshold_overrides_default(self):
        trigger = EloRefitTrigger(domain="nfl", accuracy_threshold=0.60)
        assert trigger._accuracy_threshold == 0.60

    def test_model_name_includes_domain(self):
        trigger = EloRefitTrigger(domain="nhl")
        assert trigger.model_name == "nhl_elo"


class TestDomainFiltering:
    def test_ignores_other_domains(self):
        trigger = EloRefitTrigger(domain="nfl")
        trigger.on_settlement(_event(domain="crypto"))
        assert trigger._n_observations == 0

    def test_processes_matching_domain(self):
        trigger = EloRefitTrigger(domain="nfl")
        trigger.on_settlement(_event(domain="nfl"))
        assert trigger._n_observations == 1


class TestRefitDetection:
    def test_triggers_on_poor_nfl_accuracy(self):
        trigger = EloRefitTrigger(
            domain="nfl",
            min_observations=10,
            prior_strength=1.0,
        )
        # 20% accuracy — well below 55% threshold
        for _ in range(2):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        for _ in range(18):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=False))
        assert trigger.should_refit()

    def test_no_trigger_on_good_nfl_accuracy(self):
        trigger = EloRefitTrigger(
            domain="nfl",
            min_observations=10,
            prior_strength=1.0,
        )
        for _ in range(18):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=True))
        for _ in range(2):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=False))
        assert not trigger.should_refit()

    def test_implements_refit_trigger_protocol(self):
        trigger = EloRefitTrigger(domain="nfl")
        assert isinstance(trigger, RefitTrigger)


class TestResetAfterRefit:
    def test_reset_clears_state(self):
        trigger = EloRefitTrigger(
            domain="nfl",
            min_observations=5,
            prior_strength=2.0,
        )
        for _ in range(10):
            trigger.on_settlement(_event(predicted_prob=0.7, outcome=False))
        assert trigger.should_refit()
        trigger.reset()
        assert not trigger.should_refit()
        assert trigger._n_observations == 0
        assert trigger.posterior_mean == 0.5
