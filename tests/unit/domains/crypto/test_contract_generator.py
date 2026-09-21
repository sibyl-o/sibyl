"""Tests for paper trading contract ID generation from spot prices."""

from __future__ import annotations

from sibyl.domains.crypto.contract_generator import generate_paper_contracts
from sibyl.domains.crypto.parser import CryptoContractParser


class TestGeneratePaperContracts:
    def test_returns_non_empty(self):
        contracts = generate_paper_contracts({"BTC": 97000.0})
        assert len(contracts) > 0

    def test_labels_are_parseable(self):
        """Every generated ticker yields the ticker-string facts."""
        parser = CryptoContractParser()
        contracts = generate_paper_contracts({"BTC": 97000.0, "ETH": 2650.0})
        assert contracts
        for cid in contracts:
            assert parser.can_handle(cid), f"Parser can't handle {cid}"
            fields = parser.parse_expiry_fields(cid)
            assert fields is not None, f"Parser returned None for {cid}"
            assert fields["asset"] in ("BTC", "ETH")

    def test_no_generated_ticker_is_tradeable(self):
        """These tickers are SYNTHETIC — no venue ever issued them.

        Since #2283 the parser will not hand out a directional metadata object
        for one, so nothing downstream can price it. This is the fallback path
        going visibly empty instead of trading a guessed direction (the
        production path uses ``bracket_scan``, which carries real geometry).
        """
        parser = CryptoContractParser()
        contracts = generate_paper_contracts({"BTC": 97000.0, "ETH": 2650.0})
        assert contracts
        assert all(parser.parse(cid) is None for cid in contracts)

    def test_both_directions(self):
        """Should generate both T (above) and B (below) contracts."""
        contracts = generate_paper_contracts({"BTC": 97000.0})
        has_t = any("-T" in c for c in contracts)
        has_b = any("-B" in c for c in contracts)
        assert has_t, "No T (above) contracts generated"
        assert has_b, "No B (below) contracts generated"

    def test_strikes_bracket_spot(self):
        """Strikes should be both above and below spot price."""
        parser = CryptoContractParser()
        spot = 97000.0
        contracts = generate_paper_contracts({"BTC": spot})
        strikes = []
        for cid in contracts:
            fields = parser.parse_expiry_fields(cid)
            assert fields is not None and "strike" in fields
            strikes.append(fields["strike"])
        assert any(s > spot for s in strikes), "No strikes above spot"
        assert any(s < spot for s in strikes), "No strikes below spot"

    def test_expiry_days_parameter(self):
        """Custom expiry_days should produce contracts at each horizon."""
        parser = CryptoContractParser()
        contracts = generate_paper_contracts({"BTC": 97000.0}, expiry_days=[1, 30])
        days_seen = set()
        for cid in contracts:
            fields = parser.parse_expiry_fields(cid)
            assert fields is not None and "expiry_day" in fields
            days_seen.add(fields["expiry_day"])
        # Should have at least 2 different expiry days
        assert len(days_seen) >= 2

    def test_multiple_assets(self):
        """Contracts generated for each asset in spot_prices."""
        contracts = generate_paper_contracts({"BTC": 97000.0, "ETH": 2650.0})
        btc = [c for c in contracts if c.startswith("KXBTC")]
        eth = [c for c in contracts if c.startswith("KXETH")]
        assert len(btc) > 0
        assert len(eth) > 0

    def test_no_duplicates(self):
        contracts = generate_paper_contracts({"BTC": 97000.0, "ETH": 2650.0})
        assert len(contracts) == len(set(contracts))

    def test_btc_strike_rounding(self):
        """BTC strikes should be rounded to nearest 500."""
        parser = CryptoContractParser()
        contracts = generate_paper_contracts({"BTC": 97123.0}, expiry_days=[3])
        assert contracts
        for cid in contracts:
            fields = parser.parse_expiry_fields(cid)
            assert fields is not None and "strike" in fields
            strike = fields["strike"]
            assert strike % 500 == 0, f"BTC strike {strike} not rounded to 500"

    def test_eth_strike_rounding(self):
        """ETH strikes should be rounded to nearest 10."""
        parser = CryptoContractParser()
        contracts = generate_paper_contracts({"ETH": 2647.0}, expiry_days=[3])
        assert contracts
        for cid in contracts:
            fields = parser.parse_expiry_fields(cid)
            assert fields is not None and "strike" in fields
            strike = fields["strike"]
            assert strike % 10 == 0, f"ETH strike {strike} not rounded to 10"

    def test_empty_spot_prices(self):
        contracts = generate_paper_contracts({})
        assert contracts == []

    def test_default_expiry_days(self):
        """Default should generate 3 expiry horizons (3, 7, 14 days)."""
        # With 2 offsets × 2 directions × 3 expiries = 12 per asset
        contracts = generate_paper_contracts({"BTC": 97000.0})
        assert len(contracts) == 12  # 2 offsets * 2 directions * 3 expiries
