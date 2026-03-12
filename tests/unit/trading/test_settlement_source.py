"""Tests for settlement source metadata and basis risk haircut."""

from __future__ import annotations

from sibyl.domains.crypto.contract_matcher import CanonicalContract, MatchedContract
from sibyl.domains.crypto.contract_registry import (
    ExchangeContractInfo,
    UnifiedContractEntry,
)
from sibyl.execution.trade_executor import CostModel
from sibyl.trading.cross_exchange_arb import (
    CrossExchangeArbConfig,
    CrossExchangeArbStrategy,
)

# ============================================================
# Helpers
# ============================================================


def _zero_costs() -> CostModel:
    return CostModel(slippage_cents=0, exchange_fee_cents=0)


def _make_matched(
    kalshi_yes: int = 40,
    poly_yes: int = 55,
    kalshi_source: str = "",
    poly_source: str = "",
) -> MatchedContract:
    return MatchedContract(
        canonical=CanonicalContract(
            asset="BTC",
            strike=100000,
            expiry_date="2026-03-01",
            direction="above",
        ),
        kalshi_ticker="KXBTC-100K",
        kalshi_yes_cents=kalshi_yes,
        polymarket_token_id="0xabc",
        polymarket_yes_cents=poly_yes,
        price_diff_cents=kalshi_yes - poly_yes,
        kalshi_settlement_source=kalshi_source,
        polymarket_settlement_source=poly_source,
    )


# ============================================================
# MatchedContract settlement_sources_differ
# ============================================================


class TestMatchedContractSettlementSource:
    def test_differ_when_both_set_and_different(self):
        mc = _make_matched(kalshi_source="AP", poly_source="blockchain")
        assert mc.settlement_sources_differ is True

    def test_same_when_both_set_and_equal(self):
        mc = _make_matched(kalshi_source="AP", poly_source="AP")
        assert mc.settlement_sources_differ is False

    def test_false_when_kalshi_empty(self):
        mc = _make_matched(kalshi_source="", poly_source="blockchain")
        assert mc.settlement_sources_differ is False

    def test_false_when_poly_empty(self):
        mc = _make_matched(kalshi_source="AP", poly_source="")
        assert mc.settlement_sources_differ is False

    def test_false_when_both_empty(self):
        mc = _make_matched()
        assert mc.settlement_sources_differ is False


# ============================================================
# ExchangeContractInfo settlement_source field
# ============================================================


class TestExchangeContractInfo:
    def test_settlement_source_default_empty(self):
        info = ExchangeContractInfo(
            exchange="kalshi",
            contract_id="K1",
            price_yes_cents=50,
            price_no_cents=50,
        )
        assert info.settlement_source == ""

    def test_settlement_source_set(self):
        info = ExchangeContractInfo(
            exchange="kalshi",
            contract_id="K1",
            price_yes_cents=50,
            price_no_cents=50,
            settlement_source="AP",
        )
        assert info.settlement_source == "AP"


# ============================================================
# UnifiedContractEntry settlement_sources_differ
# ============================================================


class TestUnifiedEntrySettlement:
    def test_differ_with_different_sources(self):
        entry = UnifiedContractEntry(
            canonical=CanonicalContract("BTC", 100000, "2026-03-01", "above"),
        )
        entry.exchanges["kalshi"] = ExchangeContractInfo(
            exchange="kalshi",
            contract_id="K1",
            price_yes_cents=40,
            price_no_cents=60,
            settlement_source="AP",
        )
        entry.exchanges["polymarket"] = ExchangeContractInfo(
            exchange="polymarket",
            contract_id="P1",
            price_yes_cents=55,
            price_no_cents=45,
            settlement_source="blockchain",
        )
        assert entry.settlement_sources_differ is True

    def test_same_with_identical_sources(self):
        entry = UnifiedContractEntry(
            canonical=CanonicalContract("BTC", 100000, "2026-03-01", "above"),
        )
        entry.exchanges["kalshi"] = ExchangeContractInfo(
            exchange="kalshi",
            contract_id="K1",
            price_yes_cents=40,
            price_no_cents=60,
            settlement_source="AP",
        )
        entry.exchanges["polymarket"] = ExchangeContractInfo(
            exchange="polymarket",
            contract_id="P1",
            price_yes_cents=55,
            price_no_cents=45,
            settlement_source="AP",
        )
        assert entry.settlement_sources_differ is False

    def test_false_when_sources_unknown(self):
        entry = UnifiedContractEntry(
            canonical=CanonicalContract("BTC", 100000, "2026-03-01", "above"),
        )
        entry.exchanges["kalshi"] = ExchangeContractInfo(
            exchange="kalshi",
            contract_id="K1",
            price_yes_cents=40,
            price_no_cents=60,
        )
        entry.exchanges["polymarket"] = ExchangeContractInfo(
            exchange="polymarket",
            contract_id="P1",
            price_yes_cents=55,
            price_no_cents=45,
        )
        assert entry.settlement_sources_differ is False


# ============================================================
# Basis risk haircut in arb strategy
# ============================================================


class TestBasisRiskHaircut:
    def test_haircut_reduces_edge(self):
        """When settlement sources differ, net edge should be reduced."""
        cfg = CrossExchangeArbConfig(
            min_edge_cents=5,
            basis_risk_haircut_cents=3,
            kalshi_cost=_zero_costs(),
            polymarket_cost=_zero_costs(),
            cooldown_seconds=0,
        )
        strategy = CrossExchangeArbStrategy(cfg)

        # 15¢ raw edge, 3¢ haircut → 12¢ net edge (still above min)
        matched = _make_matched(
            kalshi_yes=40,
            poly_yes=55,
            kalshi_source="AP",
            poly_source="blockchain",
        )
        signals = strategy.scan_opportunities([matched])
        assert len(signals) == 2

        # Verify the edge in metadata reflects the haircut
        assert signals[0].edge_cents == 12  # 15 - 3

    def test_haircut_can_eliminate_opportunity(self):
        """Haircut large enough to push edge below min should eliminate the arb."""
        cfg = CrossExchangeArbConfig(
            min_edge_cents=5,
            basis_risk_haircut_cents=12,  # Large haircut
            kalshi_cost=_zero_costs(),
            polymarket_cost=_zero_costs(),
            cooldown_seconds=0,
        )
        strategy = CrossExchangeArbStrategy(cfg)

        # 15¢ raw edge - 12¢ haircut = 3¢ net → below min_edge_cents=5
        matched = _make_matched(
            kalshi_yes=40,
            poly_yes=55,
            kalshi_source="AP",
            poly_source="blockchain",
        )
        signals = strategy.scan_opportunities([matched])
        assert len(signals) == 0

    def test_no_haircut_when_sources_same(self):
        """No haircut when both exchanges use same settlement source."""
        cfg = CrossExchangeArbConfig(
            min_edge_cents=5,
            basis_risk_haircut_cents=10,  # Would eliminate if applied
            kalshi_cost=_zero_costs(),
            polymarket_cost=_zero_costs(),
            cooldown_seconds=0,
        )
        strategy = CrossExchangeArbStrategy(cfg)

        # Same settlement source → no haircut → 15¢ edge passes
        matched = _make_matched(
            kalshi_yes=40,
            poly_yes=55,
            kalshi_source="AP",
            poly_source="AP",
        )
        signals = strategy.scan_opportunities([matched])
        assert len(signals) == 2
        assert signals[0].edge_cents == 15

    def test_no_haircut_when_sources_unknown(self):
        """No haircut when settlement sources aren't set."""
        cfg = CrossExchangeArbConfig(
            min_edge_cents=5,
            basis_risk_haircut_cents=10,
            kalshi_cost=_zero_costs(),
            polymarket_cost=_zero_costs(),
            cooldown_seconds=0,
        )
        strategy = CrossExchangeArbStrategy(cfg)

        # Empty settlement sources → no haircut → 15¢ edge passes
        matched = _make_matched(kalshi_yes=40, poly_yes=55)
        signals = strategy.scan_opportunities([matched])
        assert len(signals) == 2
        assert signals[0].edge_cents == 15

    def test_default_haircut_is_2_cents(self):
        """Default basis_risk_haircut_cents should be 2."""
        cfg = CrossExchangeArbConfig()
        assert cfg.basis_risk_haircut_cents == 2
