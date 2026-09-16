"""Tests for the state collector."""

import json

import pytest

from sibyl.architect.state_collector import (
    DomainSnapshot,
    StateCollector,
    SystemSnapshot,
)


@pytest.fixture
def data_dir(tmp_path):
    """Create a temp data directory with sample paper states."""
    d = tmp_path / "data"
    d.mkdir()
    return d


@pytest.fixture
def collector(data_dir):
    return StateCollector(data_dir=str(data_dir))


class TestDomainSnapshot:
    def test_defaults(self):
        ds = DomainSnapshot(domain="crypto")
        assert ds.equity_cents == 0
        assert ds.win_rate == 0.0
        assert ds.kill_switch is False

    def test_custom_values(self):
        ds = DomainSnapshot(
            domain="nfl",
            equity_cents=105_000,
            drawdown_pct=0.05,
            trade_count=50,
            winning_trades=30,
            win_rate=0.6,
        )
        assert ds.trade_count == 50
        assert ds.win_rate == 0.6


class TestSystemSnapshot:
    def test_empty_snapshot(self):
        snap = SystemSnapshot()
        assert snap.active_domains == []
        assert snap.has_positions is False
        assert snap.any_kill_switch is False
        assert snap.max_drawdown_pct == 0.0

    def test_active_domains(self):
        snap = SystemSnapshot(
            domains={
                "crypto": DomainSnapshot(domain="crypto", trade_count=10),
                "nfl": DomainSnapshot(domain="nfl", trade_count=0),
                "economics": DomainSnapshot(domain="economics", trade_count=5),
            }
        )
        assert set(snap.active_domains) == {"crypto", "economics"}

    def test_has_positions(self):
        snap = SystemSnapshot(
            domains={
                "crypto": DomainSnapshot(domain="crypto", n_positions=3),
            }
        )
        assert snap.has_positions is True

    def test_any_kill_switch(self):
        snap = SystemSnapshot(
            domains={
                "crypto": DomainSnapshot(domain="crypto", kill_switch=True),
                "nfl": DomainSnapshot(domain="nfl", kill_switch=False),
            }
        )
        assert snap.any_kill_switch is True

    def test_max_drawdown(self):
        snap = SystemSnapshot(
            domains={
                "crypto": DomainSnapshot(domain="crypto", drawdown_pct=0.05),
                "nfl": DomainSnapshot(domain="nfl", drawdown_pct=0.12),
            }
        )
        assert snap.max_drawdown_pct == pytest.approx(0.12)


class TestStateCollector:
    def test_empty_data_dir(self, collector):
        snap = collector.collect()
        assert snap.domains == {}
        assert snap.allocation == {}
        assert snap.settlements == []

    def test_reads_paper_state(self, data_dir, collector):
        (data_dir / "paper_crypto_state.json").write_text(
            json.dumps(
                {
                    "initial_equity_cents": 100_000,
                    "cash_cents": 105_000,
                    "unrealized_pnl_cents": 0,
                    "trade_count": 20,
                    "winning_trades": 12,
                    "positions": {"BTC": {}},
                    "kill_switch_active": False,
                }
            )
        )
        snap = collector.collect()
        assert "crypto" in snap.domains
        assert snap.domains["crypto"].equity_cents == 105_000
        assert snap.domains["crypto"].trade_count == 20
        assert snap.domains["crypto"].n_positions == 1

    def test_reads_multiple_domains(self, data_dir, collector):
        for domain, fname in [
            ("crypto", "paper_crypto_state.json"),
            ("nfl", "paper_nfl_state.json"),
            ("economics", "paper_economics_state.json"),
        ]:
            (data_dir / fname).write_text(
                json.dumps(
                    {
                        "initial_equity_cents": 100_000,
                        "cash_cents": 100_000 + (1000 if domain == "crypto" else 0),
                        "unrealized_pnl_cents": 0,
                        "trade_count": 5,
                        "winning_trades": 3,
                        "positions": {},
                    }
                )
            )
        snap = collector.collect()
        assert len(snap.domains) == 3
        assert "crypto" in snap.domains
        assert "nfl" in snap.domains

    def test_merges_same_domain(self, data_dir, collector):
        """Two files for same domain (economics) should merge."""
        (data_dir / "paper_economics_state.json").write_text(
            json.dumps(
                {
                    "initial_equity_cents": 100_000,
                    "cash_cents": 102_000,
                    "unrealized_pnl_cents": 0,
                    "trade_count": 10,
                    "winning_trades": 6,
                    "positions": {},
                }
            )
        )
        (data_dir / "paper_mm_economics_state.json").write_text(
            json.dumps(
                {
                    "initial_equity_cents": 100_000,
                    "cash_cents": 101_000,
                    "unrealized_pnl_cents": 0,
                    "trade_count": 5,
                    "winning_trades": 3,
                    "positions": {"econ_mm": {}},
                }
            )
        )
        snap = collector.collect()
        assert "economics" in snap.domains
        econ = snap.domains["economics"]
        # Trades should sum
        assert econ.trade_count == 15
        assert econ.winning_trades == 9
        assert econ.n_positions == 1

    def test_reads_allocation(self, data_dir, collector):
        (data_dir / "allocation.json").write_text(json.dumps({"crypto": {"weight": 0.3}}))
        snap = collector.collect()
        assert snap.allocation["crypto"]["weight"] == 0.3

    def test_reads_llm_budget(self, data_dir, collector):
        (data_dir / "llm_budget.json").write_text(json.dumps({"total_spend": 1.5}))
        snap = collector.collect()
        assert snap.llm_budget["total_spend"] == 1.5

    def test_reads_settlements(self, data_dir, collector):
        settlements = data_dir / "settlements.jsonl"
        settlements.write_text(
            json.dumps({"contract_id": "ABC", "domain": "crypto"})
            + "\n"
            + json.dumps({"contract_id": "DEF", "domain": "nfl"})
            + "\n"
        )
        snap = collector.collect()
        assert len(snap.settlements) == 2

    def test_reads_refit_triggers(self, data_dir, collector):
        triggers_dir = data_dir / "refit_triggers"
        triggers_dir.mkdir()
        (triggers_dir / "crypto.json").write_text(
            json.dumps({"domain": "crypto", "n_observations": 50})
        )
        snap = collector.collect()
        assert "crypto" in snap.refit_triggers

    def test_reads_model_registry(self, data_dir, collector):
        models_dir = data_dir.parent / "models"
        models_dir.mkdir()
        (models_dir / "registry.json").write_text(
            json.dumps({"crypto_v11": {"domain": "crypto", "version": 11}})
        )
        snap = collector.collect()
        assert len(snap.model_registry) == 1

    def test_corrupt_json_handled(self, data_dir, collector):
        (data_dir / "paper_crypto_state.json").write_text("not json")
        snap = collector.collect()
        assert "crypto" not in snap.domains

    def test_drawdown_calculation(self, data_dir, collector):
        (data_dir / "paper_crypto_state.json").write_text(
            json.dumps(
                {
                    "initial_equity_cents": 100_000,
                    "cash_cents": 85_000,
                    "unrealized_pnl_cents": 0,
                    "trade_count": 10,
                    "winning_trades": 3,
                    "positions": {},
                }
            )
        )
        snap = collector.collect()
        assert snap.domains["crypto"].drawdown_pct == pytest.approx(0.15)

    def test_win_rate_calculation(self, data_dir, collector):
        (data_dir / "paper_nfl_state.json").write_text(
            json.dumps(
                {
                    "initial_equity_cents": 100_000,
                    "cash_cents": 100_000,
                    "unrealized_pnl_cents": 0,
                    "trade_count": 20,
                    "winning_trades": 14,
                    "positions": {},
                }
            )
        )
        snap = collector.collect()
        assert snap.domains["nfl"].win_rate == pytest.approx(0.7)

    def test_versioned_paper_state(self, data_dir, collector):
        """paper_state_v11.json should map to crypto domain."""
        (data_dir / "paper_state_v11.json").write_text(
            json.dumps(
                {
                    "initial_equity_cents": 100_000,
                    "cash_cents": 110_000,
                    "unrealized_pnl_cents": 0,
                    "trade_count": 30,
                    "winning_trades": 20,
                    "positions": {},
                }
            )
        )
        snap = collector.collect()
        assert "crypto" in snap.domains

    def test_kill_switch_detected(self, data_dir, collector):
        (data_dir / "paper_crypto_state.json").write_text(
            json.dumps(
                {
                    "initial_equity_cents": 100_000,
                    "cash_cents": 80_000,
                    "unrealized_pnl_cents": 0,
                    "trade_count": 5,
                    "winning_trades": 1,
                    "positions": {},
                    "kill_switch_active": True,
                }
            )
        )
        snap = collector.collect()
        assert snap.domains["crypto"].kill_switch is True
        assert snap.any_kill_switch is True
