"""Tests for OwnershipSignalGenerator."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.ownership_signals import (
    OwnershipConfig,
    OwnershipSignalGenerator,
    OwnershipSignals,
)


@pytest.fixture
def gen():
    return OwnershipSignalGenerator()


@pytest.fixture
def insider_txns():
    """Sample insider transactions."""
    return pd.DataFrame(
        {
            "date": [
                "2026-03-01",
                "2026-03-02",
                "2026-02-28",
                "2026-02-15",
                "2026-01-10",
            ],
            "transaction_type": ["buy", "buy", "sell", "buy", "sell"],
            "shares": [1000, 500, 200, 800, 300],
            "value": [50000, 25000, 10000, 40000, 15000],
        }
    )


@pytest.fixture
def institutional_holdings():
    """Sample multi-quarter institutional holdings."""
    return pd.DataFrame(
        {
            "quarter": [
                "2025Q3",
                "2025Q3",
                "2025Q3",
                "2025Q4",
                "2025Q4",
                "2025Q4",
            ],
            "holder": [
                "Vanguard",
                "BlackRock",
                "Fidelity",
                "Vanguard",
                "BlackRock",
                "Fidelity",
            ],
            "shares": [
                100_000,
                80_000,
                50_000,
                120_000,
                70_000,
                60_000,
            ],
        }
    )


# ------------------------------------------------------------------ #
#  Config defaults                                                     #
# ------------------------------------------------------------------ #


class TestConfig:
    def test_defaults(self):
        cfg = OwnershipConfig()
        assert cfg.insider_windows == (30, 90, 180)
        assert cfg.institutional_lookback == 4
        assert cfg.flow_momentum_window == 63
        assert len(cfg.composite_weights) == 3

    def test_custom_config(self):
        cfg = OwnershipConfig(
            insider_windows=(7, 14),
            institutional_lookback=2,
            flow_momentum_window=21,
            composite_weights=(0.5, 0.25, 0.25),
        )
        assert cfg.insider_windows == (7, 14)
        assert cfg.institutional_lookback == 2
        assert cfg.flow_momentum_window == 21

    def test_frozen(self):
        cfg = OwnershipConfig()
        with pytest.raises(AttributeError):
            cfg.institutional_lookback = 8  # type: ignore[misc]


# ------------------------------------------------------------------ #
#  Insider activity                                                    #
# ------------------------------------------------------------------ #


class TestInsiderActivity:
    def test_buy_ratio_mixed(self, gen, insider_txns):
        result = gen.insider_activity(insider_txns, window=365)
        # 3 buys, 2 sells
        assert result["buy_ratio"] == pytest.approx(3 / 5)

    def test_all_buys(self, gen):
        df = pd.DataFrame(
            {
                "date": ["2026-03-01", "2026-03-02"],
                "transaction_type": ["buy", "buy"],
                "shares": [100, 200],
                "value": [5000, 10000],
            }
        )
        result = gen.insider_activity(df, window=365)
        assert result["buy_ratio"] == 1.0

    def test_all_sells(self, gen):
        df = pd.DataFrame(
            {
                "date": ["2026-03-01", "2026-03-02"],
                "transaction_type": ["sell", "sell"],
                "shares": [100, 200],
                "value": [5000, 10000],
            }
        )
        result = gen.insider_activity(df, window=365)
        assert result["buy_ratio"] == 0.0

    def test_net_shares_positive(self, gen, insider_txns):
        result = gen.insider_activity(insider_txns, window=365)
        # buy: 1000+500+800 = 2300, sell: 200+300 = 500 -> net = 1800
        assert result["net_shares"] == pytest.approx(1800.0)

    def test_net_shares_negative(self, gen):
        df = pd.DataFrame(
            {
                "date": ["2026-03-01", "2026-03-02"],
                "transaction_type": ["buy", "sell"],
                "shares": [100, 500],
                "value": [5000, 25000],
            }
        )
        result = gen.insider_activity(df, window=365)
        assert result["net_shares"] < 0

    def test_empty_dataframe(self, gen):
        df = pd.DataFrame(columns=["date", "transaction_type", "shares", "value"])
        result = gen.insider_activity(df, window=90)
        assert result["buy_ratio"] == 0.5
        assert result["net_shares"] == 0.0

    def test_window_filtering(self, gen):
        """Only transactions within the window are counted."""
        df = pd.DataFrame(
            {
                "date": ["2026-03-10", "2025-01-01"],
                "transaction_type": ["buy", "sell"],
                "shares": [100, 200],
                "value": [5000, 10000],
            }
        )
        result = gen.insider_activity(df, window=30, as_of_date="2026-03-12")
        # Only the recent buy is in window
        assert result["buy_ratio"] == 1.0
        assert result["net_shares"] == 100.0

    def test_as_of_date_filters_future(self, gen):
        """as_of_date excludes transactions after the reference date."""
        df = pd.DataFrame(
            {
                "date": ["2026-03-01", "2026-04-01"],
                "transaction_type": ["buy", "sell"],
                "shares": [100, 500],
                "value": [5000, 25000],
            }
        )
        result = gen.insider_activity(df, window=365, as_of_date="2026-03-15")
        assert result["buy_ratio"] == 1.0
        assert result["net_shares"] == 100.0

    def test_missing_columns(self, gen):
        """DataFrame without required columns returns defaults."""
        df = pd.DataFrame({"foo": [1, 2], "bar": [3, 4]})
        result = gen.insider_activity(df, window=90)
        assert result["buy_ratio"] == 0.5

    def test_none_input(self, gen):
        result = gen.insider_activity(None, window=90)
        assert result["buy_ratio"] == 0.5
        assert result["net_shares"] == 0.0


# ------------------------------------------------------------------ #
#  Institutional momentum                                              #
# ------------------------------------------------------------------ #


class TestInstitutionalMomentum:
    def test_qoq_change(self, gen, institutional_holdings):
        result = gen.institutional_momentum(institutional_holdings)
        # Q3: 230k, Q4: 250k -> change = 20k/230k
        expected = (250_000 - 230_000) / 230_000
        assert result["institutional_change"] == pytest.approx(expected, rel=1e-6)

    def test_buyer_seller_counts(self, gen, institutional_holdings):
        result = gen.institutional_momentum(institutional_holdings)
        # Vanguard: 100k->120k (buyer), BlackRock: 80k->70k (seller),
        # Fidelity: 50k->60k (buyer)
        assert result["n_buyers"] == 2
        assert result["n_sellers"] == 1

    def test_single_quarter_returns_defaults(self, gen):
        df = pd.DataFrame(
            {
                "quarter": ["2025Q4", "2025Q4"],
                "holder": ["Vanguard", "BlackRock"],
                "shares": [100_000, 80_000],
            }
        )
        result = gen.institutional_momentum(df)
        assert result["institutional_change"] == 0.0
        assert result["n_buyers"] == 0
        assert result["n_sellers"] == 0

    def test_empty_holdings(self, gen):
        df = pd.DataFrame(columns=["quarter", "holder", "shares"])
        result = gen.institutional_momentum(df)
        assert result["institutional_change"] == 0.0

    def test_none_input(self, gen):
        result = gen.institutional_momentum(None)
        assert result["institutional_change"] == 0.0


# ------------------------------------------------------------------ #
#  Concentration HHI                                                   #
# ------------------------------------------------------------------ #


class TestConcentrationIndex:
    def test_single_holder(self):
        hhi = OwnershipSignalGenerator.concentration_index(np.array([1000.0]))
        assert hhi == pytest.approx(1.0)

    def test_equal_holders(self):
        n = 4
        shares = np.array([250.0] * n)
        hhi = OwnershipSignalGenerator.concentration_index(shares)
        assert hhi == pytest.approx(1.0 / n, rel=1e-6)

    def test_two_holders_unequal(self):
        shares = np.array([900.0, 100.0])
        hhi = OwnershipSignalGenerator.concentration_index(shares)
        expected = (0.9**2) + (0.1**2)  # 0.82
        assert hhi == pytest.approx(expected, rel=1e-6)

    def test_hhi_in_range(self):
        rng = np.random.default_rng(42)
        shares = rng.uniform(100, 10000, size=20)
        hhi = OwnershipSignalGenerator.concentration_index(shares)
        assert 0.0 <= hhi <= 1.0

    def test_empty_array(self):
        hhi = OwnershipSignalGenerator.concentration_index(np.array([]))
        assert hhi == 0.0

    def test_zero_shares(self):
        hhi = OwnershipSignalGenerator.concentration_index(np.array([0.0, 0.0]))
        assert hhi == 0.0


# ------------------------------------------------------------------ #
#  Smart money signal                                                  #
# ------------------------------------------------------------------ #


class TestSmartMoneySignal:
    def test_perfect_correlation(self):
        flows = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        returns = np.array([0.01, 0.02, 0.03, 0.04, 0.05])
        sig = OwnershipSignalGenerator.smart_money_signal(flows, returns)
        assert sig == pytest.approx(1.0, abs=1e-6)

    def test_negative_correlation(self):
        flows = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        returns = np.array([-0.01, -0.02, -0.03, -0.04, -0.05])
        sig = OwnershipSignalGenerator.smart_money_signal(flows, returns)
        assert sig == pytest.approx(-1.0, abs=1e-6)

    def test_insufficient_data(self):
        flows = np.array([1.0, 2.0])
        returns = np.array([0.01, 0.02])
        sig = OwnershipSignalGenerator.smart_money_signal(flows, returns)
        assert sig == 0.0

    def test_constant_flows(self):
        flows = np.array([5.0, 5.0, 5.0, 5.0])
        returns = np.array([0.01, 0.02, 0.03, 0.04])
        sig = OwnershipSignalGenerator.smart_money_signal(flows, returns)
        assert sig == 0.0

    def test_range(self):
        rng = np.random.default_rng(99)
        flows = rng.standard_normal(50)
        returns = rng.standard_normal(50)
        sig = OwnershipSignalGenerator.smart_money_signal(flows, returns)
        assert -1.0 <= sig <= 1.0


# ------------------------------------------------------------------ #
#  Full compute pipeline                                               #
# ------------------------------------------------------------------ #


class TestCompute:
    def test_full_pipeline(self, gen, insider_txns, institutional_holdings):
        signals = gen.compute(insider_txns, institutional_holdings)
        assert isinstance(signals, OwnershipSignals)
        assert 0.0 <= signals.insider_buy_ratio <= 1.0
        assert np.isfinite(signals.composite_signal)
        assert signals.concentration_hhi > 0.0

    def test_insider_only(self, gen, insider_txns):
        signals = gen.compute(insider_txns)
        assert isinstance(signals, OwnershipSignals)
        assert signals.insider_buy_ratio != 0.5  # We have data
        assert signals.institutional_change == 0.0
        assert signals.n_institutional_buyers == 0

    def test_empty_insider_txns(self, gen):
        empty = pd.DataFrame(columns=["date", "transaction_type", "shares", "value"])
        signals = gen.compute(empty)
        assert signals.insider_buy_ratio == 0.5
        assert signals.insider_net_shares == 0.0
        assert signals.composite_signal == 0.0

    def test_no_institutional(self, gen, insider_txns):
        signals = gen.compute(insider_txns, institutional_holdings=None)
        assert signals.institutional_change == 0.0
        assert signals.n_institutional_buyers == 0
        assert signals.n_institutional_sellers == 0
        assert signals.concentration_hhi == 0.0

    def test_composite_finite(self, gen, insider_txns, institutional_holdings):
        signals = gen.compute(insider_txns, institutional_holdings)
        assert np.isfinite(signals.composite_signal)
        assert -1.0 <= signals.composite_signal <= 1.0

    def test_as_of_date(self, gen):
        df = pd.DataFrame(
            {
                "date": ["2026-02-01", "2026-03-15"],
                "transaction_type": ["buy", "sell"],
                "shares": [100, 200],
                "value": [5000, 10000],
            }
        )
        signals = gen.compute(df, as_of_date="2026-02-15")
        # Only the Feb buy should be included
        assert signals.insider_buy_ratio == 1.0
        assert signals.insider_net_shares == 100.0

    def test_custom_config(self, insider_txns):
        cfg = OwnershipConfig(insider_windows=(7,), composite_weights=(1.0, 0.0, 0.0))
        gen = OwnershipSignalGenerator(config=cfg)
        assert gen.config.insider_windows == (7,)
        signals = gen.compute(insider_txns, as_of_date="2026-03-05")
        assert isinstance(signals, OwnershipSignals)
