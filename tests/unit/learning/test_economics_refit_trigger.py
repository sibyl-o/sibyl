"""Tests for EconomicsRefitTrigger — per-indicator Beta posteriors."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sibyl.learning.economics_refit_trigger import (
    INDICATOR_PREFIXES,
    EconomicsRefitTrigger,
)
from sibyl.learning.settlement_bus import SettlementEvent


def _event(
    contract_id: str = "KXCPI-25MAR-T3.5",
    predicted_prob: float = 0.65,
    outcome: bool = True,
) -> SettlementEvent:
    return SettlementEvent(
        contract_id=contract_id,
        predicted_prob=predicted_prob,
        outcome=outcome,
        realized_pnl_cents=100,
        side="YES",
        domain="economics",
        settled_at=datetime.now(UTC),
    )


class TestIndicatorExtraction:
    def test_cpi_prefix(self):
        trigger = EconomicsRefitTrigger()
        assert trigger._extract_indicator("KXCPI-25MAR-T3.5") == "cpi"

    def test_gdp_prefix(self):
        trigger = EconomicsRefitTrigger()
        assert trigger._extract_indicator("KXGDP-25Q1-T2.5") == "gdp"

    def test_rate_cuts_prefix(self):
        trigger = EconomicsRefitTrigger()
        assert trigger._extract_indicator("KXRATECUTCOUNT-25-T3") == "rate_cuts"

    def test_payrolls_prefix(self):
        trigger = EconomicsRefitTrigger()
        assert trigger._extract_indicator("KXPAYROLLS-25MAR-T200K") == "payrolls"

    def test_unknown_prefix_returns_none(self):
        trigger = EconomicsRefitTrigger()
        assert trigger._extract_indicator("KXBTC-12345") is None

    def test_case_insensitive(self):
        trigger = EconomicsRefitTrigger()
        assert trigger._extract_indicator("kxcpi-25mar-t3.5") == "cpi"


class TestPerIndicatorTracking:
    def test_tracks_cpi_separately(self):
        trigger = EconomicsRefitTrigger()
        trigger.on_settlement(_event(contract_id="KXCPI-25MAR-T3.5"))
        trigger.on_settlement(_event(contract_id="KXGDP-25Q1-T2.5"))
        assert trigger._indicators["cpi"].n_observations == 1
        assert trigger._indicators["gdp"].n_observations == 1

    def test_ignores_non_economics_domain(self):
        trigger = EconomicsRefitTrigger()
        event = SettlementEvent(
            contract_id="KXCPI-25MAR-T3.5",
            predicted_prob=0.65,
            outcome=True,
            realized_pnl_cents=100,
            side="YES",
            domain="nfl",
            settled_at=datetime.now(UTC),
        )
        trigger.on_settlement(event)
        assert len(trigger._indicators) == 0

    def test_ignores_unknown_contract(self):
        trigger = EconomicsRefitTrigger()
        trigger.on_settlement(_event(contract_id="UNKNOWN-123"))
        assert len(trigger._indicators) == 0


class TestPartialRefit:
    def test_should_refit_specific_indicator(self):
        trigger = EconomicsRefitTrigger(
            accuracy_threshold=0.48,
            min_observations_per_indicator=5,
            prior_strength=1.0,
        )
        # CPI all wrong
        for _ in range(10):
            trigger.on_settlement(
                _event(contract_id="KXCPI-25MAR-T3.5", predicted_prob=0.7, outcome=False)
            )
        # GDP all right
        for _ in range(10):
            trigger.on_settlement(
                _event(contract_id="KXGDP-25Q1-T2.5", predicted_prob=0.7, outcome=True)
            )
        assert trigger.should_refit("cpi")
        assert not trigger.should_refit("gdp")

    def test_should_refit_any_indicator(self):
        trigger = EconomicsRefitTrigger(
            accuracy_threshold=0.48,
            min_observations_per_indicator=5,
            prior_strength=1.0,
        )
        for _ in range(10):
            trigger.on_settlement(
                _event(contract_id="KXCPI-25MAR-T3.5", predicted_prob=0.7, outcome=False)
            )
        assert trigger.should_refit()  # any indicator

    def test_reset_single_indicator(self):
        trigger = EconomicsRefitTrigger(
            min_observations_per_indicator=5,
            prior_strength=1.0,
        )
        for _ in range(10):
            trigger.on_settlement(
                _event(contract_id="KXCPI-25MAR-T3.5", predicted_prob=0.7, outcome=False)
            )
        for _ in range(10):
            trigger.on_settlement(
                _event(contract_id="KXGDP-25Q1-T2.5", predicted_prob=0.7, outcome=False)
            )
        trigger.reset("cpi")
        assert trigger._indicators["cpi"].n_observations == 0
        assert trigger._indicators["gdp"].n_observations == 10

    def test_reset_all_indicators(self):
        trigger = EconomicsRefitTrigger()
        trigger.on_settlement(_event(contract_id="KXCPI-25MAR-T3.5"))
        trigger.on_settlement(_event(contract_id="KXGDP-25Q1-T2.5"))
        trigger.reset()
        assert len(trigger._indicators) == 0


class TestMultipleIndicators:
    def test_recommendations_only_for_degraded(self):
        trigger = EconomicsRefitTrigger(
            accuracy_threshold=0.48,
            min_observations_per_indicator=5,
            prior_strength=1.0,
        )
        # CPI all wrong
        for _ in range(10):
            trigger.on_settlement(
                _event(contract_id="KXCPI-25MAR-T3.5", predicted_prob=0.7, outcome=False)
            )
        # GDP all right
        for _ in range(10):
            trigger.on_settlement(
                _event(contract_id="KXGDP-25Q1-T2.5", predicted_prob=0.7, outcome=True)
            )
        recs = trigger.get_recommendations()
        assert len(recs) == 1
        assert recs[0].model_name == "economics_cpi"
        assert recs[0].domain == "economics"

    def test_no_recommendations_below_min_obs(self):
        trigger = EconomicsRefitTrigger(
            min_observations_per_indicator=20,
            prior_strength=1.0,
        )
        for _ in range(5):
            trigger.on_settlement(
                _event(contract_id="KXCPI-25MAR-T3.5", predicted_prob=0.7, outcome=False)
            )
        assert len(trigger.get_recommendations()) == 0

    def test_all_prefixes_registered(self):
        assert "KXCPI" in INDICATOR_PREFIXES
        assert "KXGDP" in INDICATOR_PREFIXES
        assert "KXRATECUTCOUNT" in INDICATOR_PREFIXES
        assert "KXPAYROLLS" in INDICATOR_PREFIXES


class TestPersistence:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        trigger = EconomicsRefitTrigger(
            accuracy_threshold=0.50,
            min_observations_per_indicator=8,
            prior_strength=2.0,
        )
        for _ in range(10):
            trigger.on_settlement(_event(contract_id="KXCPI-25MAR-T3.5"))
        for _ in range(5):
            trigger.on_settlement(_event(contract_id="KXGDP-25Q1-T2.5"))

        save_path = tmp_path / "econ_refit.json"
        trigger.save(save_path)
        loaded = EconomicsRefitTrigger.load(save_path)

        assert loaded._accuracy_threshold == 0.50
        assert loaded._min_observations == 8
        assert loaded._indicators["cpi"].n_observations == 10
        assert loaded._indicators["gdp"].n_observations == 5
        assert abs(loaded._indicators["cpi"].alpha - trigger._indicators["cpi"].alpha) < 1e-10

    def test_save_produces_valid_json(self, tmp_path: Path):
        trigger = EconomicsRefitTrigger()
        trigger.on_settlement(_event(contract_id="KXCPI-25MAR-T3.5"))
        save_path = tmp_path / "econ_refit.json"
        trigger.save(save_path)
        data = json.loads(save_path.read_text())
        assert "indicators" in data
        assert "cpi" in data["indicators"]
