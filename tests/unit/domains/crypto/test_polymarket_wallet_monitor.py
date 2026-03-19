"""Tests for PolymarketWalletMonitor."""

from __future__ import annotations

import json
from pathlib import Path

from sibyl.domains.crypto.polymarket_wallet_monitor import (
    LeaderExit,
    LeaderProfile,
    LeaderSignal,
    PolymarketWalletMonitor,
    TrackedPosition,
    WalletMonitorConfig,
    classify_bucket,
    compute_convergence,
    compute_exit_convergence,
)

# ── Bucket classification ──────────────────────────────────────────


class TestClassifyBucket:
    def test_conviction(self) -> None:
        assert classify_bucket(pnl=300_000, volume=1_000_000) == "conviction"

    def test_specialist(self) -> None:
        assert classify_bucket(pnl=150_000, volume=1_000_000) == "specialist"

    def test_active_trader(self) -> None:
        assert classify_bucket(pnl=50_000, volume=1_000_000) == "active_trader"

    def test_grinder(self) -> None:
        assert classify_bucket(pnl=15_000, volume=1_000_000) == "grinder"

    def test_market_maker(self) -> None:
        assert classify_bucket(pnl=5_000, volume=1_000_000) == "market_maker"

    def test_zero_volume(self) -> None:
        assert classify_bucket(pnl=100_000, volume=0) == "market_maker"

    def test_negative_pnl(self) -> None:
        assert classify_bucket(pnl=-50_000, volume=1_000_000) == "market_maker"

    def test_boundary_conviction(self) -> None:
        # Exactly 25% ROI → specialist (not conviction, > 0.25 required)
        assert classify_bucket(pnl=250_000, volume=1_000_000) == "specialist"

    def test_boundary_specialist(self) -> None:
        # Exactly 10% → active_trader
        assert classify_bucket(pnl=100_000, volume=1_000_000) == "active_trader"


# ── Convergence computation ─────────────────────────────────────────


def _make_signal(
    token_id: str = "tok1",
    side: str = "BUY",
    convergence_count: int = 0,
) -> LeaderSignal:
    return LeaderSignal(
        leader_wallet="0xabc",
        leader_name="test",
        leader_rank=1,
        leader_roi=0.50,
        leader_bucket="conviction",
        token_id=token_id,
        market_title="Test market",
        side=side,
        leader_price_cents=42,
        leader_size=1000,
        current_yes_bid=41,
        current_yes_ask=43,
        leader_confidence=0.65,
        convergence_count=convergence_count,
        time_to_resolution_hours=480.0,
        detected_at="2026-03-19T15:00:00Z",
    )


def _make_exit(
    token_id: str = "tok1",
    convergence_exit_count: int = 0,
) -> LeaderExit:
    return LeaderExit(
        leader_wallet="0xabc",
        leader_name="test",
        token_id=token_id,
        market_title="Test market",
        exit_side="SELL",
        exit_price_cents=55,
        exit_size=1000,
        convergence_exit_count=convergence_exit_count,
        detected_at="2026-03-19T15:00:00Z",
    )


class TestComputeConvergence:
    def test_single_signal(self) -> None:
        signals = [_make_signal()]
        compute_convergence(signals)
        assert signals[0].convergence_count == 1

    def test_multiple_same_side(self) -> None:
        signals = [
            _make_signal(token_id="tok1", side="BUY"),
            _make_signal(token_id="tok1", side="BUY"),
            _make_signal(token_id="tok1", side="BUY"),
        ]
        compute_convergence(signals)
        for s in signals:
            assert s.convergence_count == 3

    def test_mixed_sides(self) -> None:
        signals = [
            _make_signal(token_id="tok1", side="BUY"),
            _make_signal(token_id="tok1", side="BUY"),
            _make_signal(token_id="tok1", side="SELL"),
        ]
        compute_convergence(signals)
        assert signals[0].convergence_count == 2  # BUY
        assert signals[1].convergence_count == 2  # BUY
        assert signals[2].convergence_count == 1  # SELL

    def test_different_markets(self) -> None:
        signals = [
            _make_signal(token_id="tok1", side="BUY"),
            _make_signal(token_id="tok2", side="BUY"),
        ]
        compute_convergence(signals)
        assert signals[0].convergence_count == 1
        assert signals[1].convergence_count == 1


class TestComputeExitConvergence:
    def test_single_exit(self) -> None:
        exits = [_make_exit()]
        compute_exit_convergence(exits)
        assert exits[0].convergence_exit_count == 1

    def test_multiple_exits_same_market(self) -> None:
        exits = [_make_exit(token_id="tok1"), _make_exit(token_id="tok1")]
        compute_exit_convergence(exits)
        for ex in exits:
            assert ex.convergence_exit_count == 2


# ── Position diffing ────────────────────────────────────────────────


class TestDiffPositions:
    def setup_method(self) -> None:
        self.monitor = PolymarketWalletMonitor(
            config=WalletMonitorConfig(ipc_dir="/tmp/sibyl-dx-test"),
        )

    def test_new_position_detected(self) -> None:
        positions = [
            {"tokenId": "tok1", "size": "1000", "side": "BUY", "avgPrice": "0.42"},
        ]
        new_trades, exits = self.monitor._diff_positions("wallet1", positions)
        assert len(new_trades) == 1
        assert len(exits) == 0

    def test_exit_detected(self) -> None:
        # First scan: establish position
        self.monitor.known_positions["wallet1"] = {
            "tok1": TrackedPosition(
                token_id="tok1",
                side="BUY",
                size=1000,
                avg_price_cents=42,
            ),
        }
        # Second scan: position gone
        new_trades, exits = self.monitor._diff_positions("wallet1", [])
        assert len(new_trades) == 0
        assert len(exits) == 1
        assert exits[0]["token_id"] == "tok1"

    def test_increased_position(self) -> None:
        # Establish initial position
        self.monitor.known_positions["wallet1"] = {
            "tok1": TrackedPosition(
                token_id="tok1",
                side="BUY",
                size=500,
                avg_price_cents=42,
            ),
        }
        # New scan shows larger position
        positions = [
            {"tokenId": "tok1", "size": "1000", "side": "BUY", "avgPrice": "0.42"},
        ]
        new_trades, exits = self.monitor._diff_positions("wallet1", positions)
        assert len(new_trades) == 1  # Size increased
        assert len(exits) == 0

    def test_unchanged_position_no_signal(self) -> None:
        self.monitor.known_positions["wallet1"] = {
            "tok1": TrackedPosition(
                token_id="tok1",
                side="BUY",
                size=1000,
                avg_price_cents=42,
            ),
        }
        positions = [
            {"tokenId": "tok1", "size": "1000", "side": "BUY", "avgPrice": "0.42"},
        ]
        new_trades, exits = self.monitor._diff_positions("wallet1", positions)
        assert len(new_trades) == 0
        assert len(exits) == 0

    def test_zero_size_ignored(self) -> None:
        positions = [
            {"tokenId": "tok1", "size": "0", "side": "BUY", "avgPrice": "0.42"},
        ]
        new_trades, exits = self.monitor._diff_positions("wallet1", positions)
        assert len(new_trades) == 0


# ── Signal building ────────────────────────────────────────────────


class TestBuildLeaderSignal:
    def setup_method(self) -> None:
        self.monitor = PolymarketWalletMonitor(
            config=WalletMonitorConfig(ipc_dir="/tmp/sibyl-dx-test"),
        )
        self.profile = LeaderProfile(
            wallet="0xabc",
            name="Theo4",
            rank=1,
            pnl=1_900_000,
            volume=3_700_000,
            roi=0.513,
            bucket="conviction",
        )

    def test_signal_fields(self) -> None:
        trade = {
            "tokenId": "tok1",
            "side": "BUY",
            "size": "5000",
            "avgPrice": "0.42",
            "title": "Will X happen?",
        }
        signal = self.monitor._build_leader_signal("0xabc", self.profile, trade)
        assert signal.leader_wallet == "0xabc"
        assert signal.leader_name == "Theo4"
        assert signal.leader_rank == 1
        assert signal.leader_bucket == "conviction"
        assert signal.token_id == "tok1"
        assert signal.side == "BUY"
        assert signal.leader_price_cents == 42
        assert signal.leader_size == 5000

    def test_price_clamped(self) -> None:
        trade = {"tokenId": "tok1", "size": "100", "avgPrice": "0.0"}
        signal = self.monitor._build_leader_signal("0xabc", self.profile, trade)
        assert signal.leader_price_cents >= 1

        trade2 = {"tokenId": "tok2", "size": "100", "avgPrice": "1.5"}
        signal2 = self.monitor._build_leader_signal("0xabc", self.profile, trade2)
        assert signal2.leader_price_cents <= 99


# ── IPC writing ────────────────────────────────────────────────────


class TestIPCWrite:
    def test_write_format(self, tmp_path: Path) -> None:
        config = WalletMonitorConfig(ipc_dir=str(tmp_path))
        monitor = PolymarketWalletMonitor(config=config)
        monitor.leaders = {
            "0xabc": LeaderProfile(
                wallet="0xabc",
                name="test",
                rank=1,
                pnl=100_000,
                volume=500_000,
                roi=0.20,
                bucket="specialist",
            )
        }

        signals = [_make_signal()]
        exits = [_make_exit()]
        path = monitor.write_ipc(signals, exits)

        assert path.exists()
        data = json.loads(path.read_text())
        assert len(data["signals"]) == 1
        assert len(data["exits"]) == 1
        assert data["scan_cycle"] == 1
        assert data["leaders_tracked"] == 1
        assert data["leaders_active"] == 1
        assert "updated_at" in data

    def test_write_empty(self, tmp_path: Path) -> None:
        config = WalletMonitorConfig(ipc_dir=str(tmp_path))
        monitor = PolymarketWalletMonitor(config=config)
        path = monitor.write_ipc([], [])

        data = json.loads(path.read_text())
        assert data["signals"] == []
        assert data["exits"] == []
        assert data["scan_cycle"] == 1

    def test_atomic_write_no_partial(self, tmp_path: Path) -> None:
        config = WalletMonitorConfig(ipc_dir=str(tmp_path))
        monitor = PolymarketWalletMonitor(config=config)

        # Write twice — second should cleanly overwrite
        monitor.write_ipc([_make_signal()], [])
        monitor.write_ipc([_make_signal(), _make_signal()], [])

        data = json.loads(monitor.ipc_path.read_text())
        assert len(data["signals"]) == 2
        assert data["scan_cycle"] == 2


# ── Signal serialization ──────────────────────────────────────────


class TestSignalSerialization:
    def test_signal_to_dict(self) -> None:
        signal = _make_signal()
        d = signal.to_dict()
        assert d["leader_wallet"] == "0xabc"
        assert d["side"] == "BUY"
        assert d["leader_price_cents"] == 42
        assert isinstance(d["leader_roi"], float)
        assert isinstance(d["convergence_count"], int)

    def test_exit_to_dict(self) -> None:
        exit_ = _make_exit()
        d = exit_.to_dict()
        assert d["leader_wallet"] == "0xabc"
        assert d["exit_side"] == "SELL"
        assert isinstance(d["exit_price_cents"], int)


# ── Leader exit building ──────────────────────────────────────────


class TestBuildLeaderExit:
    def setup_method(self) -> None:
        self.monitor = PolymarketWalletMonitor(
            config=WalletMonitorConfig(ipc_dir="/tmp/sibyl-dx-test"),
        )
        self.profile = LeaderProfile(
            wallet="0xabc",
            name="Theo4",
            rank=1,
            pnl=1_900_000,
            volume=3_700_000,
            roi=0.513,
            bucket="conviction",
        )

    def test_exit_fields(self) -> None:
        exit_data = {
            "token_id": "tok1",
            "prev_side": "BUY",
            "prev_size": 5000,
            "prev_price_cents": 42,
        }
        exit_ = self.monitor._build_leader_exit("0xabc", self.profile, exit_data)
        assert exit_.leader_wallet == "0xabc"
        assert exit_.leader_name == "Theo4"
        assert exit_.token_id == "tok1"
        assert exit_.exit_side == "SELL"  # opposite of prev BUY
        assert exit_.exit_price_cents == 42
        assert exit_.exit_size == 5000

    def test_exit_buy_side(self) -> None:
        exit_data = {
            "token_id": "tok1",
            "prev_side": "SELL",
            "prev_size": 1000,
            "prev_price_cents": 60,
        }
        exit_ = self.monitor._build_leader_exit("0xabc", self.profile, exit_data)
        assert exit_.exit_side == "BUY"  # opposite of prev SELL
