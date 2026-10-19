"""Integration tests for the economics prediction pipeline.

Tests the full prediction flow:
    parse contract → extract features → predict → verify output schema

Also tests online Bayesian updating via SettlementBus when a model
directory with posterior artifacts is available.

No external dependencies — uses mocked FRED data and in-process objects.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sibyl.domains.economics.features import EconomicsFeatureExtractor
from sibyl.domains.economics.model import EconomicsPredictionModel
from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.learning.settlement_bus import SettlementBus, SettlementEvent

pytestmark = pytest.mark.integration


# ------------------------------------------------------------------
# Fixtures
# ------------------------------------------------------------------

SAMPLE_MACRO = {
    "fed_funds_rate": 5.25,
    "yield_10y": 4.35,
    "yield_2y": 4.60,
    "vix": 18.5,
    "dxy": 104.2,
    "hy_spread": 3.50,
    "icsa": 220_000.0,
    "ccsa": 1_800_000.0,
    "manemp": 12_800.0,
    "ipman": 102.5,
    "breakeven_10y": 2.35,
    "breakeven_5y5y": 2.20,
    "unrate": 3.9,
    "cpi_yoy": 3.1,
    "gdp_q": 2.8,
    "payems": 157_000.0,
    "pce_yoy": 2.7,
}


@pytest.fixture
def parser() -> EconomicsContractParser:
    return EconomicsContractParser()


@pytest.fixture
def model() -> EconomicsPredictionModel:
    """Model without Bayesian expert (no model_dir)."""
    return EconomicsPredictionModel()


@pytest.fixture
def extractor() -> EconomicsFeatureExtractor:
    return EconomicsFeatureExtractor()


# ------------------------------------------------------------------
# Contract parsing → prediction flow
# ------------------------------------------------------------------


class TestEconomicsPipelineFlow:
    """End-to-end: parse → features → predict → verify schema."""

    # KXCPI is not here: it gets no prediction (#2593, see test_kxcpi_gets_no_prediction).
    CONTRACT_IDS = [
        "KXGDP-26Q1",
        "KXRATECUTCOUNT-26DEC31",
        "KXPAYROLLS-26FEB",
    ]

    @pytest.mark.parametrize("contract_id", CONTRACT_IDS)
    def test_parse_and_predict(
        self,
        parser: EconomicsContractParser,
        model: EconomicsPredictionModel,
        contract_id: str,
    ) -> None:
        """Full pipeline: parse contract → predict → valid probability."""
        assert parser.can_handle(contract_id)
        metadata = parser.parse(contract_id)

        prob = model.predict(
            contract_id,
            metadata,
            macro=SAMPLE_MACRO,
            as_of=datetime(2026, 2, 15, tzinfo=UTC),
        )

        assert isinstance(prob, float)
        assert 0.0 <= prob <= 1.0

    @pytest.mark.parametrize("contract_id", CONTRACT_IDS)
    def test_predict_full_schema(
        self,
        parser: EconomicsContractParser,
        model: EconomicsPredictionModel,
        contract_id: str,
    ) -> None:
        """predict_full() returns dict with required keys."""
        metadata = parser.parse(contract_id)
        result = model.predict_full(
            contract_id,
            metadata,
            macro=SAMPLE_MACRO,
            as_of=datetime(2026, 2, 15, tzinfo=UTC),
        )

        assert "probability" in result
        assert "confidence" in result
        assert "features" in result
        assert "indicator" in result
        assert isinstance(result["features"], dict)
        assert len(result["features"]) > 0

    def test_kxcpi_gets_no_prediction(
        self,
        parser: EconomicsContractParser,
        model: EconomicsPredictionModel,
    ) -> None:
        """KXCPI settles on the MoM change and every CPI path is YoY (#2593)."""
        from sibyl.domains.base import PredictionRefusedError

        contract_id = "KXCPI-26OCT-T0.2"
        with pytest.raises(PredictionRefusedError):
            model.predict_full(
                contract_id,
                parser.parse(contract_id),
                macro=SAMPLE_MACRO,
                as_of=datetime(2026, 10, 1, tzinfo=UTC),
            )


class TestEconomicsFeatureExtraction:
    """Verify feature extraction produces consistent output."""

    def test_extract_returns_dict(self, extractor: EconomicsFeatureExtractor) -> None:
        features = extractor.extract(
            SAMPLE_MACRO,
            datetime(2026, 2, 15, tzinfo=UTC),
        )
        assert isinstance(features, dict)
        assert len(features) > 0

    def test_core_features_present(self, extractor: EconomicsFeatureExtractor) -> None:
        """Core features from FRED data should always be present."""
        features = extractor.extract(
            SAMPLE_MACRO,
            datetime(2026, 2, 15, tzinfo=UTC),
        )
        core_keys = [
            "fed_funds_rate",
            "yield_10y",
            "yield_2y",
            "yield_curve",
            "vix",
            "days_to_fomc",
        ]
        for key in core_keys:
            assert key in features, f"Missing core feature: {key}"

    def test_features_are_numeric(self, extractor: EconomicsFeatureExtractor) -> None:
        features = extractor.extract(
            SAMPLE_MACRO,
            datetime(2026, 2, 15, tzinfo=UTC),
        )
        for key, val in features.items():
            assert isinstance(val, (int, float)), f"{key} is {type(val)}, not numeric"


class TestEconomicsContractParsing:
    """Verify parser handles all economics contract types."""

    def test_cpi_contract(self, parser: EconomicsContractParser) -> None:
        meta = parser.parse("KXCPI-26FEB")
        assert meta.extra["indicator"] == "CPI"

    def test_gdp_contract(self, parser: EconomicsContractParser) -> None:
        meta = parser.parse("KXGDP-26Q1")
        assert meta.extra["indicator"] == "GDP"

    def test_ratecut_contract(self, parser: EconomicsContractParser) -> None:
        meta = parser.parse("KXRATECUTCOUNT-26DEC31")
        assert meta.extra["indicator"] == "RATE_CUTS"

    def test_payrolls_contract(self, parser: EconomicsContractParser) -> None:
        meta = parser.parse("KXPAYROLLS-26FEB")
        assert meta.extra["indicator"] == "PAYROLLS"

    def test_non_economics_rejected(self, parser: EconomicsContractParser) -> None:
        assert not parser.can_handle("KXBTC-260615-T100000")
        assert not parser.can_handle("NFL-KC-DEN")

    def test_bracket_contract_with_threshold(
        self,
        parser: EconomicsContractParser,
    ) -> None:
        """CPI bracket contract with threshold is parsed correctly."""
        meta = parser.parse("KXCPI-26FEB-T3.5")
        assert meta.extra["indicator"] == "CPI"
        assert meta.extra.get("threshold") is not None


class TestEconomicsSettlementBusIntegration:
    """Test online Bayesian updating via SettlementBus."""

    def test_model_caches_features_at_prediction_time(
        self,
        parser: EconomicsContractParser,
        model: EconomicsPredictionModel,
    ) -> None:
        """After predict(), features are cached for settlement-time updates."""
        contract_id = "KXGDP-26OCT30-T2.0"  # KXCPI gets no prediction (#2593)
        metadata = parser.parse(contract_id)

        model.predict(
            contract_id,
            metadata,
            macro=SAMPLE_MACRO,
            as_of=datetime(2026, 2, 15, tzinfo=UTC),
        )

        cached = model.get_cached_features(contract_id)
        assert cached is not None
        assert isinstance(cached, dict)
        assert len(cached) > 0

    def test_settlement_bus_delivers_economics_events(self) -> None:
        """SettlementBus can publish economics-domain events."""
        bus = SettlementBus()
        received: list[SettlementEvent] = []

        class Collector:
            def on_settlement(self, event: SettlementEvent) -> None:
                received.append(event)

        collector = Collector()
        bus.subscribe(collector)

        event = SettlementEvent(
            contract_id="KXCPI-26FEB",
            predicted_prob=0.65,
            outcome=True,
            realized_pnl_cents=150,
            side="yes",
            domain="economics",
            settled_at=datetime.now(UTC),
        )
        bus.publish(event)

        assert len(received) == 1
        assert received[0].domain == "economics"
        assert received[0].contract_id == "KXCPI-26FEB"
