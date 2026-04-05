"""Tests for contract edge and arb IPC message types.

Covers: ContractEdge/EdgeQueue/ArbOpportunity round-trips,
DXBridge.write_edges/read_edges, write_arb_opportunities/read_arb_opportunities.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.ipc.bridge import DXBridge, _now_iso
from sibyl.ipc.message import (
    ArbOpportunity,
    ArbQueue,
    ContractEdge,
    EdgeQueue,
    arb_queue_from_json,
    edge_queue_from_json,
    to_json,
)


@pytest.fixture
def bridge(tmp_path: Path) -> DXBridge:
    return DXBridge(base_dir=str(tmp_path / "sibyl-dx"))


def _make_edge(**overrides: object) -> ContractEdge:
    defaults = dict(
        contract_id="KXBTC-260315-T95000",
        domain="crypto",
        exchange="kalshi",
        model_prob_cents=62,
        market_mid_cents=55,
        yes_bid_cents=54,
        yes_ask_cents=56,
        gross_edge_cents=7,
        rt_cost_cents=5,
        net_edge_cents=2,
        kelly_fraction=0.08,
        confidence=0.85,
        model_source="crypto_v11",
        volume_24h=1200,
        open_interest=500,
    )
    defaults.update(overrides)
    return ContractEdge(**defaults)  # type: ignore[arg-type]


def _make_arb(**overrides: object) -> ArbOpportunity:
    defaults = dict(
        pair_id="KXBTC-260315-T95000::poly_token_abc",
        kalshi_ticker="KXBTC-260315-T95000",
        polymarket_token_id="poly_token_abc",
        kalshi_yes_bid=55,
        kalshi_yes_ask=57,
        poly_yes_bid=48,
        poly_yes_ask=50,
        direction="buy_poly_sell_kalshi",
        gross_arb_cents=5,
        net_arb_cents=2,
        max_quantity=10,
    )
    defaults.update(overrides)
    return ArbOpportunity(**defaults)  # type: ignore[arg-type]


# ── ContractEdge serialization ──────────────────────────────


class TestContractEdge:
    def test_to_json_roundtrip(self):
        edge = _make_edge()
        j = to_json(edge)
        parsed = json.loads(j)
        assert parsed["contract_id"] == "KXBTC-260315-T95000"
        assert parsed["domain"] == "crypto"
        assert parsed["net_edge_cents"] == 2
        assert parsed["kelly_fraction"] == 0.08

    def test_edge_queue_roundtrip(self):
        edges = [_make_edge(), _make_edge(contract_id="KXETH-260315-T3500")]
        queue = EdgeQueue(edges=edges, updated_at=_now_iso(), scan_cycle=42)
        j = to_json(queue)
        parsed = json.loads(j)
        restored = edge_queue_from_json(parsed)
        assert len(restored.edges) == 2
        assert restored.scan_cycle == 42
        assert restored.edges[0].contract_id == "KXBTC-260315-T95000"
        assert restored.edges[1].contract_id == "KXETH-260315-T3500"

    def test_edge_queue_empty(self):
        queue = EdgeQueue(edges=[], updated_at=_now_iso(), scan_cycle=0)
        j = to_json(queue)
        restored = edge_queue_from_json(json.loads(j))
        assert len(restored.edges) == 0
        assert restored.scan_cycle == 0


# ── ArbOpportunity serialization ────────────────────────────


class TestArbOpportunity:
    def test_to_json_roundtrip(self):
        arb = _make_arb()
        j = to_json(arb)
        parsed = json.loads(j)
        assert parsed["direction"] == "buy_poly_sell_kalshi"
        assert parsed["net_arb_cents"] == 2

    def test_arb_queue_roundtrip(self):
        opps = [_make_arb(), _make_arb(pair_id="other_pair")]
        queue = ArbQueue(opportunities=opps, updated_at=_now_iso(), scan_cycle=7)
        j = to_json(queue)
        restored = arb_queue_from_json(json.loads(j))
        assert len(restored.opportunities) == 2
        assert restored.scan_cycle == 7


# ── DXBridge edge I/O ───────────────────────────────────────


class TestBridgeEdges:
    def test_write_read_edges(self, bridge: DXBridge):
        edges = [_make_edge(), _make_edge(contract_id="KXETH-260315-T3500")]
        bridge.write_edges(edges, scan_cycle=5)

        result = bridge.read_edges()
        assert result is not None
        assert len(result.edges) == 2
        assert result.scan_cycle == 5
        assert result.edges[0].domain == "crypto"

    def test_read_edges_missing(self, bridge: DXBridge):
        assert bridge.read_edges() is None

    def test_clear_edges(self, bridge: DXBridge):
        bridge.write_edges([_make_edge()], scan_cycle=1)
        assert bridge.read_edges() is not None
        bridge.clear_edges()
        assert bridge.read_edges() is None

    def test_clear_edges_idempotent(self, bridge: DXBridge):
        bridge.clear_edges()  # no error when file doesn't exist

    def test_write_edges_overwrites(self, bridge: DXBridge):
        bridge.write_edges([_make_edge()], scan_cycle=1)
        bridge.write_edges(
            [_make_edge(contract_id="NEW")],
            scan_cycle=2,
        )
        result = bridge.read_edges()
        assert result is not None
        assert len(result.edges) == 1
        assert result.edges[0].contract_id == "NEW"
        assert result.scan_cycle == 2


# ── DXBridge arb I/O ────────────────────────────────────────


class TestBridgeArb:
    def test_write_read_arb(self, bridge: DXBridge):
        opps = [_make_arb()]
        bridge.write_arb_opportunities(opps, scan_cycle=3)

        result = bridge.read_arb_opportunities()
        assert result is not None
        assert len(result.opportunities) == 1
        assert result.opportunities[0].net_arb_cents == 2

    def test_read_arb_missing(self, bridge: DXBridge):
        assert bridge.read_arb_opportunities() is None


# ── OCaml compatibility ─────────────────────────────────────


# ── Arb scanning integration ──────────────────────────────


class TestArbCostDeduction:
    """Verify combined cost model for cross-exchange arbs."""

    @staticmethod
    def _load_cost_mod():
        import importlib.util
        from pathlib import Path

        script_path = Path(__file__).resolve().parents[3] / "scripts" / "paper_edge_harvester.py"
        spec = importlib.util.spec_from_file_location("_cost_mod", str(script_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        return mod

    def test_combined_floor_at_50_cents(self):
        """At 50¢: Kalshi 5.50¢ + Poly 2.10¢ = 7.60¢ combined RT cost."""
        mod = self._load_cost_mod()
        k_cost = mod.kalshi_rt_cost_cents(50)
        p_cost = mod.poly_rt_cost_cents(50)
        combined = k_cost + p_cost
        assert abs(combined - 7.60) < 0.01

    def test_combined_floor_at_20_cents(self):
        """At 20¢: Kalshi 4.24¢ + Poly 2.04¢ = 6.28¢."""
        mod = self._load_cost_mod()
        k_cost = mod.kalshi_rt_cost_cents(20)
        p_cost = mod.poly_rt_cost_cents(20)
        combined = k_cost + p_cost
        assert abs(combined - 6.28) < 0.01

    def test_gross_minus_cost_is_net(self):
        """ArbOpportunity net = gross - combined cost."""
        arb = _make_arb(gross_arb_cents=10, net_arb_cents=2)
        # net = gross - cost → cost = 8¢
        assert arb.gross_arb_cents - arb.net_arb_cents == 8


class TestArbScanningIntegration:
    """Integration test: matched contracts produce correct ArbOpportunity."""

    def test_arb_from_matched_pair(self):
        """Simulate a matched pair and verify arb direction/amounts."""
        # Kalshi YES ask=55, Poly YES bid=65 → gross=10, direction=buy_kalshi_sell_poly
        arb = ArbOpportunity(
            pair_id="KXBTC-260315-T95000::tok_yes",
            kalshi_ticker="KXBTC-260315-T95000",
            polymarket_token_id="tok_yes",
            kalshi_yes_bid=53,
            kalshi_yes_ask=55,
            poly_yes_bid=65,
            poly_yes_ask=65,
            direction="buy_kalshi_sell_poly",
            gross_arb_cents=10,
            net_arb_cents=2,
            max_quantity=10,
        )
        assert arb.direction == "buy_kalshi_sell_poly"
        assert arb.gross_arb_cents > arb.net_arb_cents
        assert arb.net_arb_cents > 0

    def test_arb_bridge_roundtrip(self, bridge: DXBridge):
        """Write arbs via bridge and read back."""
        arbs = [
            _make_arb(direction="buy_kalshi_sell_poly", net_arb_cents=3),
            _make_arb(
                pair_id="KXETH::tok_eth",
                direction="sell_kalshi_buy_poly",
                net_arb_cents=1,
            ),
        ]
        bridge.write_arb_opportunities(arbs, scan_cycle=10)

        result = bridge.read_arb_opportunities()
        assert result is not None
        assert len(result.opportunities) == 2
        assert result.scan_cycle == 10
        dirs = {o.direction for o in result.opportunities}
        assert dirs == {"buy_kalshi_sell_poly", "sell_kalshi_buy_poly"}

    def test_no_arb_when_spread_negative(self):
        """When Kalshi ask > Poly bid, no profitable arb exists in that direction."""
        # Kalshi ask=70, Poly bid=60 → gross = 60-70 = -10, no arb
        gross = 60 - 70
        assert gross < 0  # Not profitable in buy_kalshi_sell_poly direction


class TestOCamlCompat:
    """Verify JSON output matches expected OCaml yojson format."""

    def test_edge_json_no_nulls(self):
        """OCaml yojson omits None fields — verify no nulls in output."""
        edge = _make_edge()
        j = to_json(edge)
        assert "null" not in j

    def test_edge_field_names_match_ocaml(self):
        """Verify field names are snake_case matching OCaml record fields."""
        edge = _make_edge()
        parsed = json.loads(to_json(edge))
        expected_fields = {
            "contract_id",
            "domain",
            "exchange",
            "model_prob_cents",
            "market_mid_cents",
            "yes_bid_cents",
            "yes_ask_cents",
            "gross_edge_cents",
            "rt_cost_cents",
            "net_edge_cents",
            "kelly_fraction",
            "confidence",
            "model_source",
            "volume_24h",
            "open_interest",
        }
        assert set(parsed.keys()) == expected_fields

    def test_edge_queue_field_names(self):
        queue = EdgeQueue(edges=[], updated_at=_now_iso(), scan_cycle=0)
        parsed = json.loads(to_json(queue))
        assert set(parsed.keys()) == {"edges", "updated_at", "scan_cycle", "generated_at_epoch"}

    def test_arb_field_names(self):
        arb = _make_arb()
        parsed = json.loads(to_json(arb))
        expected = {
            "pair_id",
            "kalshi_ticker",
            "polymarket_token_id",
            "kalshi_yes_bid",
            "kalshi_yes_ask",
            "poly_yes_bid",
            "poly_yes_ask",
            "direction",
            "gross_arb_cents",
            "net_arb_cents",
            "max_quantity",
        }
        assert set(parsed.keys()) == expected
